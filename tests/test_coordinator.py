"""Coordinator lifecycle tests against the real HomeAssistant fixture with a
fake scanner client. Covers the P1 fixes: busy guard, streaming + PDF
validation, cancel, clean shutdown, multi-document drain, page reconciliation.
"""
import asyncio
import io
from pathlib import Path

import pytest

from custom_components.escl_scan.coordinator import ScanBusyError, ScanCoordinator
from custom_components.escl_scan.scanner import (
    DEFAULT_REGION,
    ScannerCapabilities,
    parse_scanner_capabilities,
)

from .fakes import FakeClient


def real_pdf(n_pages: int = 1) -> bytes:
    """Build a PDF with a real page tree for validation/merge tests."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(n_pages):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


VALID_PDF = real_pdf()


@pytest.fixture
async def make_coord(hass, tmp_path):
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    created = []

    def _make(client, ttl=3600, **kw):
        coord = ScanCoordinator(
            hass, client, storage_dir=tmp_path / "store",
            default_dpi=300, default_color="color", file_ttl_seconds=ttl, **kw,
        )
        created.append(coord)
        return coord

    yield _make
    for coord in created:
        await coord.async_shutdown()


async def _drive(coord, scan):
    """Await the background driver task for a scan to completion."""
    await coord._driver_tasks[scan.scan_id]


async def _wait_for(predicate, timeout=2.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


class TwoPassClient(FakeClient):
    """Each created job supplies its own complete document batch."""

    def __init__(self, fronts, backs):
        super().__init__(source="Feeder", caps=ScannerCapabilities(adf_duplex=False))
        self.passes = [fronts, backs]
        self.create_calls = 0

    async def create_job(self, **kwargs):
        self.create_calls += 1
        self.create_kwargs = kwargs
        self._docs = [[self.passes.pop(0)]]
        return f"https://scanner/eSCL/ScanJobs/j{self.create_calls}"


def marked_pdf(widths):
    from pypdf import PdfWriter

    writer = PdfWriter()
    for width in widths:
        writer.add_blank_page(width=width, height=200)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("unknown_caps", [False, True])
@pytest.mark.parametrize("rotate", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_manual_duplex_pairs_pages_and_publishes_only_after_backs(
    make_coord, tmp_path, unknown_caps, rotate, reverse,
):
    from pypdf import PdfReader

    backs = [203, 202, 201] if reverse else [201, 202, 203]
    client = TwoPassClient(marked_pdf([101, 102, 103]), marked_pdf(backs))
    if unknown_caps:
        client.caps = None
    copy = tmp_path / "copies"
    coord = make_coord(client, copy_dir=copy, rotate_duplex_backs=rotate)
    scan = await coord.start_scan(duplex=True)
    await _wait_for(lambda: scan.state == "awaiting-back-sides")
    assert scan.duplex_mode == "manual" and not scan.duplex
    assert scan.front_pages == scan.pages_done == 3
    assert scan.to_dict()["file_url"] is None
    assert not scan.file_path.exists() and not copy.exists()
    assert scan.job_url is None and len(client.deleted) == 1
    with pytest.raises(ScanBusyError):
        await coord.start_scan()
    with pytest.raises(ValueError, match="boolean"):
        await coord.async_scan_backs(scan.scan_id, reverse_back_order="false")
    assert scan.state == "awaiting-back-sides" and not scan.reverse_back_order
    await coord.async_scan_backs(scan.scan_id, reverse_back_order=reverse)
    assert scan.to_dict()["reverse_back_order"] is reverse
    with pytest.raises(ValueError, match="not waiting"):
        await coord.async_scan_backs(scan.scan_id)
    await _drive(coord, scan)
    assert scan.state == "completed" and scan.pages_done == 6
    pages = PdfReader(str(scan.file_path)).pages
    assert [p.mediabox.width for p in pages] == [101, 201, 102, 202, 103, 203]
    assert [p.rotation for p in pages] == [0, 180 if rotate else 0] * 3
    assert scan.copied_to.read_bytes() == scan.file_path.read_bytes()
    assert len(client.deleted) == 2
    assert list(coord._storage.iterdir()) == [scan.file_path]


@pytest.mark.parametrize("exit_kind", ["cancel", "shutdown", "timeout"])
async def test_manual_duplex_wait_exit_removes_private_fronts(make_coord, monkeypatch, exit_kind):
    if exit_kind == "timeout":
        monkeypatch.setattr(
            "custom_components.escl_scan.coordinator.MANUAL_RELOAD_TIMEOUT_SECONDS", .03
        )
    client = TwoPassClient(VALID_PDF, VALID_PDF)
    coord = make_coord(client)
    scan = await coord.start_scan(duplex=True)
    task = coord._driver_tasks[scan.scan_id]
    await _wait_for(lambda: scan.state == "awaiting-back-sides")
    if exit_kind == "cancel":
        assert await coord.async_cancel(scan.scan_id)
        await task
        assert scan.state == "canceled"
    elif exit_kind == "shutdown":
        await coord.async_shutdown()
    else:
        await task
        assert scan.state == "failed" and "timed out" in scan.error
    assert client.create_calls == 1
    assert not coord._back_events
    assert not list(coord._storage.iterdir())


async def test_manual_duplex_mismatched_backs_fail_without_folder_copy(make_coord, tmp_path):
    client = TwoPassClient(real_pdf(3), real_pdf(2))
    copy = tmp_path / "copies"
    coord = make_coord(client, copy_dir=copy)
    scan = await coord.start_scan(duplex=True)
    await _wait_for(lambda: scan.state == "awaiting-back-sides")
    await coord.async_scan_backs(scan.scan_id)
    await _drive(coord, scan)
    assert scan.state == "failed" and "3 fronts, 2 backs" in scan.error
    assert scan.to_dict()["file_url"] is None
    assert not copy.exists() and not list(coord._storage.iterdir())


async def test_manual_duplex_resume_checks_loaded_idle_feeder(make_coord, monkeypatch):
    from custom_components.escl_scan.scanner import ScannerStatus

    client = TwoPassClient(VALID_PDF, VALID_PDF)
    coord = make_coord(client)
    scan = await coord.start_scan(duplex=True)
    await _wait_for(lambda: scan.state == "awaiting-back-sides")
    for state, loaded, message in [
        ("Idle", False, "feeder is empty.*Load the back sides"),
        ("Processing", True, "scanner is busy.*Wait"),
    ]:
        async def status(state=state, loaded=loaded):
            return ScannerStatus(state=state, adf_loaded=loaded)
        monkeypatch.setattr(client, "get_scanner_status", status)
        with pytest.raises(ValueError, match=message):
            await coord.async_scan_backs(scan.scan_id)
        assert scan.state == "awaiting-back-sides" and client.create_calls == 1
    assert await coord.async_cancel(scan.scan_id)
    await _drive(coord, scan)


async def test_manual_duplex_aborted_fronts_do_not_wait(make_coord):
    client = TwoPassClient(VALID_PDF, VALID_PDF)
    client.job_state = "Aborted"
    coord = make_coord(client)
    scan = await coord.start_scan(duplex=True)
    await _drive(coord, scan)
    assert scan.state == "aborted" and client.create_calls == 1
    assert not coord._back_events and not list(coord._storage.iterdir())


async def test_start_cleans_manual_intermediates_from_abrupt_exit(make_coord):
    coord = make_coord(FakeClient(docs=[[VALID_PDF]]))
    coord._storage.mkdir()
    for suffix in ["fronts", "duplex", "rot", "partfronts0"]:
        (coord._storage / f"scan-old.pdf.{suffix}").write_bytes(b"abandoned")
    unrelated = coord._storage / "other-document.pdf.fronts"
    unrelated.write_bytes(b"leave intact")
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert set(coord._storage.iterdir()) == {scan.file_path, unrelated}


async def test_manual_resume_cancel_race_cannot_start_another_job(make_coord, monkeypatch):
    from custom_components.escl_scan.scanner import ScannerStatus

    client = TwoPassClient(VALID_PDF, VALID_PDF)
    coord = make_coord(client)
    scan = await coord.start_scan(duplex=True)
    await _wait_for(lambda: scan.state == "awaiting-back-sides")
    checking = asyncio.Event()
    gate = asyncio.Event()

    async def status():
        checking.set()
        await gate.wait()
        return ScannerStatus(state="Idle", adf_loaded=True)

    monkeypatch.setattr(client, "get_scanner_status", status)
    resume = asyncio.create_task(coord.async_scan_backs(scan.scan_id))
    await checking.wait()
    with pytest.raises(ValueError, match="already starting"):
        await coord.async_scan_backs(scan.scan_id)
    task = coord._driver_tasks[scan.scan_id]
    assert await coord.async_cancel(scan.scan_id)
    await task
    gate.set()
    with pytest.raises(ValueError, match="no longer waiting"):
        await resume
    assert client.create_calls == 1 and not list(coord._storage.iterdir())


@pytest.mark.parametrize("shutdown", [False, True])
async def test_manual_back_job_creation_cleanup_on_cancel_or_shutdown(
    make_coord, monkeypatch, shutdown,
):
    client = TwoPassClient(VALID_PDF, VALID_PDF)
    coord = make_coord(client)
    scan = await coord.start_scan(duplex=True)
    await _wait_for(lambda: scan.state == "awaiting-back-sides")
    original_create = client.create_job
    creating = asyncio.Event()
    gate = asyncio.Event()

    async def create(**kw):
        creating.set()
        await gate.wait()
        return await original_create(**kw)

    monkeypatch.setattr(client, "create_job", create)
    await coord.async_scan_backs(scan.scan_id)
    task = coord._driver_tasks[scan.scan_id]
    await creating.wait()
    if shutdown:
        stop = asyncio.create_task(coord.async_shutdown())
        await asyncio.sleep(0)
    else:
        assert await coord.async_cancel(scan.scan_id)
    gate.set()
    if shutdown:
        await stop
    else:
        await task
    assert client.create_calls == 2
    assert client.deleted == [
        "https://scanner/eSCL/ScanJobs/j1", "https://scanner/eSCL/ScanJobs/j2",
    ]
    assert not list(coord._storage.iterdir())


async def test_happy_path_streams_and_commits(make_coord):
    client = FakeClient(docs=[[VALID_PDF]])
    coord = make_coord(client)
    scan = await coord.start_scan()
    await _drive(coord, scan)

    assert scan.state == "completed"
    assert scan.file_path.exists()
    assert scan.file_path.read_bytes() == VALID_PDF
    assert scan.bytes_written == len(VALID_PDF)
    assert client.deleted  # server-side job cleaned up
    assert not list(coord._storage.glob("*.part*"))  # no scratch leak


async def test_scan_storage_is_owner_only(make_coord):
    coord = make_coord(FakeClient(docs=[[VALID_PDF], [VALID_PDF]]))
    coord._storage.mkdir(mode=0o755, exist_ok=True)
    coord._storage.chmod(0o755)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert coord._storage.stat().st_mode & 0o777 == 0o700
    assert scan.file_path.stat().st_mode & 0o777 == 0o600


async def test_streamed_in_multiple_chunks(make_coord):
    parts = [VALID_PDF[i:i + 64] for i in range(0, len(VALID_PDF), 64)]
    coord = make_coord(FakeClient(docs=[parts]))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert scan.file_path.read_bytes() == VALID_PDF


async def test_truncated_pdf_fails(make_coord):
    coord = make_coord(FakeClient(docs=[[b"%PDF-1.4 header only, no trailer"]]))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed"
    assert "truncated" in scan.error
    assert scan.file_path is not None and not scan.file_path.exists()


async def test_non_pdf_body_fails(make_coord):
    coord = make_coord(FakeClient(docs=[[b"<html>login</html>\n%%EOF"]]))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed"
    assert "non-PDF" in scan.error


async def test_no_document_fails(make_coord):
    coord = make_coord(FakeClient(docs=[]))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed"
    assert "no document" in scan.error


async def test_single_bundle_pdf_page_count(make_coord):
    # Bundle-mode scanner: one document holding 3 pages. pages_done must
    # reflect the PDF's real page count, not the document count (1).
    coord = make_coord(FakeClient(docs=[[real_pdf(3)]]))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert scan.pages_done == 3


async def test_multi_document_merges(make_coord):
    # Per-page scanner: two single-page documents -> one merged 2-page PDF.
    coord = make_coord(FakeClient(docs=[[real_pdf(1)], [real_pdf(1)]]))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    from pypdf import PdfReader

    assert len(PdfReader(str(scan.file_path)).pages) == 2
    assert scan.pages_done == 2
    assert not list(coord._storage.glob("*.part*"))  # scratch parts cleaned


async def test_scan_logs_phase_timing(make_coord, caplog):
    caplog.set_level("DEBUG", logger="custom_components.escl_scan.coordinator")
    coord = make_coord(FakeClient(docs=[[real_pdf(1)], [real_pdf(1)]]))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    line = next(r.getMessage() for r in caplog.records
                if r.getMessage().startswith(f"timing: scan {scan.scan_id} completed"))
    for phase in ("storage", "create job", "stream", "assemble", "final status", "copy",
                  "cleanup"):
        assert f"{phase}=" in line


async def test_multi_document_pages_streamed_in_chunks(make_coord):
    # Each document itself split across TCP chunks, merged into 3 pages.
    doc = real_pdf(1)
    chunked = [doc[i:i + 128] for i in range(0, len(doc), 128)]
    coord = make_coord(FakeClient(docs=[chunked, chunked, chunked]))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    from pypdf import PdfReader

    assert len(PdfReader(str(scan.file_path)).pages) == 3


async def test_multi_document_truncated_part_fails_entire_batch(make_coord):
    coord = make_coord(
        FakeClient(docs=[[real_pdf(1)], [b"%PDF-1.4 truncated, no trailer"]])
    )
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed"
    assert "truncated" in scan.error
    assert not scan.file_path.exists()
    assert not list(coord._storage.glob("*.part*"))


async def test_device_counter_plus_pull_does_not_double_count(make_coord):
    # Live HP behaviour: ScannerStatus reports ImagesCompleted=1 while the
    # single platen page is still transferring; pulling the document must
    # not bump pages_done to 2.
    gate = asyncio.Event()
    coord = make_coord(FakeClient(docs=[[real_pdf(1)]], pages=1, gate=gate))
    scan = await coord.start_scan()
    await _wait_for(lambda: scan.pages_done == 1)  # counted by the poll loop
    gate.set()
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert scan.pages_done == 1


async def test_pdf_page_count_beats_device_counter(make_coord):
    # Device says 5, file has 3 pages: the file wins.
    coord = make_coord(FakeClient(docs=[[real_pdf(3)]], pages=5))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.pages_done == 3


async def test_final_jobinfo_does_not_overwrite_pdf_page_count(make_coord):
    coord = make_coord(FakeClient(docs=[[VALID_PDF]], pages=5))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert scan.pages_done == 1


async def test_final_jobinfo_aborted_is_honored(make_coord):
    coord = make_coord(FakeClient(docs=[[VALID_PDF]], job_state="Aborted"))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "aborted"


async def test_busy_guard_rejects_second_start(make_coord):
    gate = asyncio.Event()
    client = FakeClient(docs=[[VALID_PDF]], gate=gate)
    coord = make_coord(client)
    scan = await coord.start_scan()
    await _wait_for(lambda: scan.state == "processing")

    with pytest.raises(ScanBusyError):
        await coord.start_scan()

    gate.set()
    await _drive(coord, scan)
    assert scan.state == "completed"


async def test_cancel_marks_canceled_and_wins(make_coord):
    gate = asyncio.Event()
    client = FakeClient(docs=[[VALID_PDF]], gate=gate)
    coord = make_coord(client)
    scan = await coord.start_scan()
    await _wait_for(lambda: scan.state == "processing" and scan.job_url)

    assert await coord.async_cancel(scan.scan_id) is True
    assert scan.state == "canceled"

    gate.set()  # let the driver unblock; canceled must not be overwritten
    await _drive(coord, scan)
    assert scan.state == "canceled"
    assert scan.file_path is None or not scan.file_path.exists()


async def test_shutdown_cancels_inflight_driver(make_coord):
    client = FakeClient(hang=True)
    coord = make_coord(client)
    scan = await coord.start_scan()
    await _wait_for(lambda: scan.state == "processing")

    await coord.async_shutdown()

    assert coord._driver_tasks == {}
    assert coord._hold_tasks == set()
    assert client.closed is True


async def test_reap_drops_expired_terminal_scans_without_files(make_coord):
    # Failed scans never produce a file, so the old file-based reap kept them
    # forever. They must age out by finished_at instead.
    coord = make_coord(FakeClient(docs=[]), ttl=0)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed" and scan.scan_id in coord._scans

    coord._current = None  # simulate the terminal hold having elapsed
    coord._reap_tracked(set())
    assert scan.scan_id not in coord._scans


async def test_reap_keeps_current_and_active_scans(make_coord):
    gate = asyncio.Event()
    coord = make_coord(FakeClient(docs=[[VALID_PDF]], gate=gate), ttl=0)
    scan = await coord.start_scan()
    await _wait_for(lambda: scan.state == "processing")
    coord._reap_tracked(set())
    assert scan.scan_id in coord._scans
    gate.set()
    await _drive(coord, scan)
    coord._reap_tracked(set())  # still `current` during the terminal hold
    assert scan.scan_id in coord._scans


CAPS = ScannerCapabilities(
    platen_max=(2550, 3508), adf_max=(2550, 4200), adf_duplex=True,
    resolutions=[75, 300, 600],
)


async def test_region_from_capabilities_per_source(make_coord):
    client = FakeClient(docs=[[VALID_PDF]], source="Feeder", caps=CAPS)
    coord = make_coord(client)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert (client.create_kwargs["width"], client.create_kwargs["height"]) == (2550, 4200)

    client._docs = [[VALID_PDF]]
    scan = await coord.start_scan(source="Platen")
    await _drive(coord, scan)
    assert (client.create_kwargs["width"], client.create_kwargs["height"]) == (2550, 3508)


@pytest.fixture
def epson_report_caps():
    return parse_scanner_capabilities(
        (Path(__file__).parent / "fixtures" / "epson-et4950-issue5-regions.xml").read_bytes()
    )


@pytest.mark.parametrize(("duplex", "page_size", "region"), [
    (False, "full", (2550, 4200)),
    (True, "full", (2550, 3510)),
    (True, "letter", (2550, 3300)),
    (True, "a4", (2480, 3508)),
])
async def test_epson_report_region_reaches_job(
    make_coord, epson_report_caps, duplex, page_size, region,
):
    # Issue #5: choosing the simplex height for duplex caused a device-side 409.
    # Exercise the parsed report through selection, tracking and job creation.
    client = FakeClient(docs=[[VALID_PDF]], source="Feeder", caps=epson_report_caps)
    coord = make_coord(client)
    scan = await coord.start_scan(duplex=duplex, page_size=page_size)
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert scan.region == region
    assert scan.duplex_mode == ("automatic" if duplex else "simplex")
    assert client.create_kwargs["duplex"] is duplex
    assert (client.create_kwargs["width"], client.create_kwargs["height"]) == region
    assert (client.create_kwargs["x_offset"], client.create_kwargs["y_offset"]) == (0, 0)


async def test_epson_report_rejects_simplex_sized_duplex_before_job(make_coord, epson_report_caps):
    client = FakeClient(source="Feeder", caps=epson_report_caps)
    coord = make_coord(client)
    with pytest.raises(ValueError, match="outside the scanner source's supported area"):
        await coord.start_scan(duplex=True, page_size="custom", width=2550, height=4200)
    assert client.create_kwargs is None
    assert not coord._driver_tasks


async def test_region_default_without_capabilities(make_coord):
    client = FakeClient(docs=[[VALID_PDF]])
    coord = make_coord(client)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert coord.capabilities is None
    assert (client.create_kwargs["width"], client.create_kwargs["height"]) == DEFAULT_REGION


async def test_dpi_snaps_to_supported_resolution(make_coord):
    client = FakeClient(docs=[[VALID_PDF]], caps=CAPS)
    coord = make_coord(client)
    scan = await coord.start_scan(dpi=1200)
    await _drive(coord, scan)
    assert scan.dpi == 600
    assert client.create_kwargs["dpi"] == 600


async def test_duplex_only_for_feeder_on_capable_adf(make_coord):
    client = FakeClient(docs=[[VALID_PDF]], source="Feeder", caps=CAPS)
    coord = make_coord(client, default_duplex=True)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.duplex is True and client.create_kwargs["duplex"] is True

    client._docs = [[VALID_PDF]]
    scan = await coord.start_scan(source="Platen")  # platen has no duplex
    await _drive(coord, scan)
    assert scan.duplex is False and client.create_kwargs["duplex"] is False

    client.caps = ScannerCapabilities(adf_duplex=False)
    coord.capability_cache._expires_at = 0
    client._docs = [[VALID_PDF]]
    scan = await coord.start_scan(source="Feeder", duplex=True)
    await _wait_for(lambda: scan.state == "awaiting-back-sides")
    assert scan.duplex is False  # requested but unsupported
    assert scan.duplex_mode == "manual"
    assert await coord.async_cancel(scan.scan_id)
    await _drive(coord, scan)


async def test_copy_dir_receives_finished_scan(make_coord, tmp_path):
    consume = tmp_path / "paperless" / "consume"
    coord = make_coord(FakeClient(docs=[[VALID_PDF]]), copy_dir=consume)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert scan.copied_to == consume / scan.filename
    assert scan.copied_to.read_bytes() == VALID_PDF
    assert not list(consume.glob(".*.tmp"))  # atomic rename, no leftovers
    d = scan.to_dict()
    assert d["file_path"] == str(scan.file_path)
    assert d["copied_to"] == str(scan.copied_to)


async def test_copy_dir_failure_does_not_fail_scan(make_coord, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file in the way")
    coord = make_coord(FakeClient(docs=[[VALID_PDF]]), copy_dir=blocker)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert scan.copied_to is None
    assert scan.file_path.exists()


async def test_start_after_terminal_is_allowed(make_coord):
    coord = make_coord(FakeClient(docs=[[VALID_PDF]]))
    scan1 = await coord.start_scan()
    await _drive(coord, scan1)
    assert scan1.state == "completed"
    # current is held terminal briefly; a new start must still be accepted.
    coord._client._docs = [[VALID_PDF]]
    scan2 = await coord.start_scan()
    await _drive(coord, scan2)
    assert scan2.state == "completed"
    assert scan2.scan_id != scan1.scan_id


@pytest.mark.parametrize("separate_pages", [False, True])
async def test_rotate_duplex_backs(make_coord, separate_pages):
    from pypdf import PdfReader

    # Rotation must use the final page order, including one PDF per download.
    docs = [[real_pdf()]] * 4 if separate_pages else [[real_pdf(4)]]
    client = FakeClient(docs=docs, source="Feeder", caps=CAPS)
    coord = make_coord(client, default_duplex=True, rotate_duplex_backs=True)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    pages = PdfReader(str(scan.file_path)).pages
    assert [p.rotation for p in pages] == [0, 180, 0, 180]
    assert not list(coord._storage.glob("*.rot"))


async def test_no_rotation_by_default(make_coord):
    from pypdf import PdfReader

    client = FakeClient(docs=[[real_pdf(2)]], source="Feeder", caps=CAPS)
    coord = make_coord(client, default_duplex=True)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert [p.rotation for p in PdfReader(str(scan.file_path)).pages] == [0, 0]


async def test_cancel_during_job_creation_never_revives_scan(make_coord):
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowCreate(FakeClient):
        async def create_job(self, **kwargs):
            entered.set()
            await release.wait()
            return await super().create_job(**kwargs)

    client = SlowCreate(docs=[[VALID_PDF]])
    coord = make_coord(client)
    scan = await coord.start_scan()
    await entered.wait()
    assert await coord.async_cancel(scan.scan_id)
    with pytest.raises(ScanBusyError):
        await coord.start_scan()
    release.set()
    await _drive(coord, scan)
    assert scan.state == "canceled"
    assert scan.file_path is None
    assert client.deleted == [scan.job_url]


async def test_cancel_interrupts_stalled_stream_and_cleans_files(make_coord):
    client = FakeClient(hang=True)
    coord = make_coord(client)
    scan = await coord.start_scan()
    await _wait_for(lambda: bool(list(coord._storage.glob("*.part*"))))
    task = coord._driver_tasks[scan.scan_id]
    assert await coord.async_cancel(scan.scan_id)
    async with asyncio.timeout(2):
        await task
    assert scan.state == "canceled"
    assert client.deleted == [scan.job_url]
    assert not list(coord._storage.iterdir())


async def test_shutdown_cleans_scratch_and_own_server_job(make_coord):
    client = FakeClient(hang=True)
    coord = make_coord(client)
    scan = await coord.start_scan()
    await _wait_for(lambda: bool(list(coord._storage.glob("*.part*"))))
    await coord.async_shutdown()
    assert not list(coord._storage.iterdir())
    assert client.deleted == [scan.job_url]
    with pytest.raises(ScanBusyError):
        await coord.start_scan()


async def test_shutdown_interrupts_source_detection(make_coord):
    entered = asyncio.Event()

    class SlowDetect(FakeClient):
        async def detect_source(self):
            entered.set()
            await asyncio.Event().wait()

    client = SlowDetect()
    coord = make_coord(client)
    start = asyncio.create_task(coord.start_scan())
    await entered.wait()
    await coord.async_shutdown()
    assert start.cancelled()
    assert coord.current is None
    assert client.closed


@pytest.mark.parametrize("failure", ["network", "disk"])
async def test_later_document_error_fails_batch(make_coord, monkeypatch, failure):
    from custom_components.escl_scan.coordinator import _PdfFileWriter

    class BrokenStream(FakeClient):
        async def iter_next_document(self, url):
            if not self._docs:
                raise OSError("connection lost")
            async for chunk in super().iter_next_document(url):
                yield chunk

    client = BrokenStream(docs=[[real_pdf()]])
    coord = make_coord(client)
    if failure == "disk":
        original = _PdfFileWriter.open

        def fail_second(writer):
            if str(writer.path).endswith("part1"):
                raise OSError("disk full")
            original(writer)

        monkeypatch.setattr(_PdfFileWriter, "open", fail_second)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed"
    assert not list(coord._storage.iterdir())


async def test_aborted_scan_is_not_copied(make_coord, tmp_path):
    consume = tmp_path / "consume"
    coord = make_coord(
        FakeClient(docs=[[real_pdf()]], job_state="Aborted"), copy_dir=consume
    )
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "aborted"
    assert scan.copied_to is None
    assert not consume.exists()
    assert not scan.file_path.exists()


async def test_file_job_finishes_worker_before_cancellation_cleanup(make_coord):
    import threading

    entered, release = threading.Event(), threading.Event()
    coord = make_coord(FakeClient())

    def operation():
        entered.set()
        assert release.wait(2)

    task = asyncio.create_task(coord._file_job(operation))
    await _wait_for(entered.is_set)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_purge_cannot_delete_new_scan_scratch_files(make_coord):
    import threading

    entered, release = threading.Event(), threading.Event()
    client = FakeClient(hang=True)
    coord = make_coord(client)
    purge = coord._ensure_storage_and_purge

    def slow_purge():
        entered.set()
        assert release.wait(2)
        return purge()

    coord._ensure_storage_and_purge = slow_purge
    sweep = asyncio.create_task(coord.async_purge_now())
    await _wait_for(entered.is_set)
    await coord.start_scan()
    assert client.create_kwargs is None
    release.set()
    await sweep
    await _wait_for(lambda: bool(list(coord._storage.glob("*.part*"))))
    await coord.async_shutdown()
    assert not list(coord._storage.iterdir())


async def test_rotate_preserves_metadata(make_coord):
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": "Original title"})
    buf = io.BytesIO()
    writer.write(buf)
    coord = make_coord(
        FakeClient(docs=[[buf.getvalue()]], source="Feeder", caps=CAPS),
        default_duplex=True, rotate_duplex_backs=True,
    )
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert PdfReader(scan.file_path).metadata.title == "Original title"
    assert scan.bytes_written == scan.file_path.stat().st_size


async def test_capabilities_failure_backs_off_and_recovers(make_coord, monkeypatch):
    from unittest.mock import AsyncMock

    client = FakeClient()
    get_caps = AsyncMock(side_effect=OSError("unsupported endpoint"))
    monkeypatch.setattr(client, "get_capabilities", get_caps)
    coord = make_coord(client)
    assert await coord.async_refresh_capabilities() is None
    assert await coord.async_refresh_capabilities() is None
    get_caps.assert_awaited_once()
    coord.capability_cache._retry_at = 0
    get_caps.side_effect = None
    get_caps.return_value = CAPS
    assert await coord.async_refresh_capabilities() is CAPS


async def test_dpi_snap_for_duplex_feeder(make_coord):
    caps = ScannerCapabilities(
        adf_duplex=True, resolutions=[300, 600, 1200],
        source_resolutions={"FeederDuplex": [300]},
    )
    client = FakeClient(docs=[[real_pdf()]], source="Feeder", caps=caps)
    coord = make_coord(client)
    scan = await coord.start_scan(dpi=1200, duplex=True)
    await _drive(coord, scan)
    assert scan.dpi == 300
    assert client.create_kwargs["dpi"] == 300


async def test_poll_reports_pause_and_resume(make_coord, monkeypatch):
    monkeypatch.setattr("custom_components.escl_scan.coordinator.POLL_INTERVAL", 0.01)
    client = FakeClient(hang=True, job_state="ProcessingStopped")
    coord = make_coord(client)
    scan = await coord.start_scan()
    await _wait_for(lambda: scan.state == "processing-stopped")
    client.job_state = "Processing"
    await _wait_for(lambda: scan.state == "processing")


async def test_poll_abort_interrupts_stalled_document(make_coord, monkeypatch):
    monkeypatch.setattr("custom_components.escl_scan.coordinator.POLL_INTERVAL", 0.01)
    client = FakeClient(hang=True, job_state="Aborted")
    coord = make_coord(client)
    scan = await coord.start_scan()
    task = coord._driver_tasks[scan.scan_id]
    async with asyncio.timeout(2):
        await task
    assert scan.state == "aborted"
    assert not list(coord._storage.iterdir())
    assert client.deleted == [scan.job_url]


async def test_corrupt_pdf_with_header_and_eof_is_rejected(make_coord):
    coord = make_coord(FakeClient(docs=[[b"%PDF-1.4\nnot a page tree\n%%EOF\n"]]))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed"
    assert "assemble PDF" in scan.error
    assert not scan.file_path.exists()


async def test_cancel_during_pdf_assembly_waits_and_removes_output(make_coord, monkeypatch):
    import threading

    from custom_components.escl_scan import coordinator as module

    entered, release = threading.Event(), threading.Event()
    original = module._count_pdf_pages

    def delayed_count(path):
        entered.set()
        assert release.wait(2)
        return original(path)

    monkeypatch.setattr(module, "_count_pdf_pages", delayed_count)
    coord = make_coord(FakeClient(docs=[[VALID_PDF]]))
    scan = await coord.start_scan()
    task = coord._driver_tasks[scan.scan_id]
    await _wait_for(entered.is_set)
    assert await coord.async_cancel(scan.scan_id)
    release.set()
    await task
    assert scan.state == "canceled"
    assert not list(coord._storage.iterdir())


async def test_cancel_is_too_late_once_folder_publication_begins(make_coord, tmp_path, monkeypatch):
    import threading

    from custom_components.escl_scan import coordinator as module

    entered, release = threading.Event(), threading.Event()
    original = module._copy_into

    def delayed_copy(hass, src, directory):
        entered.set()
        assert release.wait(2)
        return original(hass, src, directory)

    monkeypatch.setattr(module, "_copy_into", delayed_copy)
    coord = make_coord(FakeClient(docs=[[VALID_PDF]]), copy_dir=tmp_path / "consume")
    scan = await coord.start_scan()
    await _wait_for(entered.is_set)
    assert not await coord.async_cancel(scan.scan_id)
    release.set()
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert scan.copied_to.exists()


async def test_failed_copy_removes_its_temporary_file(make_coord, tmp_path, monkeypatch):
    from custom_components.escl_scan import coordinator as module

    def failed_copy(src, dest):
        dest.write(b"partial copy")
        raise OSError("disk full")

    monkeypatch.setattr(module.shutil, "copyfileobj", failed_copy)
    consume = tmp_path / "consume"
    coord = make_coord(FakeClient(docs=[[VALID_PDF]]), copy_dir=consume)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert scan.copied_to is None
    assert scan.file_path.read_bytes() == VALID_PDF
    assert not list(consume.iterdir())


async def test_shutdown_waits_for_running_purge_worker(make_coord):
    import threading

    entered, release = threading.Event(), threading.Event()
    coord = make_coord(FakeClient())
    original = coord._ensure_storage_and_purge

    def delayed_purge():
        entered.set()
        assert release.wait(2)
        return original()

    coord._ensure_storage_and_purge = delayed_purge
    purge = asyncio.create_task(coord.async_purge_now())
    await _wait_for(entered.is_set)
    shutdown = asyncio.create_task(coord.async_shutdown())
    await asyncio.sleep(0)
    assert not shutdown.done()
    release.set()
    await shutdown
    assert purge.cancelled()
    assert not coord._purge_tasks


async def test_shutdown_recovers_job_location_from_inflight_post(make_coord):
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowCreate(FakeClient):
        async def create_job(self, **kwargs):
            entered.set()
            await release.wait()
            return await super().create_job(**kwargs)

    client = SlowCreate()
    coord = make_coord(client)
    scan = await coord.start_scan()
    await entered.wait()
    shutdown = asyncio.create_task(coord.async_shutdown())
    await asyncio.sleep(0)
    assert not shutdown.done()
    release.set()
    await shutdown
    assert client.deleted == [scan.job_url]
    assert client.closed
    assert not coord._driver_tasks


async def test_merge_preserves_content_streams_after_inputs_close(make_coord):
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import DecodedStreamObject, NameObject

    docs = []
    expected = [b"q 1 0 0 1 10 20 cm Q\n", b"q 1 0 0 1 30 40 cm Q\n"]
    for content in expected:
        writer = PdfWriter()
        page = writer.add_blank_page(width=200, height=200)
        stream = DecodedStreamObject()
        stream.set_data(content)
        page[NameObject("/Contents")] = writer._add_object(stream)
        buf = io.BytesIO()
        writer.write(buf)
        docs.append([buf.getvalue()])
    coord = make_coord(FakeClient(docs=docs))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed"
    pages = PdfReader(scan.file_path).pages
    assert [page.get_contents().get_data() for page in pages] == expected


async def test_capability_refresh_cannot_change_region_between_manual_passes(make_coord):
    client = TwoPassClient(marked_pdf([101]), marked_pdf([201]))
    client.caps = ScannerCapabilities(adf_max=(2550, 3300))
    coord = make_coord(client)
    scan = await coord.start_scan(duplex=True)
    await _wait_for(lambda: scan.state == "awaiting-back-sides")
    assert scan.region == (2550, 3300)
    assert client.create_kwargs["height"] == 3300
    client.caps = ScannerCapabilities(adf_max=(2550, 4200))
    coord.capability_cache._expires_at = 0
    await coord.async_refresh_capabilities()
    await coord.async_scan_backs(scan.scan_id)
    await _drive(coord, scan)
    assert scan.state == "completed"
    assert client.create_kwargs["height"] == 3300


def image_bytes(width, fmt):
    from PIL import Image
    stream = io.BytesIO()
    with Image.new("RGB", (width, 100), "white") as image:
        image.save(stream, fmt)
    return stream.getvalue()


@pytest.mark.parametrize("fmt,mime", [("JPEG", "image/jpeg"), ("PNG", "image/png")])
async def test_image_manual_duplex_freezes_format_and_orders_pages(make_coord, fmt, mime):
    from pypdf import PdfReader

    from custom_components.escl_scan.scan_profiles import SettingProfile

    class ImageClient(TwoPassClient):
        async def create_job(self, **kwargs):
            self.create_calls += 1
            self.create_kwargs = kwargs
            self._docs = [[page] for page in self.passes.pop(0)]
            return f"https://scanner/eSCL/ScanJobs/j{self.create_calls}"

    client = ImageClient([image_bytes(100, fmt), image_bytes(200, fmt)],
                         [image_bytes(400, fmt), image_bytes(300, fmt)])
    client.caps.setting_profiles = {"Feeder": [SettingProfile(formats=(mime,), resolutions=(300,))]}
    coord = make_coord(client)
    scan = await coord.start_scan(duplex=True, page_size="letter")
    await _wait_for(lambda: scan.state == "awaiting-back-sides")
    assert scan.document_format == mime and not scan.file_path.exists()
    first = dict(client.create_kwargs)
    # A capability refresh cannot change an already accepted two-pass job.
    client.caps.setting_profiles["Feeder"] = [SettingProfile(formats=("application/pdf",))]
    await coord.async_scan_backs(scan.scan_id, reverse_back_order=True)
    await _drive(coord, scan)
    assert scan.state == "completed" and scan.pages_done == 4
    assert client.create_kwargs == first
    assert [float(page.mediabox.width) for page in PdfReader(scan.file_path).pages] == [24,72,48,96]


async def test_image_pixel_budget_rejects_before_consuming_paper(make_coord):
    from custom_components.escl_scan.scan_profiles import SettingProfile
    caps = ScannerCapabilities(
        setting_profiles={"Platen": [SettingProfile(formats=("image/png",))]})
    client = FakeClient(caps=caps)
    with pytest.raises(ValueError, match="40 megapixels"):
        await make_coord(client).start_scan(source="Platen", dpi=1200)
    assert client.create_kwargs is None


async def test_feeder_falls_back_to_native_pdf_beyond_image_pixel_budget(make_coord):
    from custom_components.escl_scan.scan_profiles import SettingProfile
    caps = ScannerCapabilities(setting_profiles={"Feeder": [
        SettingProfile(formats=("application/pdf", "image/jpeg"))]})
    client = FakeClient(caps=caps)
    coord = make_coord(client)
    scan = await coord.start_scan(source="Feeder", dpi=300)
    await _drive(coord, scan)
    assert client.create_kwargs["document_format"] == "image/jpeg"
    scan = await coord.start_scan(source="Feeder", dpi=1200)
    await _drive(coord, scan)
    assert client.create_kwargs["document_format"] == "application/pdf"


async def test_cancel_during_image_conversion_waits_for_cleanup(make_coord, monkeypatch):
    import threading

    from custom_components.escl_scan.coordinator import _PdfFileWriter
    from custom_components.escl_scan.scan_profiles import SettingProfile
    entered, release = threading.Event(), threading.Event()
    original = _PdfFileWriter.convert_image
    def convert(writer, mime, dpi):
        entered.set()
        assert release.wait(3)
        original(writer, mime, dpi)
    monkeypatch.setattr(_PdfFileWriter, "convert_image", convert)
    caps = ScannerCapabilities(
        setting_profiles={"Platen": [SettingProfile(formats=("image/png",))]})
    coord = make_coord(FakeClient(docs=[[image_bytes(100, "PNG")]], caps=caps))
    scan = await coord.start_scan()
    try:
        await _wait_for(entered.is_set)
        task = asyncio.create_task(coord.async_cancel(scan.scan_id))
        await asyncio.sleep(0)
        release.set()
        await task
        await _drive(coord, scan)
        assert scan.state == "canceled" and not list(coord._storage.iterdir())
    finally:
        release.set()


async def test_explicit_duplex_never_silently_scans_glass(make_coord):
    client = FakeClient(source="Platen")
    with pytest.raises(ValueError, match="requires the feeder"):
        await make_coord(client).start_scan(duplex=True)
    assert client.create_kwargs is None


@pytest.mark.parametrize("mode", ["bundle", "separate", "manual"])
async def test_scan_storage_limit_covers_whole_scan_and_preserves_latest(
    make_coord, monkeypatch, mode,
):
    from custom_components.escl_scan import coordinator as module

    client = FakeClient(docs=[[VALID_PDF]])
    coord = make_coord(client)
    previous = await coord.start_scan()
    await _drive(coord, previous)
    before = coord.latest.snapshot()
    monkeypatch.setattr(module, "MAX_SCAN_BYTES", 2 * len(VALID_PDF) - 1, raising=False)
    if mode == "manual":
        client = TwoPassClient(VALID_PDF, VALID_PDF)
        coord._client = client
        scan = await coord.start_scan(source="Feeder", duplex=True)
        await _wait_for(lambda: scan.state == "awaiting-back-sides")
        await coord.async_scan_backs(scan.scan_id)
    else:
        client._docs = ([[VALID_PDF, b" " * len(VALID_PDF)]] if mode == "bundle"
                        else [[VALID_PDF], [VALID_PDF]])
        scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed"
    assert "scan size limit" in scan.error
    assert not coord._driver_tasks and not coord._back_events
    assert coord.latest.snapshot() == before
    assert set(coord._storage.iterdir()) == {previous.file_path}
    assert previous.file_path.read_bytes() == VALID_PDF
    assert await coord.async_download_file(previous.scan_id) == (
        previous.file_path, previous.filename,
    )


async def test_low_disk_space_stops_before_creating_job(make_coord, monkeypatch):
    from types import SimpleNamespace

    from custom_components.escl_scan import coordinator as module

    client = FakeClient(docs=[[VALID_PDF]])
    coord = make_coord(client)
    monkeypatch.setattr(module.shutil, "disk_usage", lambda p: SimpleNamespace(free=0))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed"
    assert "free space" in scan.error
    assert client.create_kwargs is None and client.deleted == []
    assert not list(coord._storage.iterdir()) and not coord._driver_tasks


def test_scratch_cleanup_unlinks_even_when_close_fails(tmp_path):
    import errno

    from custom_components.escl_scan.coordinator import _PdfFileWriter

    writer = _PdfFileWriter(tmp_path / "scan.pdf.part0")
    writer.open()
    writer.write(b"partial scan")
    real_file = writer._f

    class FullOnClose:
        def close(self):
            real_file.close()
            raise OSError(errno.ENOSPC, "No space left on device")

    writer._f = FullOnClose()
    writer.cleanup()
    assert not writer.path.exists()
    assert writer._f is None


@pytest.mark.parametrize("extra", [0, 1], ids=["at-limit", "one-byte-over"])
async def test_scan_storage_exact_boundary(make_coord, monkeypatch, extra):
    from custom_components.escl_scan import coordinator as module

    monkeypatch.setattr(module, "MAX_SCAN_BYTES", len(VALID_PDF))
    coord = make_coord(FakeClient(docs=[[VALID_PDF, b" " * extra]]))
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == ("completed" if extra == 0 else "failed")
    assert scan.document_bytes == len(VALID_PDF)
    assert not list(coord._storage.glob("*.part*"))


async def test_disk_space_rechecked_mid_download_and_stream_closed(make_coord, monkeypatch):
    from types import SimpleNamespace

    from custom_components.escl_scan import coordinator as module

    free = 2 * module.MIN_FREE_BYTES
    closed = False

    class ChangingDisk(FakeClient):
        async def iter_next_document(self, url):
            nonlocal free, closed
            try:
                yield b"%PDF-" + b"x" * (1024 * 1024 - 5)
                free = module.MIN_FREE_BYTES
                yield b"x"
            finally:
                closed = True

    monkeypatch.setattr(module.shutil, "disk_usage", lambda p: SimpleNamespace(free=free))
    client = ChangingDisk()
    coord = make_coord(client)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed" and "free space" in scan.error
    assert closed and client.deleted == [scan.job_url]
    assert not coord._driver_tasks and not list(coord._storage.iterdir())


async def test_storage_limit_closes_stream_without_consuming_rest(make_coord, monkeypatch):
    from custom_components.escl_scan import coordinator as module

    closed, consumed = False, False

    class EndlessBody(FakeClient):
        async def iter_next_document(self, url):
            nonlocal closed, consumed
            try:
                yield b"x" * 11
                consumed = True
                await asyncio.Event().wait()
            finally:
                closed = True

    monkeypatch.setattr(module, "MAX_SCAN_BYTES", 10)
    coord = make_coord(EndlessBody())
    scan = await coord.start_scan()
    await asyncio.wait_for(coord._driver_tasks[scan.scan_id], 2)
    assert scan.state == "failed" and closed and not consumed
    assert not list(coord._storage.iterdir())


@pytest.mark.parametrize("stage", ["write", "close", "merge", "rotation", "interleave", "image"])
async def test_disk_full_during_storage_cleans_up_and_allows_next_scan(
    make_coord, monkeypatch, stage,
):
    import errno

    from custom_components.escl_scan import coordinator as module
    from custom_components.escl_scan.scan_profiles import SettingProfile

    payload = image_bytes(100, "PNG") if stage == "image" else VALID_PDF
    if stage == "interleave":
        client = TwoPassClient(payload, payload)
    else:
        client = FakeClient(docs=[[payload], [payload]] if stage == "merge" else [[payload]])
    if stage == "image":
        client.caps = ScannerCapabilities(
            setting_profiles={"Platen": [SettingProfile(formats=("image/png",))]})
    elif stage == "rotation":
        client.caps = ScannerCapabilities(adf_duplex=True)
        client._docs = [[real_pdf(2)]]
    coord = make_coord(client, rotate_duplex_backs=stage == "rotation")
    original_write, original_close = module._StorageFile.write, module._StorageFile.close
    injected = False

    def write(stream, data):
        nonlocal injected
        count = original_write(stream, data)
        name = str(stream.name)
        match = ((stage == "write" and ".part" in name)
                 or (stage == "merge" and name.endswith(".pdf"))
                 or (stage == "rotation" and name.endswith(".rot"))
                 or (stage == "interleave" and name.endswith(".duplex"))
                 or (stage == "image" and name.endswith(".image-pdf")))
        if match and not injected:
            injected = True
            raise OSError(errno.ENOSPC, "No space left on device")
        return count

    def close(stream):
        nonlocal injected
        original_close(stream)
        if stage == "close" and not injected:
            injected = True
            raise OSError(errno.EDQUOT, "Disk quota exceeded")

    monkeypatch.setattr(module._StorageFile, "write", write)
    monkeypatch.setattr(module._StorageFile, "close", close)
    scan = await coord.start_scan(
        source="Feeder" if stage in ("rotation", "interleave") else "Platen",
        duplex=stage in ("rotation", "interleave"),
    )
    if stage == "interleave":
        await _wait_for(lambda: scan.state == "awaiting-back-sides")
        await coord.async_scan_backs(scan.scan_id)
    await _drive(coord, scan)
    assert injected and scan.state == "failed" and "free space" in scan.error
    assert not coord._driver_tasks and not coord._back_events
    assert not list(coord._storage.iterdir()) and coord.latest.snapshot() is None
    assert scan.to_dict()["file_url"] is None
    # Removing the local fault lets the next explicit scan succeed.
    coord._client = FakeClient(docs=[[payload]], caps=client.caps)
    retry = await coord.start_scan(source="Platen", duplex=False)
    await _drive(coord, retry)
    assert retry.state == "completed"


async def test_image_conversion_counts_toward_total_budget(make_coord, monkeypatch):
    from custom_components.escl_scan import coordinator as module
    from custom_components.escl_scan.scan_profiles import SettingProfile

    payload = image_bytes(100, "PNG")
    caps = ScannerCapabilities(
        setting_profiles={"Platen": [SettingProfile(formats=("image/png",))]})
    client = FakeClient(docs=[[payload]], caps=caps)
    coord = make_coord(client)
    previous = await coord.start_scan()
    await _drive(coord, previous)
    assert previous.bytes_written > len(payload)
    before = coord.latest.snapshot()
    # First converted PDF fits; the second raw image fits, but its PDF cannot.
    monkeypatch.setattr(module, "MAX_SCAN_BYTES", previous.bytes_written + len(payload))
    client._docs = [[payload], [payload]]
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed" and "scan size limit" in scan.error
    assert coord.latest.snapshot() == before
    assert set(coord._storage.iterdir()) == {previous.file_path}


async def test_cancel_during_disk_preflight_cannot_create_job(make_coord, monkeypatch):
    import threading

    from custom_components.escl_scan import coordinator as module

    entered, release = threading.Event(), threading.Event()
    original = module._require_storage_space

    def delayed(directory, needed=0):
        entered.set()
        assert release.wait(3)
        return original(directory, needed)

    monkeypatch.setattr(module, "_require_storage_space", delayed)
    client = FakeClient(docs=[[VALID_PDF]])
    coord = make_coord(client)
    scan = await coord.start_scan()
    try:
        await _wait_for(entered.is_set)
        assert await coord.async_cancel(scan.scan_id)
        release.set()
        await _drive(coord, scan)
        assert scan.state == "canceled" and client.create_kwargs is None
        assert not coord._driver_tasks and not list(coord._storage.iterdir())
    finally:
        release.set()


async def test_low_space_on_copy_destination_preserves_local_pdf(make_coord, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from custom_components.escl_scan import coordinator as module

    dest = tmp_path / "copies"
    dest.mkdir()
    previous = dest / "previous.pdf"
    previous.write_bytes(VALID_PDF)
    monkeypatch.setattr(module.shutil, "disk_usage", lambda p: SimpleNamespace(
        free=module.MIN_FREE_BYTES + (len(VALID_PDF) - 1 if p == dest else module.MAX_SCAN_BYTES)))
    coord = make_coord(FakeClient(docs=[[VALID_PDF]]), copy_dir=dest)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed" and scan.copied_to is None
    assert scan.file_path.read_bytes() == VALID_PDF
    assert set(dest.iterdir()) == {previous} and previous.read_bytes() == VALID_PDF
    assert await coord.async_download_file(scan.scan_id) == (scan.file_path, scan.filename)


def test_generated_pdf_writer_bounds_seek_and_growth(tmp_path, monkeypatch):
    from custom_components.escl_scan import coordinator as module

    monkeypatch.setattr(module, "MAX_SCAN_BYTES", 10)
    path = tmp_path / "bounded.pdf"
    with module._StorageFile(path) as output:
        output.write(b"x" * 10)
        output.seek(0)
        output.write(b"abc")
        output.seek(0, 2)
        with pytest.raises(ValueError, match="scan size limit"):
            output.write(b"x")
    assert path.read_bytes() == b"abc" + b"x" * 7


async def test_unusable_storage_directory_does_not_consume_paper(make_coord):
    client = FakeClient(docs=[[VALID_PDF]])
    coord = make_coord(client)
    coord._storage.write_text("existing unrelated file")
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "failed" and client.create_kwargs is None
    assert coord._storage.read_text() == "existing unrelated file"


@pytest.mark.parametrize("exit_kind", ["cancel", "shutdown", "disconnect"])
async def test_interrupted_partial_write_keeps_previous_result(make_coord, exit_kind):
    coord = make_coord(FakeClient(docs=[[VALID_PDF]]))
    previous = await coord.start_scan()
    await _drive(coord, previous)
    before = coord.latest.snapshot()
    written, closed = asyncio.Event(), asyncio.Event()

    class Interrupted(FakeClient):
        async def iter_next_document(self, url):
            try:
                yield VALID_PDF[:100]
                written.set()
                if exit_kind == "disconnect":
                    raise ConnectionError("scanner disconnected")
                await asyncio.Event().wait()
            finally:
                closed.set()

    client = Interrupted()
    coord._client = client
    scan = await coord.start_scan()
    task = coord._driver_tasks[scan.scan_id]
    await asyncio.wait_for(written.wait(), 2)
    if exit_kind == "cancel":
        await coord.async_cancel(scan.scan_id)
        await task
    elif exit_kind == "shutdown":
        await coord.async_shutdown()
    else:
        await task
    assert closed.is_set() and client.deleted == [scan.job_url]
    assert not coord._driver_tasks and scan.to_dict()["file_url"] is None
    assert coord.latest.snapshot() == before
    assert set(coord._storage.iterdir()) == {previous.file_path}
    assert previous.file_path.read_bytes() == VALID_PDF


async def test_low_disk_before_manual_backs_does_not_start_second_job(make_coord, monkeypatch):
    from types import SimpleNamespace

    from custom_components.escl_scan import coordinator as module

    client = TwoPassClient(VALID_PDF, VALID_PDF)
    coord = make_coord(client)
    scan = await coord.start_scan(duplex=True)
    await _wait_for(lambda: scan.state == "awaiting-back-sides")
    monkeypatch.setattr(module.shutil, "disk_usage", lambda p: SimpleNamespace(free=0))
    await coord.async_scan_backs(scan.scan_id)
    await _drive(coord, scan)
    assert scan.state == "failed" and "free space" in scan.error
    assert client.create_calls == 1 and not coord._back_events
    assert not list(coord._storage.iterdir()) and not coord._driver_tasks


@pytest.mark.parametrize("stage", ["merge", "rotation", "interleave"])
async def test_generated_pdf_overflow_never_publishes(make_coord, monkeypatch, stage):
    from pypdf import PdfWriter

    from custom_components.escl_scan import coordinator as module

    payload = real_pdf(2) if stage == "rotation" else VALID_PDF
    client = (TwoPassClient(payload, payload) if stage == "interleave" else
              FakeClient(docs=[[payload], [payload]] if stage == "merge" else [[payload]],
                         caps=ScannerCapabilities(adf_duplex=stage == "rotation")))
    monkeypatch.setattr(module, "MAX_SCAN_BYTES", 2 * len(payload) + 1024)
    original = PdfWriter.write
    attempted = False

    def expanded(writer, output):
        nonlocal attempted
        result = original(writer, output)
        attempted = True
        # Simulate serialized output growing beyond the bounded input PDFs.
        output.write(b" " * (module.MAX_SCAN_BYTES + 1))
        return result

    monkeypatch.setattr(PdfWriter, "write", expanded)
    coord = make_coord(client, rotate_duplex_backs=stage == "rotation")
    scan = await coord.start_scan(source="Feeder", duplex=stage != "merge")
    if stage == "interleave":
        await _wait_for(lambda: scan.state == "awaiting-back-sides")
        await coord.async_scan_backs(scan.scan_id)
    await _drive(coord, scan)
    assert attempted and scan.state == "failed" and "scan size limit" in scan.error
    assert coord.latest.snapshot() is None and scan.to_dict()["file_url"] is None
    assert not coord._driver_tasks and not list(coord._storage.iterdir())


async def test_copy_rechecks_redirected_folder(hass, make_coord, tmp_path):
    from homeassistant.helpers import issue_registry as ir

    hass.config.config_dir = str(tmp_path)
    public = tmp_path / "www"
    public.mkdir()
    folder = tmp_path / "consume"
    folder.mkdir()
    coord = make_coord(FakeClient(docs=[[VALID_PDF]]), copy_dir=folder, entry_id="test")
    folder.rmdir()
    folder.symlink_to(public, target_is_directory=True)
    scan = await coord.start_scan()
    await _drive(coord, scan)
    assert scan.state == "completed" and scan.copied_to is None
    assert scan.file_path.read_bytes() == VALID_PDF
    assert not list(public.iterdir())
    assert ir.async_get(hass).async_get_issue("escl_scan", "unsafe_copy_test")
