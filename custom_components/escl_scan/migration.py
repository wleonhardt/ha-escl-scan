"""Route public scan copies to private media and recover confirmed old PDFs."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import uuid

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .const import CONF_COPY_DIR, DOMAIN
from .copy_policy import (
    UnsafeCopy,
    private_directory,
    remove_stale_temporary,
    update_copy_issue,
)

_LOGGER = logging.getLogger(__name__)
_NAME = re.compile(r"scan-[0-9]{8}-[0-9]{6}-(?:feeder|platen)-[a-f0-9]{12}\.pdf")


def pending(hass: HomeAssistant, entry_id: str) -> Store:
    """Keep the former destination across reloads without exposing it in diagnostics."""
    return Store(hass, 1, f"{DOMAIN}.migration.{entry_id}", private=True, atomic_writes=True)


def issue_id(entry_id: str) -> str:
    return f"migrate_copies_{entry_id}"


def _media(hass: HomeAssistant) -> Path:
    root = Path(hass.config.media_dirs.get("local", "/media"))
    folder = root / DOMAIN
    if not root.is_dir() or folder.is_symlink():
        raise UnsafeCopy("path_not_allowed")
    target = private_directory(hass, folder)
    target.mkdir(mode=0o700, exist_ok=True)
    if not os.access(target, os.W_OK | os.X_OK):
        raise UnsafeCopy("path_not_allowed")
    return target


def _public(hass: HomeAssistant, source: Path) -> Path:
    resolved = source.resolve()
    if not resolved.is_relative_to(Path(hass.config.path("www")).resolve()):
        raise UnsafeCopy("source_changed")
    return resolved


async def configure_copies(hass: HomeAssistant, entry: ConfigEntry) -> Path | None:
    """Run before installing the options listener. Never redirect unrelated invalid paths."""
    raw = entry.options.get(CONF_COPY_DIR, entry.data.get(CONF_COPY_DIR))
    store = pending(hass, entry.entry_id)
    try:
        sources = await store.async_load() or []
    except (HomeAssistantError, OSError):
        _LOGGER.warning("Cannot read the migration record. Retry after checking storage")
        sources = None
    folder = None
    if raw:
        try:
            await hass.async_add_executor_job(private_directory, hass, raw)
            folder = Path(raw)
        except UnsafeCopy as exc:
            if str(exc) == "public_copy_dir" and sources is not None:
                try:
                    source = await hass.async_add_executor_job(_public, hass, Path(raw))
                    if str(source) not in sources:
                        updated = [*sources, str(source)]
                        await store.async_save(updated)
                        sources = updated
                    target = await hass.async_add_executor_job(_media, hass)
                except (UnsafeCopy, OSError, RuntimeError, HomeAssistantError):
                    pass  # Keep the original setting and retry on the next setup.
                else:
                    hass.config_entries.async_update_entry(
                        entry, options={**entry.options, CONF_COPY_DIR: str(target)}
                    )
                    folder = target
    if raw and folder is None:
        _LOGGER.warning("Scan copies disabled. Choose a private folder in allowlist_external_dirs")
    update_copy_issue(hass, entry.entry_id, bool(raw) and folder is None)
    if sources:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id(entry.entry_id),
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="migrate_copies",
            translation_placeholders={"scanner": entry.title},
            data={"entry_id": entry.entry_id},
        )
    return folder


async def remove_migration(hass: HomeAssistant, entry_id: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id))
    await pending(hass, entry_id).async_remove()


@dataclass(frozen=True)
class Candidate:
    path: Path
    device: int
    inode: int
    size: int
    modified: int


def _candidate(path: Path) -> Candidate | str | None:
    """A scan to move, why a regular file stays in place, or None for anything else."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        return None
    if info.st_nlink != 1:
        return "has other hard links"
    with path.open("rb") as stream:
        if stream.read(5) != b"%PDF-":
            return "not a PDF"
    return Candidate(path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def preview(
    hass: HomeAssistant, sources: list[str]
) -> tuple[Path, list[Candidate], list[tuple[Path, str]]]:
    """Inspect only the configured public directories, never their subdirectories.

    Matching names that cannot be moved safely are returned with the reason,
    because they stay public and the user must review them.
    """
    target = _media(hass)
    files = []
    skipped = []
    for raw in sources:
        source = Path(raw)
        if _public(hass, source) != source:
            raise UnsafeCopy("source_changed")
        try:
            children = sorted(source.iterdir())
        except FileNotFoundError:
            continue
        for child in children:
            if _NAME.fullmatch(child.name) and (item := _candidate(child)):
                if isinstance(item, Candidate):
                    files.append(item)
                else:
                    skipped.append((child, item))
    return target, files, skipped


def _digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _move(hass: HomeAssistant, item: Candidate, target: Path) -> None:
    source = item.path
    if _public(hass, source) != source or _candidate(source) != item or _media(hass) != target:
        raise UnsafeCopy("changed")
    dest = target / source.name
    tmp = target / f".{uuid.uuid4().hex}.tmp"
    out = os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
    try:
        with out, source.open("rb") as stream:
            shutil.copyfileobj(stream, out)
            out.flush()
            os.fsync(out.fileno())
        digest = _digest(source)
        if _digest(tmp) != digest:
            raise UnsafeCopy("verification_failed")
        try:
            os.link(tmp, dest)  # Atomic publication without overwriting an existing file.
            exists = False
        except FileExistsError:
            exists = True
        except OSError:
            # No hard links here (CIFS, exFAT). A rename is still atomic, so a
            # crash cannot leave a partial file under the final name. Nothing
            # else writes this scan's name, so check-then-rename is sufficient.
            exists = os.path.lexists(dest)
            if not exists:
                os.rename(tmp, dest)
        if exists and (dest.is_symlink() or not dest.is_file() or source.samefile(dest)):
            raise UnsafeCopy("collision")
        # Make the new directory entry durable before removing the only public copy.
        directory_fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        if _digest(dest) != digest or _candidate(source) != item or _media(hass) != target:
            raise UnsafeCopy("verification_failed")
        if _public(hass, source) != source or dest.is_symlink():
            raise UnsafeCopy("changed")
        source.unlink()
    finally:
        tmp.unlink(missing_ok=True)


def migrate(hass: HomeAssistant, target: Path, files: list[Candidate]) -> int:
    """Each document succeeds independently. Never remove a failed source."""
    try:
        remove_stale_temporary(target)
    except OSError:
        pass
    moved = 0
    for item in files:
        try:
            _move(hass, item, target)
        except (OSError, RuntimeError, UnsafeCopy):
            continue
        moved += 1
    return moved
