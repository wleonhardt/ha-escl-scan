"""eSCL client.

Implements the surface we need from the AirScan/eSCL spec:

    GET    /eSCL/ScannerCapabilities      — model, serial, bed sizes, duplex, DPIs
    GET    /eSCL/ScannerStatus            — device state, ADF presence, active jobs
    POST   /eSCL/ScanJobs                  — create a scan job (XML ScanSettings body)
    GET    /eSCL/ScanJobs/{uuid}           — JobInfo (state, pages, reasons)
    GET    /eSCL/ScanJobs/{uuid}/NextDocument — pull next image/PDF; 404 when done
    DELETE /eSCL/ScanJobs/{uuid}           — cancel

eSCL XML is namespaced (scan:* and pwg:*) but vendor implementations differ
in capitalization and attribute set. We parse via ElementTree using local
tag names only, which has proven more robust than namespace-strict parsing.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
import logging
import ssl
from xml.etree import ElementTree as ET

import aiohttp
from yarl import URL

from .scan_profiles import (
    FEEDER_FORMATS,
    OUTPUT_FORMATS,
    ScanSelection,
    SettingProfile,
    parse_profiles,
    select_profile,
)

_LOGGER = logging.getLogger(__name__)

# Terminal job states (eSCL JobInfo/JobState).
TERMINAL_JOB_STATES = {"Completed", "Canceled", "Cancelled", "Aborted"}

# Stream document bytes to disk in chunks this size. Large enough to keep
# executor round-trips down on multi-hundred-MB ADF batches, small enough that
# transient per-chunk memory stays negligible on Pi-class hosts.
_STREAM_CHUNK = 1024 * 1024
_MAX_CONTROL_RESPONSE_BYTES = 1024 * 1024

# Per-request timeout overrides on the shared session (which carries a longer
# default for job creation). Status/poll/delete are quick control calls;
# document streaming bounds only the socket-read stall, never total transfer.
_SHORT_TIMEOUT = aiohttp.ClientTimeout(total=10.0)
_STREAM_TIMEOUT = aiohttp.ClientTimeout(connect=15, sock_connect=15, sock_read=900)

# NextDocument may answer 503 while the ADF is still feeding the next sheet.
# We keep retrying while JobInfo says the job is alive, bounded by this
# wall-clock budget so a wedged device can't hang the driver forever.
NEXT_DOCUMENT_RETRY_SECONDS = 900.0

# After a cancel (or a previous job finishing) HP MFPs answer 503 on ScanJobs
# and report Processing for a few seconds. Wait this long for Idle before
# declaring the device busy with someone else's job.
SCANNER_IDLE_WAIT_SECONDS = 15.0


def scanner_quirks(model: str | None) -> tuple[str, ...]:
    """Evidence: sane-airscan airscan-escl.c; keep unrelated devices unchanged.

    Firmware versions are unavailable in these upstream reports. Policies are
    bounded and fixture-tested; they are not physical certification of models.
    """
    model = (model or "").strip().casefold()
    if model in ("b205", "b215", "xerox b205", "xerox b215"):
        return ("retry_missing_document",)
    if model.startswith("brother "):
        return ("next_page_delay",)
    if model in ("ricoh", "ricoh sp c261sfnw"):
        return ("status_before_load",)
    return ()


# ── ScanSettings XML template ────────────────────────────────────────────────
#
# Region units are 1/300". The coordinator passes the source's MaxWidth /
# MaxHeight from ScannerCapabilities so the full bed is scanned whatever the
# paper size. Unknown dimensions retain the legacy Letter-width/A4-height
# region below. Firmware may reject this if it exceeds the actual scan area.
DEFAULT_REGION = (2550, 3508)

_SCAN_SETTINGS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<scan:ScanSettings xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
                   xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
  <pwg:Version>2.63</pwg:Version>
  <scan:Intent>Document</scan:Intent>
  <pwg:ScanRegions>
    <pwg:ScanRegion>
      <pwg:Height>{height}</pwg:Height>
      <pwg:Width>{width}</pwg:Width>
      <pwg:XOffset>{x_offset}</pwg:XOffset>
      <pwg:YOffset>{y_offset}</pwg:YOffset>
      <pwg:ContentRegionUnits>escl:ThreeHundredthsOfInches</pwg:ContentRegionUnits>
    </pwg:ScanRegion>
  </pwg:ScanRegions>
  <pwg:InputSource>{source}</pwg:InputSource>
  <pwg:DocumentFormat>{format}</pwg:DocumentFormat>{format_extension}
  <scan:XResolution>{dpi}</scan:XResolution>
  <scan:YResolution>{dpi}</scan:YResolution>
  <scan:ColorMode>{color}</scan:ColorMode>{duplex}
</scan:ScanSettings>
"""
_DUPLEX_XML = "\n  <scan:Duplex>true</scan:Duplex>"


def _color_mode(color: str) -> str:
    """Map our short codes to eSCL ColorMode values."""
    if color == "gray":
        return "Grayscale8"
    return "RGB24"


@dataclass
class JobInfo:
    """Parsed snapshot of a ScanJob's JobInfo."""

    state: str  # "Pending", "Processing", "Completed", "Canceled", "Aborted"
    state_reasons: str | None
    pages_completed: int | None

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_JOB_STATES


@dataclass
class ScannerStatus:
    """Parsed snapshot of ScannerStatus."""

    state: str  # "Idle", "Processing", "Down", "Testing", "Stopped", ...
    adf_loaded: bool
    active_job_uris: list[str] = field(default_factory=list)
    # JobInfo per JobUri. HP MFPs answer 404 on GET ScanJobs/{uuid} and only
    # report job state/ImagesCompleted here (spec: ScannerStatus/Jobs).
    jobs: dict[str, JobInfo] = field(default_factory=dict)
    adf_state: str | None = None

    @property
    def is_idle(self) -> bool:
        return self.state == "Idle"

    def job(self, job_url: str) -> JobInfo | None:
        """JobInfo for a job URL (absolute or root-relative)."""
        for uri, info in self.jobs.items():
            if job_url == uri or job_url.endswith(uri):
                return info
        return None


@dataclass
class ScannerCapabilities:
    """Parsed subset of ScannerCapabilities we act on."""

    make_and_model: str | None = None
    serial_number: str | None = None
    uuid: str | None = None
    platen_max: tuple[int, int] | None = None  # (width, height) in 1/300"
    adf_max: tuple[int, int] | None = None
    adf_duplex_max: tuple[int, int] | None = None
    adf_duplex: bool = False
    resolutions: list[int] = field(default_factory=list)  # sorted, discrete
    color_modes: list[str] = field(default_factory=list)
    source_resolutions: dict[str, list[int]] = field(default_factory=dict)
    source_color_modes: dict[str, list[str]] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)
    adf_duplex_known: bool = False
    setting_profiles: dict[str, list[SettingProfile]] = field(default_factory=dict)
    source_min: dict[str, tuple[int, int]] = field(default_factory=dict)
    adf_alignment: tuple[str, str] = ("Left", "Top")

    def select_options(
        self, source: str, color: str, duplex: bool, dpi: int,
        *, native_pdf_first: bool = False,
    ) -> ScanSelection:
        """Feeder scans prefer JPEG pages unless `native_pdf_first` is set."""
        self.validate_options(source, color, duplex)
        key = "FeederDuplex" if source == "Feeder" and duplex else source
        profiles = self.setting_profiles.get(key)
        if profiles is None:
            return ScanSelection(self.snap_dpi(dpi, source, duplex), "application/pdf", True)
        formats = FEEDER_FORMATS if source == "Feeder" and not native_pdf_first else OUTPUT_FORMATS
        return select_profile(profiles, color, dpi, formats)

    def select_region(
        self, source: str, duplex: bool, page_size: str,
        width: int | None = None, height: int | None = None,
    ) -> tuple[int, int, int, int]:
        """Return dimensions and offsets in 1/300 inch units."""
        maximum = self.region_for(source, duplex)
        key = "FeederDuplex" if source == "Feeder" and duplex else source
        if page_size == "full":
            width, height = maximum
        elif page_size == "letter":
            width, height = 2550, 3300
        elif page_size == "a4":
            width, height = 2480, 3508
        elif page_size != "custom":
            raise ValueError("invalid page size")
        minimum = self.source_min.get(key, (1, 1))
        if (type(width) is not int or type(height) is not int
                or not minimum[0] <= width <= maximum[0]
                or not minimum[1] <= height <= maximum[1]):
            raise ValueError("page size is outside the scanner source's supported area")
        x, y = self.adf_alignment if source == "Feeder" else ("Left", "Top")
        x_offset = (maximum[0] - width) // 2 if x == "Center" else (
            maximum[0] - width if x == "Right" else 0)
        y_offset = (maximum[1] - height) // 2 if y == "Center" else (
            maximum[1] - height if y == "Bottom" else 0)
        return width, height, x_offset, y_offset

    @property
    def device_id(self) -> str | None:
        """Stable identifier for unique_id: serial first, then UUID."""
        return self.serial_number or self.uuid

    def region_for(self, source: str, duplex: bool = False) -> tuple[int, int]:
        if source == "Feeder" and duplex and self.adf_duplex_max:
            return self.adf_duplex_max
        caps = self.adf_max if source == "Feeder" else self.platen_max
        return caps or DEFAULT_REGION

    def snap_dpi(self, dpi: int, source: str | None = None, duplex: bool = False) -> int:
        """Nearest supported discrete resolution (or dpi itself if unknown)."""
        key = "FeederDuplex" if source == "Feeder" and duplex else source
        # A missing source list cannot borrow a different source's DPI modes.
        resolutions = (self.source_resolutions.get(key, [])
                       if source is not None and self.source_resolutions else self.resolutions)
        if not resolutions:
            return dpi
        return min(resolutions, key=lambda r: (abs(r - dpi), r))

    def validate_options(self, source: str, color: str, duplex: bool) -> None:
        """Reject known unsupported options; missing vendor data stays permissive."""
        if self.sources and source not in self.sources:
            raise ValueError(f"scanner does not support source={source}")
        key = "FeederDuplex" if source == "Feeder" and duplex else source
        modes = self.source_color_modes.get(key, [])
        profiles = self.setting_profiles.get(key, [])
        if (modes and _color_mode(color) not in modes
                and not any(profile.colors is None for profile in profiles)):
            raise ValueError(f"scanner does not support color={color} for {key}")


# ── XML parsing helpers ──────────────────────────────────────────────────────


def _local(tag: str) -> str:
    """Strip XML namespace prefix from an element's tag."""
    return tag.split("}", 1)[1] if "}" in tag else tag


def _find_local(root: ET.Element, name: str) -> ET.Element | None:
    for el in root.iter():
        if _local(el.tag) == name:
            return el
    return None


def _text(el: ET.Element | None) -> str | None:
    return (el.text.strip() or None) if el is not None and el.text else None


def parse_scanner_status(xml: bytes) -> ScannerStatus:
    """Tolerant parse of ScannerStatus XML.

    Vendors differ on whether AdfState appears at all (no ADF) and the
    namespace/nesting of job-uri elements. Collect them by local tag name
    throughout the tree so XML escaping and surrounding whitespace work.
    """
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError(f"ScannerStatus: invalid XML ({exc})") from exc

    if _local(root.tag) != "ScannerStatus":
        raise ValueError("expected ScannerStatus XML")
    state = _text(_find_local(root, "State")) or "Unknown"
    adf_state = _text(_find_local(root, "AdfState"))
    adf_loaded = adf_state == "ScannerAdfLoaded"

    # Active job URIs — these are absolute or root-relative URLs.
    uris = list(dict.fromkeys(
        uri for el in root.iter()
        if _local(el.tag) == "JobUri" and (uri := _text(el))
    ))
    jobs: dict[str, JobInfo] = {}
    for el in root.iter():
        if _local(el.tag) != "JobInfo":
            continue
        uri = _text(_find_local(el, "JobUri"))
        if uri:
            jobs[uri] = _job_info_from(el)
    return ScannerStatus(
        state=state, adf_loaded=adf_loaded, active_job_uris=uris, jobs=jobs,
        adf_state=adf_state,
    )


def _int(text: str | None) -> int | None:
    try:
        return int(text) if text is not None else None
    except ValueError:
        return None


def parse_scanner_capabilities(xml: bytes) -> ScannerCapabilities:
    """Tolerant parse of ScannerCapabilities. Everything is optional —
    vendors omit whole sections — so any missing field stays None/empty and
    the caller falls back to defaults."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError(f"ScannerCapabilities: invalid XML ({exc})") from exc

    def _max_region(caps_name: str) -> tuple[int, int] | None:
        el = _find_local(root, caps_name)
        if el is None:
            return None
        w = _int(_text(_find_local(el, "MaxWidth")))
        h = _int(_text(_find_local(el, "MaxHeight")))
        return (w, h) if w is not None and h is not None and w > 0 and h > 0 else None

    adf = _find_local(root, "Adf")
    adf_duplex = adf is not None and (
        _find_local(adf, "AdfDuplexInputCaps") is not None
        or any(
            _local(el.tag) == "AdfOption" and _text(el) == "Duplex"
            for el in adf.iter()
        )
    )
    def _resolutions(node: ET.Element) -> list[int]:
        values: set[int] = set()
        for el in node.iter():
            if _local(el.tag) == "DiscreteResolution":
                x = _int(_text(_find_local(el, "XResolution")))
                y = _int(_text(_find_local(el, "YResolution")))
                if x is not None and x > 0 and (y is None or y == x):
                    values.add(x)
        return sorted(values)

    source_resolutions = {}
    source_color_modes = {}
    setting_profiles = {}
    source_min = {}
    for source, name in (
        ("Platen", "PlatenInputCaps"), ("Feeder", "AdfSimplexInputCaps"),
        ("FeederDuplex", "AdfDuplexInputCaps"),
    ):
        if (node := _find_local(root, name)) is not None:
            profiles = setting_profiles[source] = parse_profiles(root, node)
            source_resolutions[source] = sorted({dpi for profile in profiles
                                                for dpi in profile.resolutions or ()})
            source_color_modes[source] = list(dict.fromkeys(
                mode for profile in profiles for mode in profile.colors or ()
            ))
            w = _int(_text(_find_local(node, "MinWidth")))
            h = _int(_text(_find_local(node, "MinHeight")))
            if w and h and w > 0 and h > 0:
                source_min[source] = (w, h)
    color_modes: list[str] = []
    for el in root.iter():
        if _local(el.tag) == "ColorMode" and (t := _text(el)) and t not in color_modes:
            color_modes.append(t)
    return ScannerCapabilities(
        make_and_model=_text(_find_local(root, "MakeAndModel")),
        serial_number=_text(_find_local(root, "SerialNumber")),
        uuid=_text(_find_local(root, "UUID")),
        platen_max=_max_region("PlatenInputCaps"),
        adf_max=_max_region("AdfSimplexInputCaps") or _max_region("AdfDuplexInputCaps"),
        adf_duplex_max=_max_region("AdfDuplexInputCaps"),
        adf_duplex=adf_duplex,
        resolutions=_resolutions(root),
        color_modes=color_modes,
        source_resolutions=source_resolutions,
        source_color_modes=source_color_modes,
        sources=(["Platen"] if "Platen" in source_resolutions else [])
        + (["Feeder"] if adf is not None else []),
        adf_duplex_known=adf is not None,
        setting_profiles=setting_profiles,
        source_min=source_min,
        adf_alignment=(
            _text(_find_local(adf, "XImagePosition")) or "Left",
            _text(_find_local(adf, "YImagePosition")) or "Top",
        ) if adf is not None else ("Left", "Top"),
    )


def parse_job_info(xml: bytes) -> JobInfo:
    """Tolerant parse of JobInfo XML for a single ScanJob."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError(f"JobInfo: invalid XML ({exc})") from exc
    return _job_info_from(root)


def _job_info_from(root: ET.Element) -> JobInfo:
    state = _text(_find_local(root, "JobState")) or "Unknown"
    # JobStateReasons is sometimes a leaf with text ("JobCompletedSuccessfully")
    # and sometimes a wrapper around <JobStateReason>…</JobStateReason> children.
    # Cover both: take the wrapper's text if non-empty, else the first child's text.
    reasons_wrapper = _find_local(root, "JobStateReasons")
    reasons = _text(reasons_wrapper)
    if reasons is None and reasons_wrapper is not None:
        for child in reasons_wrapper:
            if _local(child.tag) == "JobStateReason":
                reasons = _text(child)
                break
    if reasons is None:
        reasons = _text(_find_local(root, "JobStateReason"))
    pages_raw = _text(_find_local(root, "ImagesCompleted")) or _text(
        _find_local(root, "PagesCompleted")
    )
    pages = None
    if pages_raw is not None:
        try:
            pages = int(pages_raw)
        except ValueError:
            pages = None
    return JobInfo(state=state, state_reasons=reasons, pages_completed=pages)


# ── SSL helper ──────────────────────────────────────────────────────────────


def _ssl_context(*, verify: bool, relaxed_ciphers: bool) -> ssl.SSLContext:
    """Build an SSL context for talking to a scanner. See ipp_print's
    PrinterClient for the rationale behind the relaxed-ciphers escape hatch
    — some HP LaserJet MFPs only offer non-PFS suites that SECLEVEL=2 rejects."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if verify:
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_default_certs()
    else:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    if relaxed_ciphers:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    return ctx


# ── Client ──────────────────────────────────────────────────────────────────


async def _read_control_response(response: aiohttp.ClientResponse, description: str) -> bytes:
    """Bound decompressed control data as it arrives, including chunked/gzip replies.

    Call within the response context so overflow and cancellation release it.
    Document downloads use their separate streaming path.
    """
    data = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        if len(data) + len(chunk) > _MAX_CONTROL_RESPONSE_BYTES:
            raise ValueError(f"{description} response exceeds the 1 MiB limit")
        data.extend(chunk)
    return bytes(data)


class ScannerClient:
    """eSCL client bound to a single scanner host."""

    def __init__(
        self,
        *,
        host: str,
        port: int = 443,
        use_tls: bool = True,
        user: str = "anonymous",
        password: str = "",
        verify_tls: bool = False,
        relaxed_ciphers: bool = False,
        timeout: float = 120.0,
        base_path: str = "eSCL",
    ) -> None:
        self._host = host
        self._port = port
        self._use_tls = use_tls
        self._user = user
        self._password = password
        self._verify_tls = verify_tls
        self._relaxed_ciphers = relaxed_ciphers
        self._default_timeout = aiohttp.ClientTimeout(total=timeout)
        scheme = "https" if use_tls else "http"
        self._origin = str(URL.build(scheme=scheme, host=host.strip("[]"), port=port))
        self._base = f"{self._origin}/{base_path.strip('/')}".rstrip("/")
        # Built once, lazily, and reused across every request — a fresh
        # session/connector/SSL context per call meant a TLS handshake and a
        # CA-bundle read on every 1.5s poll. Guarded so concurrent first-use
        # (driver + poll loop) can't build two sessions.
        self._ssl_ctx: ssl.SSLContext | None = None
        self._session_obj: aiohttp.ClientSession | None = None
        self._session_lock = asyncio.Lock()
        self.quirks: tuple[str, ...] = ()
        self._feeder_job = False
        self._next_page_at = 0.0
        self._foreign_job_origin_logged = False

    @property
    def host(self) -> str:
        return self._host

    @property
    def origin(self) -> str:
        return self._origin

    @property
    def base_url(self) -> str:
        return self._base

    def _absolute(self, uri: str) -> str:
        """Resolve a job URI against the configured origin.

        Only the path and query of an absolute URI are used. HP names its own
        IP and port 80 whatever address the request used, and requests must
        never go to an address taken from a scanner response.
        """
        ref = URL(uri)
        if ref.absolute:
            if not self._foreign_job_origin_logged and not self._is_scanner_origin(ref):
                self._foreign_job_origin_logged = True
                _LOGGER.debug("Scanner job URL names %s:%s; using its path on %s",
                              ref.host, ref.port, self._origin)
            ref = URL.build(path=ref.raw_path, query_string=ref.raw_query_string, encoded=True)
        url = URL(self._base + "/").join(ref)
        if not url.path.startswith(URL(self._base).path + "/ScanJobs/"):
            raise ValueError("scanner returned a job URL outside ScanJobs")
        return str(url)

    def _is_scanner_origin(self, url: URL) -> bool:
        """Compare effective ports: explicit :80/:443 are the same origin.

        Yarl's URL equality distinguishes explicit default ports even though
        their rendered URLs match. HP returns an explicit :80 in Location.
        """
        origin = URL(self._origin)
        return url.user is None and (
            url.scheme, url.host, url.port
        ) == (origin.scheme, origin.host, origin.port)

    def _auth(self) -> aiohttp.BasicAuth | None:
        return (
            aiohttp.BasicAuth(self._user, self._password)
            if self._password
            else None
        )

    def _build_ssl(self) -> ssl.SSLContext:
        return _ssl_context(
            verify=self._verify_tls, relaxed_ciphers=self._relaxed_ciphers
        )

    async def _session(self) -> aiohttp.ClientSession:
        """Return the shared session, building it (and the SSL context) once.

        The default timeout is generous (create/scan). Callers that need a
        tighter bound (status/poll) or a stall-only bound (document streaming)
        pass a per-request `timeout=` to the individual .get()/.delete() call.
        """
        if self._session_obj is not None and not self._session_obj.closed:
            return self._session_obj
        async with self._session_lock:
            if self._session_obj is not None and not self._session_obj.closed:
                return self._session_obj
            if self._use_tls and self._ssl_ctx is None:
                # load_default_certs() can touch disk — build off the loop.
                loop = asyncio.get_running_loop()
                self._ssl_ctx = await loop.run_in_executor(None, self._build_ssl)
            connector = (
                aiohttp.TCPConnector(ssl=self._ssl_ctx)
                if self._use_tls
                else aiohttp.TCPConnector()
            )
            trace = aiohttp.TraceConfig()

            async def _check_redirect(session, context, params) -> None:
                location = params.response.headers.get("Location")
                if location:
                    target = params.url.join(URL(location))
                    if not self._is_scanner_origin(target):
                        raise ValueError("scanner redirected outside its origin")

            trace.on_request_redirect.append(_check_redirect)
            self._session_obj = aiohttp.ClientSession(
                connector=connector,
                timeout=self._default_timeout,
                auth=self._auth(),
                trace_configs=[trace],
            )
        return self._session_obj

    async def async_close(self) -> None:
        """Close the shared session. Called from coordinator shutdown."""
        if self._session_obj is not None and not self._session_obj.closed:
            await self._session_obj.close()
        self._session_obj = None

    # ── Status ──────────────────────────────────────────────────────────

    async def get_scanner_status(self) -> ScannerStatus:
        s = await self._session()
        async with s.get(
            f"{self._base}/ScannerStatus", timeout=_SHORT_TIMEOUT
        ) as resp:
            resp.raise_for_status()
            return parse_scanner_status(await _read_control_response(resp, "scanner status"))

    async def get_capabilities(self) -> ScannerCapabilities:
        s = await self._session()
        async with s.get(
            f"{self._base}/ScannerCapabilities", timeout=_SHORT_TIMEOUT
        ) as resp:
            resp.raise_for_status()
            caps = parse_scanner_capabilities(
                await _read_control_response(resp, "scanner capabilities")
            )
            self.quirks = scanner_quirks(caps.make_and_model)
            return caps

    # ── ScanJob lifecycle ───────────────────────────────────────────────

    async def detect_source(self) -> str:
        """Pick Feeder if ADF is loaded, else Platen. Best-effort —
        fall back to Platen on probe failure."""
        try:
            st = await self.get_scanner_status()
        except Exception as exc:
            _LOGGER.debug("source detect: status probe failed: %s", exc)
            return "Platen"
        return "Feeder" if (st.is_idle and st.adf_loaded) else "Platen"

    async def create_job(
        self,
        *,
        source: str,
        dpi: int,
        color: str,
        duplex: bool = False,
        document_format: str = "application/pdf",
        width: int = DEFAULT_REGION[0],
        height: int = DEFAULT_REGION[1],
        x_offset: int = 0,
        y_offset: int = 0,
        format_extension: bool = True,
    ) -> str:
        """Create a ScanJob; returns the job's absolute URL.

        Raises if the device returns a non-2xx status or omits the Location
        header. Tolerates the 503-while-a-stale-job-occupies-a-slot case by
        purging and retrying once — but only when the scanner reports Idle,
        so a job another client is actively running is never deleted.
        """
        body = _SCAN_SETTINGS_XML.format(
            source=source,
            dpi=dpi,
            color=_color_mode(color),
            format=document_format,
            width=width,
            height=height,
            x_offset=x_offset,
            y_offset=y_offset,
            format_extension=(
                f"\n  <scan:DocumentFormatExt>{document_format}</scan:DocumentFormatExt>"
                if format_extension else ""),
            duplex=_DUPLEX_XML if duplex else "",
        ).encode("utf-8")
        headers = {"Content-Type": "text/xml; charset=utf-8"}
        s = await self._session()

        async def _post() -> tuple[int, str | None, str | None]:
            # `async with` releases the response back to the shared session's
            # connection pool — required now that the session is long-lived.
            async with s.post(
                f"{self._base}/ScanJobs", data=body, headers=headers
            ) as r:
                loc = r.headers.get("Location")
                err = None
                if r.status not in (200, 201):
                    data = await _read_control_response(r, f"scan create error ({r.status})")
                    try:
                        err = data.decode(r.charset or "utf-8", errors="replace")[:200]
                    except LookupError:  # Unknown charset must not hide the HTTP error.
                        err = data.decode("utf-8", errors="replace")[:200]
                return r.status, loc, err

        status, loc, err = await _post()
        if status == 503:
            # A device still winding down its previous/cancelled job reports
            # non-Idle briefly: wait for Idle. Then purge any stale job slots
            # (only ever done on an Idle device — a job on a busy device is
            # someone else's) and retry once. Still not Idle → truly busy.
            if not await self._wait_idle(s):
                raise RuntimeError("scanner busy (another job is active)")
            purged = await self._purge_active_jobs(s)
            _LOGGER.info(
                "eSCL ScanJobs returned 503; device idle again, purged %d stale job(s), retrying",
                purged,
            )
            status, loc, err = await _post()
        if status == 409:
            # A rejected create has no owned job to cancel or retry. Ask for
            # status once to explain the conflict without consuming paper.
            detail = "The scanner could not start. Check its screen and try again when it is ready."
            try:
                device = await self.get_scanner_status()
            except Exception:
                pass
            else:
                if not device.is_idle:
                    detail = ("The scanner is busy or needs attention. "
                              "Check its screen and wait until it is ready.")
                elif source == "Feeder" and device.adf_state == "ScannerAdfEmpty":
                    detail = ("The feeder is empty. Load the pages until the scanner detects them, "
                              "then try again.")
            raise RuntimeError(detail)
        if status not in (200, 201):
            raise RuntimeError(f"scan create failed: {status} {err or ''}")
        if not loc:
            raise RuntimeError("scan create: no Location header")
        self._feeder_job = source == "Feeder"
        self._next_page_at = 0
        try:
            return self._absolute(loc)
        except ValueError as exc:
            # The device accepted a job we cannot address, so we cannot cancel it.
            raise ValueError(f"{exc}. The scanner may still be running this job; "
                             "cancel it on the scanner's panel.") from exc

    async def _wait_idle(self, session: aiohttp.ClientSession) -> bool:
        """Poll ScannerStatus until Idle or SCANNER_IDLE_WAIT_SECONDS elapse."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SCANNER_IDLE_WAIT_SECONDS
        while True:
            try:
                async with session.get(
                    f"{self._base}/ScannerStatus", timeout=_SHORT_TIMEOUT
                ) as resp:
                    if resp.status == 200 and parse_scanner_status(
                        await _read_control_response(resp, "scanner status")
                    ).is_idle:
                        return True
            except Exception as exc:  # noqa: BLE001 — keep polling until deadline
                _LOGGER.debug("ScannerStatus poll failed while waiting for idle: %s", exc)
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(1.0)

    async def get_job_info(self, job_url: str) -> JobInfo | None:
        """Fetch JobInfo for an in-flight scan.

        Tries GET ScanJobs/{uuid} first; devices that 404 there (HP) list
        the job under ScannerStatus/Jobs instead, so fall back to that.
        Returns None only when neither knows the job (cleaned up by the
        device or never existed)."""
        s = await self._session()
        async with s.get(job_url, timeout=_SHORT_TIMEOUT) as resp:
            if resp.status != 404:
                resp.raise_for_status()
                return parse_job_info(await _read_control_response(resp, "scanner job information"))
        status = await self.get_scanner_status()
        return status.job(job_url)

    async def iter_next_document(self, job_url: str) -> AsyncIterator[bytes]:
        """Stream one document from ScanJobs/{uuid}/NextDocument.

        Async-generates the body in chunks, then returns. Generates nothing
        (returns without yielding) when the scanner reports no more documents,
        so the caller distinguishes "empty/done" from "got a document" by
        whether any chunk arrived.

        Status code handling before the first chunk:
          * 404 / 410 — normally exhausted. Matched Xerox firmware requires status confirmation.
          * 503 — HP returns this in two contradictory ways:
                  (a) the document IS exhausted (signals "done")
                  (b) the next page is still being scanned ("retry me")
                Strategy: ask JobInfo. Job gone or terminal → done. Job still
                Pending/Processing → back off and retry, up to
                NEXT_DOCUMENT_RETRY_SECONDS (per-page ADF scanners can take
                several seconds per sheet).
          * 500 — sometimes transient. Same treatment.

        Once streaming has begun, a mid-transfer error propagates to the
        caller, which keeps the partial file and lets PDF validation decide.
        A sock_read timeout (not a total timeout) bounds stalls without
        capping large-but-healthy transfers.
        """
        s = await self._session()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + NEXT_DOCUMENT_RETRY_SECONDS
        backoff = 0.5
        job = URL(job_url)
        next_url = job.with_path(job.path.rstrip("/") + "/NextDocument").with_query(job.query)
        if "status_before_load" in self.quirks:
            await self.get_scanner_status()
        if self._feeder_job and "next_page_delay" in self.quirks:
            await asyncio.sleep(max(0, self._next_page_at - loop.time()))
        # Timing diagnostics: where one document's wall-clock time goes.
        began = loop.time()
        retries = 0
        slept = 0.0
        while True:
            started = loop.time()
            async with s.get(
                next_url, timeout=_STREAM_TIMEOUT
            ) as resp:
                status = resp.status
                if resp.status in (404, 410):
                    if "retry_missing_document" not in self.quirks:
                        _LOGGER.debug(
                            "timing: NextDocument ended with %d after %d retries, %.2fs",
                            status, retries, loop.time() - began,
                        )
                        return
                elif resp.status not in (500, 503):
                    resp.raise_for_status()
                    headers_at = loop.time()
                    size = 0
                    async for chunk in resp.content.iter_chunked(_STREAM_CHUNK):
                        size += len(chunk)
                        yield chunk
                    # "body" includes the caller's disk writes between chunks.
                    _LOGGER.debug(
                        "timing: NextDocument %d after %d retries: %.2fs retrying "
                        "(%.2fs asleep), %.2fs to headers, %.2fs body, %d bytes",
                        status, retries, started - began, slept,
                        headers_at - started, loop.time() - headers_at, size,
                    )
                    self._next_page_at = loop.time() + min(1.0, (loop.time() - started) / 2)
                    return
            if not await self._job_still_running(job_url):
                _LOGGER.debug(
                    "timing: NextDocument ended with %d after %d retries, %.2fs",
                    status, retries, loop.time() - began,
                )
                return
            if loop.time() >= deadline:
                raise TimeoutError("scanner document retry deadline exceeded")
            await asyncio.sleep(backoff)
            retries += 1
            slept += backoff
            # A feeder page is usually ready within seconds: poll every 0.5s
            # for the first 10s of waiting, then back off for long waits.
            if slept >= 10:
                backoff = min(backoff * 2, 3.0)

    async def _job_still_running(self, job_url: str) -> bool:
        """True while JobInfo reports a non-terminal state. Probe failures
        count as "still running" so a flaky status endpoint doesn't truncate
        a batch; the caller's deadline bounds that."""
        try:
            info = await self.get_job_info(job_url)
        except Exception as exc:
            _LOGGER.debug("JobInfo probe during NextDocument retry failed: %s", exc)
            return True
        if info is None and "retry_missing_document" in self.quirks:
            try:
                status = await self.get_scanner_status()
                return not status.is_idle or status.adf_loaded
            except Exception:
                return True
        return info is not None and not info.is_terminal

    async def delete_job(self, job_url: str) -> bool:
        """Cancel a scan job. Returns True on 2xx, False otherwise.
        Treats 404 as success (already gone)."""
        s = await self._session()
        async with s.delete(job_url, timeout=_SHORT_TIMEOUT) as resp:
            if resp.status == 404:
                return True
            return 200 <= resp.status < 300

    async def purge_active_jobs(self) -> int:
        """Cancel every job the scanner is currently aware of. Returns
        the count of jobs purged. Best-effort — failures are swallowed."""
        return await self._purge_active_jobs(await self._session())

    async def _purge_active_jobs(self, session: aiohttp.ClientSession) -> int:
        try:
            async with session.get(
                f"{self._base}/ScannerStatus", timeout=_SHORT_TIMEOUT
            ) as resp:
                if resp.status != 200:
                    return 0
                status = parse_scanner_status(await _read_control_response(resp, "scanner status"))
        except Exception:
            return 0
        if not status.is_idle:
            # Jobs listed on a non-idle device belong to a live scan (possibly
            # another client's). Never delete those.
            return 0
        purged = 0
        for uri in status.active_job_uris:
            info = status.jobs.get(uri)
            if info is not None and info.is_terminal:
                continue  # HP lists finished jobs as history; nothing to free
            try:
                async with session.delete(
                    self._absolute(uri), timeout=_SHORT_TIMEOUT
                ) as r:
                    if 200 <= r.status < 300 or r.status == 404:
                        purged += 1
            except Exception:
                pass
        return purged
