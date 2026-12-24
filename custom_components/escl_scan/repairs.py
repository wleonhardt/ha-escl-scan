"""Review and secure existing public scan copies."""

from pathlib import Path

from homeassistant.components import persistent_notification
from homeassistant.components.repairs import RepairsFlow
import voluptuous as vol

from .migration import Candidate, UnsafeCopy, issue_id, migrate, pending, preview


class ScanMigrationFlow(RepairsFlow):
    """Only migrate the snapshot shown to the user."""

    def __init__(self, entry_id: str) -> None:
        super().__init__()
        self.entry_id = entry_id
        self.snapshot: tuple[Path, list[Candidate]] | None = None
        self.moved = 0

    async def async_step_init(self, user_input=None):
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input=None):
        store = pending(self.hass, self.entry_id)
        sources = await store.async_load()
        if not sources or not self.hass.config_entries.async_get_entry(self.entry_id):
            return self.async_abort(reason="unavailable")
        try:
            current = await self.hass.async_add_executor_job(preview, self.hass, sources)
        except (OSError, RuntimeError, UnsafeCopy):
            return self.async_abort(reason="unavailable")
        errors = {}
        if user_input is not None and self.snapshot == current:
            moved = await self.hass.async_add_executor_job(migrate, self.hass, *current)
            self.moved += moved
            persistent_notification.async_create(
                self.hass,
                f"Secured {self.moved} scan copies in this repair. "
                f"{len(current[1]) - moved} failed on the last attempt. "
                "Review any other files in the old public folder manually.",
                title="eSCL Scan migration",
                notification_id=issue_id(self.entry_id),
            )
            try:
                current = await self.hass.async_add_executor_job(preview, self.hass, sources)
            except (OSError, RuntimeError, UnsafeCopy):
                return self.async_abort(reason="unavailable")
            if not current[1] and await store.async_load() == sources:
                await store.async_remove()
                return self.async_create_entry(data={})
            errors["base"] = "remaining"
        elif user_input is not None:
            errors["base"] = "changed"
        self.snapshot = current
        target, files = current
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


async def async_create_fix_flow(hass, issue_id, data):
    """Home Assistant Repairs entry point."""
    return ScanMigrationFlow(data["entry_id"])
