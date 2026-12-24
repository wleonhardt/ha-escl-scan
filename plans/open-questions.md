# Open questions

## Open
- Pin the scanner certificate on first use? Rediscovery can still repoint a
  scanner without a password to another address, and certificate verification
  is off by default ([decision](decisions/2026-12-23-permissions-and-private-storage.md)).
- Is the real printer bundle- or per-page-mode for ADF? (Logs "merged N documents"
  on per-page devices.) Determines which merge path gets exercised live.

## Resolved
- HP job URLs on port 8080 → use only the path on the configured origin
  ([decision](decisions/2026-11-14-job-url-resolution.md), 0.12.8, 2026-11-14).
- Multi-scanner support → `single_config_entry: true` (2026-07-20).
- Card load mechanism → `add_extra_js_url` only; resource sync reaped (2026-07-20).
- pypdf dependency → accepted, pure Python (2026-07-20, v0.3.0).
- Brands submission → not needed; inline `brand/` folder since HA 2026.3 (2026-09-06).
- HACS default listing → already listed in `hacs/default` `integration` (verified 2026-09-06).
- Storage location (`.storage` vs elsewhere) → stays; backups include either (2026-09-06).
