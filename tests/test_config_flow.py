"""Config- and options-flow tests."""
from ipaddress import ip_address
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries, data_entry_flow
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.escl_scan.config_flow import ZeroconfServiceInfo
from custom_components.escl_scan.const import (
    CONF_BASE_PATH,
    CONF_COPY_DIR,
    CONF_DEFAULT_DPI,
    CONF_FILE_TTL,
    CONF_HOST,
    CONF_PORT,
    CONF_USE_TLS,
    DOMAIN,
)
from custom_components.escl_scan.scanner import ScannerCapabilities

_OK = "custom_components.escl_scan.config_flow.ScannerClient.get_scanner_status"
_SETUP = "custom_components.escl_scan.async_setup_entry"
_CAPS = "custom_components.escl_scan.config_flow.ScannerClient.get_capabilities"


async def test_user_flow_success(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM

    caps = ScannerCapabilities(make_and_model="Canon TR8600", serial_number="ABC123")
    with patch(_OK, return_value=None), patch(_CAPS, return_value=caps):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.10"}
        )
        await hass.async_block_till_done()

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == "192.0.2.10"
    assert result["title"] == "Canon TR8600"
    assert result["result"].unique_id == "ABC123"


async def test_user_flow_without_capabilities_falls_back_to_host(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(_OK, return_value=None), patch(_CAPS, side_effect=OSError("404")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.10"}
        )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "192.0.2.10:443"


async def test_user_flow_cannot_connect(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(_OK, side_effect=OSError("refused")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.11"}
        )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["errors"]["base"] == "cannot_connect"


async def test_single_config_entry_aborts_second(hass: HomeAssistant):
    MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.0.2.10"}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


def _zeroconf(type_="_uscans._tcp.local.", port=443, props=None):
    return ZeroconfServiceInfo(
        ip_address=ip_address("192.0.2.20"),
        ip_addresses=[ip_address("192.0.2.20")],
        port=port,
        hostname="NPI1234.local.",
        type=type_,
        name=f"HP LaserJet MFP M234sdw [1234].{type_}",
        properties=props if props is not None else {
            "rs": "eSCL", "ty": "HP LaserJet MFP M234sdw", "UUID": "uuid-abc",
        },
    )


async def test_zeroconf_discovery_confirm_creates_entry(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=_zeroconf()
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "zeroconf_confirm"
    assert result["description_placeholders"]["name"] == "HP LaserJet MFP M234sdw"

    with patch(_SETUP, return_value=True), patch(_OK), patch(_CAPS, return_value=None):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["title"] == "HP LaserJet MFP M234sdw"
    assert result["result"].unique_id == "uuid-abc"
    data = result["data"]
    assert data[CONF_HOST] == "192.0.2.20"
    assert data[CONF_PORT] == 443
    assert data[CONF_USE_TLS] is True
    assert data[CONF_BASE_PATH] == "eSCL"


async def test_zeroconf_plain_http_and_custom_resource_path(hass: HomeAssistant):
    # HP advertises lowercase `uuid`; the lookup must be case-insensitive.
    info = _zeroconf("_uscan._tcp.local.", port=8080, props={"rs": "/escl/", "uuid": "u2"})
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=info
    )
    with patch(_SETUP, return_value=True), patch(_OK), patch(_CAPS, return_value=None):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["data"][CONF_USE_TLS] is False
    assert result["data"][CONF_PORT] == 8080
    assert result["data"][CONF_BASE_PATH] == "escl"
    assert result["result"].unique_id == "u2"
    # No `ty` → falls back to the service instance name.
    assert result["title"] == "HP LaserJet MFP M234sdw [1234]"


async def test_zeroconf_aborts_when_host_already_configured(hass: HomeAssistant):
    MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.0.2.20"}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=_zeroconf()
    )
    assert result["type"] == data_entry_flow.FlowResultType.ABORT


async def test_options_flow_saves_valid(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.0.2.10"})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == data_entry_flow.FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_HOST: "192.0.2.10", CONF_DEFAULT_DPI: 600, CONF_FILE_TTL: 120},
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DEFAULT_DPI] == 600


async def test_options_flow_rejects_copy_dir_outside_allowlist(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.0.2.10"})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_HOST: "192.0.2.10", CONF_COPY_DIR: "/definitely/not/allowed"},
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["errors"] == {CONF_COPY_DIR: "path_not_allowed"}


async def test_options_flow_accepts_allowed_copy_dir(hass: HomeAssistant, tmp_path):
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.0.2.10"})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_HOST: "192.0.2.10", CONF_COPY_DIR: f" {tmp_path}/consume "},
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_COPY_DIR] == f"{tmp_path}/consume"


async def test_options_flow_rejects_bad_dpi(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.0.2.10"})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(data_entry_flow.InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_HOST: "192.0.2.10", CONF_DEFAULT_DPI: 0, CONF_FILE_TTL: 120},
        )


async def test_discovery_uuid_reconciles_serial_id_and_preserves_options(hass):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="SERIAL-ONE",
                            data={CONF_HOST: "192.0.2.10", "discovery_uuid": "urn:uuid:{UUID-ABC}"},
                            options={CONF_HOST: "192.0.2.11"})
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=_zeroconf())
    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert entry.unique_id == "SERIAL-ONE"
    assert entry.options[CONF_HOST] == entry.data[CONF_HOST] == "192.0.2.20"


@pytest.mark.parametrize(
    ("verified", "expected_host"), [(False, "192.0.2.10"), (True, "192.0.2.20")],
)
async def test_rediscovery_never_sends_password_to_unverified_new_address(
    hass, verified, expected_host,
):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="uuid-abc",
        data={CONF_HOST: "192.0.2.10", "password": "secret", "verify_tls": verified},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=_zeroconf())
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == expected_host


@pytest.mark.parametrize(
    ("source", "saved_port", "options_port", "expected_port"),
    [
        (config_entries.SOURCE_USER, 80, None, 80),
        (config_entries.SOURCE_ZEROCONF, 8080, 80, 80),
        (config_entries.SOURCE_ZEROCONF, 80, None, 8080),
        # Saving options writes the unchanged port too; that is not an override.
        (config_entries.SOURCE_ZEROCONF, 80, 80, 8080),
    ],
)
async def test_rediscovery_keeps_user_port_and_refreshes_discovered_port(
    hass: HomeAssistant, source, saved_port, options_port, expected_port
):
    options = {} if options_port is None else {CONF_PORT: options_port}
    entry = MockConfigEntry(
        domain=DOMAIN,
        source=source,
        unique_id="uuid-abc",
        data={CONF_HOST: "192.0.2.10", CONF_PORT: saved_port, CONF_USE_TLS: False},
        options=options,
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=_zeroconf("_uscan._tcp.local.", port=8080),
    )

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "192.0.2.20"
    assert entry.options.keys() == options.keys()
    assert {**entry.data, **entry.options}[CONF_PORT] == expected_port


async def test_forms_serialize_for_frontend(hass: HomeAssistant):
    """HA serializes every form schema for the UI; custom validators break that (#11)."""
    from homeassistant.helpers import config_validation as cv
    try:
        from probatio import to_field_list
    except ImportError:  # HA before 2026.9 uses voluptuous_serialize.
        from voluptuous_serialize import convert as to_field_list

    user = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.0.2.10"})
    entry.add_to_hass(hass)
    options = await hass.config_entries.options.async_init(entry.entry_id)
    for result in (user, options):
        to_field_list(result["data_schema"], custom_serializer=cv.custom_serializer)


async def test_forms_reject_bad_base_path_and_normalize_good_one(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(_OK, return_value=None) as probe:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.10", CONF_BASE_PATH: "https://x/eSCL"}
        )
    assert result["errors"] == {CONF_BASE_PATH: "invalid_base_path"}
    probe.assert_not_called()

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.0.2.10"})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    bad = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_HOST: "192.0.2.10", CONF_BASE_PATH: "eSCL/../x"}
    )
    assert bad["errors"] == {CONF_BASE_PATH: "invalid_base_path"}
    good = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_HOST: "192.0.2.10", CONF_BASE_PATH: "/eSCL/"}
    )
    assert good["data"][CONF_BASE_PATH] == "eSCL"


def test_manual_scanner_paths_allow_root_and_bridges_but_not_escaped_urls():
    import voluptuous as vol

    from custom_components.escl_scan.config_flow import _base_path
    assert _base_path("/") == ""
    assert _base_path("/eSCL/device-one/") == "eSCL/device-one"
    for path in ("https://other/eSCL", "eSCL/../private", "eSCL%3fx=1", "eSCL%5cprivate"):
        with pytest.raises(vol.Invalid):
            _base_path(path)


async def test_discovery_validates_connection_before_creating_entry(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=_zeroconf()
    )
    assert result["data_schema"]({}) == {"relaxed_ciphers": False}
    with patch(_OK, side_effect=OSError("TLS handshake failure")), patch(
        "custom_components.escl_scan.config_flow.ScannerClient.async_close"
    ) as close:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert "TLS handshake failure" in result["description_placeholders"]["error_detail"]
    assert not hass.config_entries.async_entries(DOMAIN)
    close.assert_awaited_once()


async def test_discovery_legacy_ciphers_require_explicit_opt_in(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=_zeroconf()
    )
    with patch("custom_components.escl_scan.config_flow.ScannerClient", autospec=True) as cls:
        client = cls.return_value
        client.get_capabilities.return_value = None
        client.get_scanner_status.side_effect = OSError("TLS handshake failure")
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert cls.call_args.kwargs["relaxed_ciphers"] is False
        assert cls.call_args.kwargs["use_tls"] is True
        assert not hass.config_entries.async_entries(DOMAIN)
        client.get_scanner_status.side_effect = None
        with patch(_SETUP, return_value=True):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"relaxed_ciphers": True}
            )
        assert cls.call_args.kwargs["relaxed_ciphers"] is True
        assert client.async_close.await_count == 2
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"]["relaxed_ciphers"] is True
    assert result["data"][CONF_USE_TLS] is True
    assert result["result"].unique_id == "uuid-abc"


async def test_discovery_rechecks_single_scanner_after_probe(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF},
        data=_zeroconf("_uscan._tcp.local.", 8080),
    )
    assert result["data_schema"]({}) == {}

    async def another_flow_finishes():
        MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.0.2.99"}).add_to_hass(hass)

    with (
        patch(_OK, new=AsyncMock(side_effect=another_flow_finishes)),
        patch(_CAPS, return_value=None),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


@pytest.mark.parametrize("folder", ["www", "www/new", "alias/new", "other/../www/new"])
async def test_options_block_public_copy_destinations(hass, tmp_path, folder):
    hass.config.config_dir = str(tmp_path)
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    (tmp_path / "www").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path / "www", target_is_directory=True)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.0.2.10"})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_HOST: "192.0.2.10", CONF_COPY_DIR: str(tmp_path / folder)},
    )
    assert result["errors"] == {CONF_COPY_DIR: "public_copy_dir"}
