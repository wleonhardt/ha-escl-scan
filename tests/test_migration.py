"""Home Assistant setup and Repairs tests with isolated public and private files."""

from unittest.mock import patch

from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.escl_scan import migration as m
from custom_components.escl_scan.const import CONF_COPY_DIR, DOMAIN

NAME = "scan-20260601-123456-platen-0123456789ab.pdf"
PDF = b"%PDF-1.7\nexample\n%%EOF"


@pytest.fixture
def folders(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    public = tmp_path / "www" / "scanner"
    public.mkdir(parents=True)
    media = tmp_path / "media"
    media.mkdir()
    hass.config.media_dirs = {"local": str(media)}
    hass.config.allowlist_external_dirs = {str(media), str(tmp_path / "www")}
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Scanner",
        data={"host": "192.0.2.10"},
        options={CONF_COPY_DIR: str(public), "dpi": 300},
    )
    entry.add_to_hass(hass)
    return entry, public, media / DOMAIN


async def start(hass, entry, expected="form"):
    assert await async_setup_component(hass, "repairs", {})
    with (
        patch("custom_components.escl_scan._sync_lovelace_resources"),
        patch("custom_components.escl_scan.DeviceConnection.start"),
        patch(
            "custom_components.escl_scan.scanner.ScannerClient.get_capabilities",
            side_effect=OSError("offline"),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    manager = hass.data["repairs"]["flow_manager"]
    result = await manager.async_init(DOMAIN, data={"issue_id": m.issue_id(entry.entry_id)})
    assert result["type"] == expected
    return manager, result


async def test_setup_and_guided_migration(hass, folders):
    entry, public, target = folders
    src = public / NAME
    src.write_bytes(PDF)
    (public / "report.pdf").write_bytes(PDF)
    (public / NAME.replace("platen", "feeder")).write_bytes(b"not a pdf")
    (public / NAME.replace("123456-", "123457-")).symlink_to(src)
    (public / "nested").mkdir()
    (public / "nested" / NAME).write_bytes(PDF)
    manager, result = await start(hass, entry)
    assert hass.data[DOMAIN][entry.entry_id]["coordinator"]._copy_dir == target
    assert entry.options == {CONF_COPY_DIR: str(target), "dpi": 300}
    assert result["description_placeholders"]["count"] == "1"
    assert NAME in result["description_placeholders"]["files"]
    assert src.exists() and not (target / NAME).exists()
    with patch("homeassistant.components.persistent_notification.async_create") as notify:
        review = await manager.async_configure(result["flow_id"], {})
    assert "Secured 1" in notify.call_args.args[1]
    assert (target / NAME).read_bytes() == PDF and not src.exists()
    # A matching name that is not a PDF stays public: the repair must say so.
    assert review["type"] == "form" and review["step_id"] == "skipped"
    assert NAME.replace("platen", "feeder") in review["description_placeholders"]["files"]
    assert await m.pending(hass, entry.entry_id).async_load()
    done = await manager.async_configure(result["flow_id"], {})
    assert done["type"] == "create_entry"
    assert len(list(public.iterdir())) == 4
    assert (public / "nested" / NAME).read_bytes() == PDF
    assert not await m.pending(hass, entry.entry_id).async_load()
    assert not ir.async_get(hass).async_get_issue(DOMAIN, m.issue_id(entry.entry_id))


async def test_changed_list_collision_and_retry(hass, folders):
    entry, public, target = folders
    src = public / NAME
    src.write_bytes(PDF)
    await m.configure_copies(hass, entry)
    manager, result = await start(hass, entry)
    src.write_bytes(PDF + b"changed")
    changed = await manager.async_configure(result["flow_id"], {})
    assert changed["errors"]["base"] == "changed" and src.exists()
    (target / NAME).write_bytes(b"unrelated")
    failed = await manager.async_configure(result["flow_id"], {})
    assert failed["errors"]["base"] == "remaining" and src.exists()
    assert (target / NAME).read_bytes() == b"unrelated"
    (target / NAME).write_bytes(src.read_bytes())
    done = await manager.async_configure(result["flow_id"], {})
    assert done["type"] == "create_entry" and not src.exists()


@pytest.mark.parametrize("cause", ["symlink", "denied", "missing"])
async def test_unsafe_media_pauses_copies(hass, folders, cause):
    entry, public, target = folders
    if cause == "symlink":
        target.symlink_to(public, target_is_directory=True)
    elif cause == "denied":
        hass.config.allowlist_external_dirs = set()
    else:
        target.parent.rmdir()
    assert await m.configure_copies(hass, entry) is None
    assert entry.options[CONF_COPY_DIR] == str(public)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"unsafe_copy_{entry.entry_id}")


@pytest.mark.parametrize("cause", ["corrupt", "full", "link", "redirect"])
async def test_no_loss_on_copy_error(hass, folders, cause):
    entry, public, target = folders
    src = public / NAME
    src.write_bytes(PDF)
    await m.configure_copies(hass, entry)
    snapshot = await hass.async_add_executor_job(m.preview, hass, [str(public)])
    if cause == "link":
        (target / NAME).symlink_to(src)
    if cause == "redirect":
        target.rmdir()
        target.symlink_to(public, target_is_directory=True)

    def copy(source, output):
        if cause == "full":
            raise OSError("disk full")
        output.write(b"broken" if cause == "corrupt" else source.read())

    with patch.object(m.shutil, "copyfileobj", copy):
        assert await hass.async_add_executor_job(m.migrate, hass, *snapshot[:2]) == 0
    assert src.read_bytes() == PDF
    assert not list(target.glob("*.tmp"))


async def test_partial_migration_retry_only_remaining(hass, folders):
    entry, public, target = folders
    extra = NAME.replace("platen", "feeder")
    for name in (NAME, extra):
        (public / name).write_bytes(PDF)
    manager, form = await start(hass, entry)
    (target / NAME).write_bytes(b"other")
    result = await manager.async_configure(form["flow_id"], {})
    assert result["errors"]["base"] == "remaining"
    assert result["description_placeholders"]["count"] == "1"
    assert (public / NAME).exists() and not (public / extra).exists()
    assert (target / extra).read_bytes() == PDF
    assert await m.pending(hass, entry.entry_id).async_load()
    (target / NAME).rename(target / "unrelated.pdf")
    with patch("homeassistant.components.persistent_notification.async_create") as notify:
        done = await manager.async_configure(form["flow_id"], {})
    assert done["type"] == "create_entry"
    assert "Secured 2" in notify.call_args.args[1]
    assert (target / "unrelated.pdf").read_bytes() == b"other"
    assert not list(public.iterdir())


async def test_public_alias_and_pending_after_reload(hass, folders):
    entry, public, target = folders
    alias = target.parent / "alias"
    alias.symlink_to(public, target_is_directory=True)
    hass.config_entries.async_update_entry(entry, options={CONF_COPY_DIR: str(alias)})
    assert await m.configure_copies(hass, entry) == target
    ir.async_delete_issue(hass, DOMAIN, m.issue_id(entry.entry_id))
    assert await m.configure_copies(hass, entry) == target
    assert ir.async_get(hass).async_get_issue(DOMAIN, m.issue_id(entry.entry_id)).is_fixable
    await m.remove_migration(hass, entry.entry_id)
    assert not await m.pending(hass, entry.entry_id).async_load()


async def test_private_folder_unchanged(hass, folders):
    entry, _, target = folders
    custom = target.parent / "consume"
    hass.config_entries.async_update_entry(entry, options={CONF_COPY_DIR: str(custom)})
    assert await m.configure_copies(hass, entry) == custom
    assert not target.exists()
    assert not ir.async_get(hass).async_get_issue(DOMAIN, m.issue_id(entry.entry_id))


@pytest.mark.parametrize("existing", [None, b"unrelated", PDF])
async def test_migration_without_hard_links(hass, folders, existing):
    entry, public, target = folders
    src = public / NAME
    src.write_bytes(PDF)
    await m.configure_copies(hass, entry)
    snapshot = await hass.async_add_executor_job(m.preview, hass, [str(public)])
    if existing is not None:
        (target / NAME).write_bytes(existing)
    with patch.object(m.os, "link", side_effect=PermissionError("no hard links")):
        moved = await hass.async_add_executor_job(m.migrate, hass, *snapshot[:2])
    if existing == b"unrelated":
        assert moved == 0 and src.read_bytes() == PDF
        assert (target / NAME).read_bytes() == b"unrelated"
    else:
        assert moved == 1 and not src.exists()
        assert (target / NAME).read_bytes() == PDF
        if existing is None:
            assert (target / NAME).stat().st_mode & 0o777 == 0o600
    assert not list(target.glob(".*.tmp"))


async def test_failed_publication_without_hard_links_keeps_source(hass, folders):
    entry, public, target = folders
    src = public / NAME
    src.write_bytes(PDF)
    await m.configure_copies(hass, entry)
    snapshot = await hass.async_add_executor_job(m.preview, hass, [str(public)])
    with (
        patch.object(m.os, "link", side_effect=PermissionError("no hard links")),
        patch.object(m.os, "rename", side_effect=OSError("read-only")),
    ):
        assert await hass.async_add_executor_job(m.migrate, hass, *snapshot[:2]) == 0
    assert src.read_bytes() == PDF
    assert not list(target.iterdir())


async def test_linked_scan_is_listed_and_never_moved(hass, folders):
    entry, public, target = folders
    linked = public / NAME
    linked.write_bytes(PDF)
    m.os.link(linked, public / "other-name.pdf")
    manager, form = await start(hass, entry)
    assert form["description_placeholders"]["count"] == "0"
    review = await manager.async_configure(form["flow_id"], {})
    assert review["step_id"] == "skipped"
    assert NAME in review["description_placeholders"]["files"]
    done = await manager.async_configure(form["flow_id"], {})
    assert done["type"] == "create_entry"
    assert linked.read_bytes() == PDF and not (target / NAME).exists()
    assert not await m.pending(hass, entry.entry_id).async_load()
    assert not ir.async_get(hass).async_get_issue(DOMAIN, m.issue_id(entry.entry_id))


async def test_new_scan_during_skipped_review_returns_to_confirmation(hass, folders):
    entry, public, _ = folders
    (public / NAME).write_bytes(b"not a pdf")
    manager, form = await start(hass, entry)
    review = await manager.async_configure(form["flow_id"], {})
    assert review["step_id"] == "skipped"
    (public / NAME.replace("platen", "feeder")).write_bytes(PDF)
    again = await manager.async_configure(form["flow_id"], {})
    assert again["step_id"] == "confirm"
    assert again["description_placeholders"]["count"] == "1"


async def test_replaced_public_folder_can_be_dismissed_without_touching_files(hass, folders):
    entry, public, target = folders
    (public / NAME).write_bytes(PDF)
    await m.configure_copies(hass, entry)
    moved = public.with_name("moved")
    public.rename(moved)
    public.symlink_to(moved, target_is_directory=True)
    manager, menu = await start(hass, entry, "menu")
    assert menu["step_id"] == "unavailable" and menu["menu_options"] == ["confirm", "stop"]
    with patch("homeassistant.components.persistent_notification.async_create") as notify:
        done = await manager.async_configure(menu["flow_id"], {"next_step_id": "stop"})
    assert done["type"] == "create_entry"
    assert str(public) in notify.call_args.args[1]
    assert (moved / NAME).read_bytes() == PDF and not (target / NAME).exists()
    assert not await m.pending(hass, entry.entry_id).async_load()
    assert not ir.async_get(hass).async_get_issue(DOMAIN, m.issue_id(entry.entry_id))


async def test_unavailable_media_can_be_checked_again(hass, folders):
    entry, public, target = folders
    (public / NAME).write_bytes(PDF)
    await m.configure_copies(hass, entry)
    hidden = target.parent.with_name("media-away")
    target.parent.rename(hidden)
    manager, menu = await start(hass, entry, "menu")
    assert menu["step_id"] == "unavailable"
    hidden.rename(target.parent)
    form = await manager.async_configure(menu["flow_id"], {"next_step_id": "confirm"})
    assert form["type"] == "form" and form["step_id"] == "confirm"
    assert form["description_placeholders"]["count"] == "1"
    assert (public / NAME).exists()


async def test_stale_temporary_copies_are_removed_before_writing(hass, folders):
    import os
    import time

    from custom_components.escl_scan.coordinator import _copy_into

    entry, public, target = folders
    await m.configure_copies(hass, entry)
    old = time.time() - 7200
    stale = target / f".{'a' * 32}.tmp"
    fresh = target / f".{'b' * 32}.tmp"
    other = target / ".notes.tmp"
    link = target / f".{'c' * 32}.tmp"
    for path in (stale, fresh, other):
        path.write_bytes(PDF)
    link.symlink_to(other)
    for path in (stale, other):
        os.utime(path, (old, old))
    os.utime(link, (old, old), follow_symlinks=False)

    assert await hass.async_add_executor_job(m.migrate, hass, target, []) == 0
    assert not stale.exists()
    assert fresh.exists() and other.exists() and link.is_symlink()

    stale.write_bytes(PDF)
    os.utime(stale, (old, old))
    scan = public.parent / NAME
    scan.write_bytes(PDF)
    await hass.async_add_executor_job(_copy_into, hass, scan, target)
    assert not stale.exists() and (target / NAME).read_bytes() == PDF
    assert fresh.exists() and other.exists() and link.is_symlink()
