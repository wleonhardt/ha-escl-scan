"""Review and secure existing public scan copies."""

from pathlib import Path

from homeassistant.components import persistent_notification
from homeassistant.components.repairs import RepairsFlow
import voluptuous as vol

from .migration import Candidate, UnsafeCopy, issue_id, migrate, pending, preview

Snapshot = tuple[Path, list[Candidate], list[tuple[Path, str]]]


class ScanMigrationFlow(RepairsFlow):
    """Only migrate the snapshot shown to the user."""

    def __init__(self, entry_id: str) -> None:
        super().__init__()
        self.entry_id = entry_id
        self.snapshot: Snapshot | None = None
        self.moved = 0

    async def _sources(self) -> list[str] | None:
        sources = await pending(self.hass, self.entry_id).async_load()
        if not sources or not self.hass.config_entries.async_get_entry(self.entry_id):
            return None
        return sources

    async def _preview(self, sources: list[str]) -> Snapshot | None:
        try:
            return await self.hass.async_add_executor_job(preview, self.hass, sources)
        except (OSError, RuntimeError, UnsafeCopy):
            return None

    async def async_step_unavailable(self, user_input=None):
        """Offer a way out: a folder that cannot be verified would block the repair forever."""
        return self.async_show_menu(step_id="unavailable", menu_options=["confirm", "stop"])

    async def _finish(self):
        await pending(self.hass, self.entry_id).async_remove()
        return self.async_create_entry(data={})

    async def async_step_init(self, user_input=None):
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input=None):
        if not (sources := await self._sources()):
            return self.async_abort(reason="unavailable")
        if (current := await self._preview(sources)) is None:
            return await self.async_step_unavailable()
        errors = {}
        if user_input is not None and self.snapshot == current:
            moved = await self.hass.async_add_executor_job(migrate, self.hass, *current[:2])
            self.moved += moved
            persistent_notification.async_create(
                self.hass,
                f"Secured {self.moved} scan copies in this repair. "
                f"{len(current[1]) - moved} failed on the last attempt. "
                "Review any other files in the old public folder manually.",
                title="eSCL Scan migration",
                notification_id=issue_id(self.entry_id),
            )
            if (current := await self._preview(sources)) is None:
                return await self.async_step_unavailable()
            if not current[1] and await self._sources() == sources:
                if current[2]:
                    return await self.async_step_skipped()
                return await self._finish()
            errors["base"] = "remaining"
        elif user_input is not None:
            errors["base"] = "changed"
        self.snapshot = current
        target, files, _ = current
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={
                "target": str(target),
                "count": str(len(files)),
                "files": "\n".join(f"- `{item.path}`" for item in files),
            },
        )

    async def async_step_skipped(self, user_input=None):
        """Matching files that stay public need an explicit acknowledgement."""
        if not (sources := await self._sources()):
            return self.async_abort(reason="unavailable")
        if (current := await self._preview(sources)) is None:
            return await self.async_step_unavailable()
        if current[1]:
            return await self.async_step_confirm()
        if user_input is not None or not current[2]:
            return await self._finish()
        return self.async_show_form(
            step_id="skipped",
            data_schema=vol.Schema({}),
            description_placeholders={
                "files": "\n".join(f"- `{path}` ({reason})" for path, reason in current[2]),
            },
        )

    async def async_step_stop(self, user_input=None):
        """Forget the folders without moving or deleting anything."""
        sources = await self._sources() or []
        persistent_notification.async_create(
            self.hass,
            "Stopped tracking these public folders without checking them. "
            "Review them for scans manually:\n" + "\n".join(f"- `{path}`" for path in sources),
            title="eSCL Scan migration",
            notification_id=issue_id(self.entry_id),
        )
        return await self._finish()


async def async_create_fix_flow(hass, issue_id, data):
    """Home Assistant Repairs entry point."""
    return ScanMigrationFlow(data["entry_id"])
