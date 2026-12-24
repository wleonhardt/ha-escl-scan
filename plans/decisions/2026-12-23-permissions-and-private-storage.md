# Per-user permissions, owner-only storage and guarded rediscovery

Status: accepted and implemented in 0.13.1 (2026-12-23). Source: the security
and privacy review of 0.13.0 done the same day, findings 1 to 5.

## Permissions

Every view and action previously required only a signed-in user. They now check
the calling user against the scanner's `Current scan` sensor
(`check_permission` in `custom_components/escl_scan/__init__.py`):

- Read permission: file download and capabilities.
- Control permission: start, cancel and back-side scan, over HTTP and as actions.
- No registered sensor: administrators only.
- Action calls without a user (automations, scripts) are trusted, as in Home
  Assistant's own entity actions. The button entity already goes through Home
  Assistant's entity permission check.

Entity permissions were chosen over an administrator-only rule because ordinary
users keep full access by default, so existing dashboards keep working. Only
read-only users lose the ability to start or cancel scans. A denied HTTP request
returns 401, which is how Home Assistant maps `Unauthorized`.

## Storage

The scan folder under `.storage` is created and re-tightened to `0700`, and every
scratch and final PDF is created `0600`, matching Home Assistant's private
Stores. Removing the config entry deletes `scan-*.pdf*` in that folder because
no purge runs afterwards. The integration allows a single entry, so every such
file belongs to it.

Folder copies keep their previous permissions on purpose. The destination is
chosen by the user for other tools such as Paperless-ngx, which often run as a
different system user and would lose access to `0600` files.

## Rediscovery

Zeroconf is unauthenticated, and the scanner UUID it matches on is broadcast on
the network. When a password is saved and the certificate is not verified, a
rediscovered address is no longer adopted, because the next request would send
the password there. The change is logged instead. Scanners without a password,
and scanners with certificate verification, still follow address changes.

## Not done

- Certificate pinning on first use. It would also protect scans from scanners
  without a password, but it is a new setting and needs its own design. See
  `open-questions.md`.
- Local media stays the migration target. It is documented as visible to all
  signed-in users rather than replaced.
