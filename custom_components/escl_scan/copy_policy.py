"""Private destinations for optional scan copies."""

import os
from pathlib import Path
import re
import stat
import time

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN


class UnsafeCopy(ValueError):
    """The configured destination cannot safely receive a scan."""


def private_directory(hass: HomeAssistant, raw: str | Path) -> Path:
    """Resolve in an executor. Reject public paths and aliases in either direction."""
    try:
        path = Path(raw)
        web = Path(hass.config.path("www"))
        resolved = path.resolve()
        if Path(os.path.abspath(path)).is_relative_to(web) or resolved.is_relative_to(
            web.resolve()
        ):
            raise UnsafeCopy("public_copy_dir")
        if path.is_absolute() and hass.config.is_allowed_path(str(resolved)):
            return resolved
    except (OSError, RuntimeError) as exc:
        raise UnsafeCopy("path_not_allowed") from exc
    raise UnsafeCopy("path_not_allowed")


_TEMPORARY = re.compile(r"\.[0-9a-f]{32}\.tmp")


def remove_stale_temporary(directory: Path) -> None:
    """Blocking: delete copies a crash left behind. They hold whole documents.

    Only this integration's own temporary names, only regular files, and only
    after an hour, so a copy that is being written now is never touched.
    """
    cutoff = time.time() - 3600
    for path in directory.iterdir():
        if not _TEMPORARY.fullmatch(path.name):
            continue
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass


@callback
def update_copy_issue(hass: HomeAssistant, entry_id: str, blocked: bool) -> None:
    """Keep a separate repair for each scanner."""
    key = f"unsafe_copy_{entry_id}"
    if blocked:
        entry = hass.config_entries.async_get_entry(entry_id)
        ir.async_create_issue(
            hass,
            DOMAIN,
            key,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="unsafe_copy",
            translation_placeholders={"scanner": entry.title if entry else DOMAIN},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, key)
