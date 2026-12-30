# Next up

## Queue

- Feeder speed, 2026-12-29. Timing logs released as 0.13.3; feeder scans request
  JPEG pages from 0.13.4. Measured on the M283fdw: 172 s as PDF, 84 s as JPEG
  for six pages run directly, and 30.5 s for the same six pages through Home
  Assistant on 0.13.4 (2026-12-30). 0.13.5 polls for the next page every 0.5 s
  for the first 10 s of waiting instead of doubling the wait at once. Still
  open: time 0.13.5 on the real scanner, measure whether the 1.5 s JobInfo poll
  slows the scanner, and compare against NAPS2. OCR is
  not built; the user asked for a size estimate only.
  [Decision](decisions/2026-12-29-feeder-jpeg-first.md).

- Security review of 0.13.0 on 2026-12-23: findings 1 to 5 fixed and released as
  0.13.1 the same day.
  [Decision](decisions/2026-12-23-permissions-and-private-storage.md).
  Findings 6 to 15 are queued as tasks H6 to H15 with fixes, tests and release
  grouping in the [hardening plan](security-hardening-2026-12-23.md). H6 to H9
  are built as 0.13.2: migration without hard links, a final step for skipped
  files, a way out of an uncheckable repair, and stale temporary copy cleanup.
  Next: H14 (workflows, no release), then H10 to H12 as 0.14.0.

- HP job URL fix released as 0.12.8 on 2026-11-14. HP returns job addresses
  with its own IP and port 80, so discovered entries on port 8080 could not
  scan. The client now keeps only the job path and sends every request to the
  configured origin. [Decision](decisions/2026-11-14-job-url-resolution.md).

- Zeroconf port handling released as 0.12.7 on 2026-11-14. Merged contributor
  PR #17: rediscovery keeps the port of manually created entries, which fixes
  the HP M277dw advertising 8080 while returning job URLs on port 80. Follow-up
  fix: only an options port that differs from the stored port counts as a user
  override, so saving settings no longer freezes a discovered port.
  Live-tested on the M283fdw the same day: port 80 is kept across a restart and
  two 3-page feeder scans pass. The test also confirmed that discovery-created
  entries on port 8080 still cannot scan; fix not designed yet.
  [Live test](v0127-live-test-2026-11-14.md).

- Paired documentation overhauled on 2026-10-10: 70-line quick starts plus
  focused installation, dashboard, usage, automation, troubleshooting,
  compatibility and API guides. Corrected stale behavior/examples; runtime and
  production configuration unchanged. All 730 tests, documentation checks and
  both hosted workflows pass; published pages and navigation verified. [Scope and validation](documentation-overhaul-2026-10-10.md).

- Minimum HA backend compatibility released as Scan 0.12.4 / Print 0.11.5.
  Reproduced and fixed Scan's discovery import and Print's targeted-service
  helper call on HA 2024.12.0. Both complete Python suites pass on the exact
  minimum and newer environments; all card tests pass. Added isolated CI jobs
  with no new settings/runtime dependencies. All seven hosted checks per repo
  and both release workflows pass. Follow-up on 2026-10-10: installed both
  latest releases through HACS, restored HACS update tracking, and verified
  loaded versions, retained activity and main dashboard cards after restart.
  [Paired evidence](minimum-ha-compatibility-2026-10-09.md).

- Scanner storage safeguards released and installed as 0.12.3; all 373 tests,
  hosted/release checks and installed verification pass. Fixed 1 GiB
  batch/generated-PDF bounds and 256 MiB
  free-space headroom, including manual passes and image conversion. Preserve
  prior results and release streams/scratch files on failure. Cards, fresh
  capabilities and unchanged activity verified after restart. No physical jobs,
  new settings or dependencies. [Scope and evidence](compatibility-follow-up-2026-10-09.md#scanner-storage-safeguards--2026-10-09).

- Scanner response-size hardening released and installed as 0.12.2. Reproduced four
  unbounded control-body paths; all now share the existing 1 MiB limit.
  Chunked/gzip boundaries, cancellation, connection release and separate
  document streaming covered. No new settings/dependencies or retry policy.
  All 346 tests, hosted/release checks and live read-only HP checks pass.
  Cards, fresh capabilities, unchanged retained activity and the available scan
  PDF verified after refresh/restart. Print stays 0.11.3; no physical jobs sent.
  [Validation](compatibility-follow-up-2026-10-09.md#scanner-control-response-hardening--2026-10-09).

- Print settings recovery released/installed as 0.11.3; Scan stays 0.12.1.
  A new explicit submission can make one early transient-failure settings lookup
  after 30 seconds. Failed early checks return to full backoff; no automatic
  print resends or new settings/dependencies. All 335 Print tests and a controlled
  failure → real read-only HP JPEG recovery check pass. Hosted/release checks
  pass; live diagnostics, cards and unchanged retained activity verified after
  HA restart. No physical job was sent.
  [Validation](https://github.com/wleonhardt/ha-ipp-print/blob/main/plans/2026-10-09-jpeg-diagnostics.md#bounded-settings-recovery-follow-up--2026-10-09).

- Epson issue #5 reviewed on 2026-10-09: the WF-4830 reporter already confirmed
  the fix works. ET-4950 release acceptance, orientation and large-batch evidence
  remain unconfirmed. Current code addresses all three reported faults; no new
  runtime workaround, setting or dependency is justified. Added report-derived
  region/job regressions and separate-page rotation coverage; all 327 tests,
  Ruff and compilation pass. See the
  [review record](compatibility-follow-up-2026-10-09.md#epson-report-review--2026-10-09).

- JPEG diagnostic task approved, released and installed as Print 0.11.2; Scan
  stays 0.12.1. All 316 Print tests and hosted/release checks pass. The real HP
  JPEG query and normal diagnostics download pass without a print job. Failure
  evidence survives a successful retry in isolated tests; the historical cause
  remains unknown. [Print validation](https://github.com/wleonhardt/ha-ipp-print/blob/main/plans/2026-10-09-jpeg-diagnostics.md).
  Recommended next: turn actual device reports/captures into regressions before
  adding workarounds, using the existing report forms. Multiple-scanner support
  remains deferred. See the
  [scope decision](decisions/2026-10-08-compatibility-follow-ons.md).

- Native cards promoted to the main Printer dashboard at the user's request;
  connection tiles, page chip and navigation preserved. Original rollout complete.
  Compatibility follow-up released/installed as Scan 0.12.1 / Print 0.11.1:
  discovery validates connections, secure discovery offers explicit legacy
  ciphers, and Options works with card-mod. All 617 tests, four live HP discovery
  flow checks and hosted/release checks pass. Main layout, Back, activity and PDF
  verified after restart. Device report forms are ready; additional vendors,
  bridges and automatic-duplex hardware remain external gates.
  [Follow-up plan](compatibility-follow-up-2026-10-09.md).

- Paired activity expansion fixed in both live dashboards using one built-in
  Vertical stack per card. Tile, Mushroom and standalone layouts pass independent
  expansion checks at 320/390/768 px; all 610 tests pass. Examples updated;
  scan 0.12.0 / print 0.11.0 runtime stays unchanged. The user confirmed the
  layout looks good and expansion is smooth on the phone; acceptance is complete.
  [Layout validation](card-independent-expansion-2026-10-09.md).
- Paired alignment/device identity polish installed as scan 0.11.2 / print
  0.10.3; 579 tests, hosted checks and narrow real-host layout checks pass.
  The native preview now has a device heading. Friendly headings and explicit
  per-printer card names are documented; the user confirmed phone spacing and Back work.
  [Validation and naming decision](card-alignment-and-device-names-2026-10-09.md).
- Phase 5 native Tile/Mushroom features accepted: the user confirmed cards and
  navigation work on the phone after scan 0.11.1 / print 0.10.1 fixed the startup
  registry race. Standalone cards stay supported; existing dashboards stay unchanged.
  [Phase 5 validation](shared-card-phase-5-validation.md).
- Print 0.10.2 is released/installed: unsupported PNG gets format guidance
  instead of a connection error. 579 paired tests and hosted checks pass; live
  rejection and JPEG Validate-Job checks pass without printing. The user confirmed
  their file was JPEG and a retry went through; the first failure remains
  undiagnosed. The PNG fix is independently verified.
  [Print validation](https://github.com/wleonhardt/ha-ipp-print/blob/main/plans/2026-10-09-format-rejection.md).
- Phase 6 released/installed: scan 0.12.0 / print 0.11.0. Durable Latest scan,
  ten-job/seven-day print activity, shared core v4 and automatic standalone
  Sections height. 610 tests and hosted/release checks pass. HA restart and
  fresh live cards verified. HP print 373 / scan 8812dcdc7880 survive refresh
  and restart with unchanged metadata, expiry and PDF hash. The user confirmed
  both records and the download on the phone; Phase 6 acceptance is complete. [Validation](shared-card-phase-6-validation.md).

- External coverage remains separate: automatic duplex scanning, additional
  vendor/bridge hardware and assistive-technology device acceptance.
  Minimum-HA native feature hosting passed in Phase 5.
  [Compatibility validation](compatibility-validation-2026-10-08.md).
- HACS store icon: shows once hacs/frontend#937 (brands-proxy support) ships;
  nothing to do on our side.
- HP discovery confirmation/duplicate checks pass in an isolated HA fixture
  against all four live advertisements. Full integration setup was stubbed in
  that fixture; production entries stayed configured and loaded after restart.

- Awaiting ET-4950 acceptance on released fixes for #5; WF-4830 confirmation
  received 2026-10-08. Exact firmware/version and mode-specific evidence remain
  limited; do not treat the general confirmation as a complete device matrix.

## Backlog / nice-to-have
- Multiple scanner entries: explicitly deferred by the user on 2026-10-09.
  Revisit with a concrete second-scanner use case and tester; first design
  entry-scoped routing, sensors, jobs and file retention. See the
  [device identity follow-up](card-alignment-and-device-names-2026-10-09.md).
- Reconfigure flow for host/creds (options flow currently edits them).
- Per-scan override for rotate_duplex_backs (service field / card toggle).
- Add reviewed card languages using the English catalog and documented workflow.
- Community forum thread + device compatibility reports.

## Done
- 2026-10-09 — HP Phase 4 physical acceptance passed: print job 371, manual
  duplex scan `a49d87b88844`, reload and real browser reconnect during the back
  pause, four-page PDF order/orientation/hash checks, and real HP shutdown plus
  automatic recovery. Warnings clear, polling returns to 60 seconds and both jobs
  remain idle without replay. Print 0.9.1 fixes provisional progress totals found
  in the real job; final pair is scan 0.10.0 / print 0.9.1, with 560 tests passing.
  [Live-test record](phase-4-hp-live-tests-2026-10-09.md).
- 2026-10-09 — Phase 4 released and installed as scan 0.10.0 / print 0.9.0.
  Pushed job recovery, scoped delayed replies, honest counters/outcomes, native
  protocol connection sensors and vendored presentation core v2. Dashboard uses
  the new native connection tiles. 559 tests, all hosted checks and both release
  workflows pass. Read-only HP status plus isolated 320/390px two-tab recovery
  checks pass; no physical job submitted. [Validation](shared-card-phase-4-validation.md).
- 2026-10-08 — Phase 3 completed, released and installed as scan 0.9.0 /
  print 0.8.0: shared English localization, readable editors, correct defaults,
  cleared optional overrides and keyboard/accessibility polish. 527 tests pass;
  native editors and narrow/long-label dialogs verified in HA 2026.9.4.
  Both release workflows and all six hosted checks passed.
  [Validation](shared-card-phase-3-validation.md).
- 2026-10-08 — Remaining HP print acceptance passed on print 0.7.2 / scan 0.8.2.
  User confirmed two copies and short-edge duplex orientation from job 370;
  the printer reported 4/4 impressions and the filename cleared. Physical
  release gates for the available HP are closed. Final Phase 3 editor/string
  audit and release tags remain; external scanner/bridge checks stay separate.
- 2026-10-08 — Paired mobile Back fix installed as scan 0.8.2 / print 0.7.2.
  Options now participates in HA dialog navigation; cached cards cannot reopen
  settings inline after leaving the view. 512 paired tests pass. Live browser
  Back/Forward/Done verified; user confirmed the Back fix on the physical phone.
  [Validation](compatibility-validation-2026-10-08.md).
- 2026-10-08 — Card feedback fixes installed as scan v0.7.1 / print v0.6.1.
  Fresh capability labels, retained Download PDF primary action and finished
  print filename cleanup. All 433 tests pass; live HP capability wording,
  isolated browser download and narrow paired layouts verified. User confirmed
  Download PDF works on the phone and the action returns to Scan. Earlier
  physical print matrix confirmation remains pending.
  [Details](shared-card-phase-2-validation.md).
- 2026-10-08 — First paired UI release: scan v0.6.0 / print v0.5.0. Compact
  Two-sided switch, explicit staged printing, common theme styling and Sections
  sizing. Live reload found and fixed recovery leaving HA's owned element as an
  error card, which could reappear beside the working card. Both cards now use
  the wrapper's load path. Live desktop and physical phone load correctly.
  Scan 166 Python / 36 card tests; print 135 Python / 29 card tests; hosted
  validation and release workflows pass. [Details](shared-card-phase-1-validation.md).
- 2026-10-08 — v0.5.2: restore dashboard resource registration alongside extra
  module loading after a phone continued to show Configuration error despite
  clearing cache. A fresh desktop/mobile-width browser loads correctly;
  physical phone confirmation was pending until v0.6.0. The print card had a dashboard
  resource while the scan card did not. Sync loads storage first, updates one
  resource in place, removes stale duplicates, serializes reloads, and selects
  the latest loaded entry after waiting. YAML/error paths keep extra modules.
  Validation: 166 Python tests, 30 card tests, and ruff pass; real HA resource
  collection preserves its ID and updates its URL on integration reload.
- 2026-10-08 — v0.5.1 card polish: larger Scan Duplex control (48px minimum
  height) and actionable conflict guidance for running scans, waiting backs,
  finishing scans, empty/busy feeders, and missing/older 409 response bodies.
  No scan lifecycle changes; existing busy guards remain enforced. Validation:
  161 Python tests, 30 card tests, and ruff pass.
- 2026-10-08 — Automatic duplex detection plus a manual two-pass fallback
  implemented for v0.5.0. Card controls, resume API/service, private front-side
  storage, matched-count interleaving, cancellation/shutdown, and reload
  timeout covered by 158 Python tests and 24 card tests. Three double-sided
  test sheets printed (six labeled sides). Live HP manual scan verified
  1F,1B,2F,2B,3F,3B, all upright, using Last sheet first for a flipped stack.
  Progress 1→2→3→reload pause→4→5→6; storage/copy/download hashes match and
  isolated six-page preview opens. Added wait-before-flipping guidance and
  fixed stale card module registration on integration reload. Local and
  hosted checks green; automatic duplex hardware testing needs another scanner.
  See `decisions/2026-10-08-manual-duplex.md`.
- 2026-10-08 — Full code review: lifecycle/cancellation, PDF integrity,
  retention races, URL/auth bounds, diagnostics, and card fixes released as
  v0.4.6. Live HP test caught explicit-default-port origin equality; fixed and
  released v0.4.7. HA 2026.9.4 dashboard retry: 3-page color ADF at 300 dpi,
  progress 1→2→3, busy guard 409, folder copy/download hashes match, PDF preview
  opens with isolated opener. Local and hosted checks green. See
  `code-review-2026-10-08.md` for results and remaining physical/UX limits.
- 2026-10-08 — #5: v0.4.4 duplex region from AdfDuplexInputCaps; v0.4.5 rotate-back-sides
  option + 900 s download stall/retry budget (fixed, not configurable).
- 2026-09-12 — ADF live test on v0.4.3: progress 1→2→3 with `JobScanning`,
  completed 3 pages = PDF pages, copy-to-folder OK. Live progress on HP confirmed.
- 2026-09-07 — ADF live test: 3 sheets → one bundle PDF, 3 pages, copied. Found:
  HP 404s GET ScanJobs/{uuid}; JobInfo only in ScannerStatus/Jobs (no progress
  before v0.4.3). Fixed + page double-count fixed. Card verified by William in
  the dashboard. Released v0.4.3.
- 2026-09-07 — live test on HA 2026.9.1 + HP Color LaserJet MFP M283fdw
  (10.11.30.190, http/80): capabilities (serial VNBKN7J35T, platen 2550x3508,
  ADF 2550x4200 simplex, DPI 75–1200), DPI snap 275→300 / 250→200, service
  start/cancel, button, busy guard (clean over WS; HA REST maps
  ServiceValidationError to 500 — core behaviour), copy-to-folder to
  /media/escl_scan, file view 404/200. Found + fixed: post-cancel "scanner
  busy" (wait-for-idle), HP lowercase `uuid` TXT key. Released v0.4.2.
- 2026-09-06 — v0.4.1: min HA 2024.12 (plain `OptionsFlow.config_entry` only
  exists from 2024.12; 2024.8–2024.11 crashed the options flow),
  `hide_default_branch`, SECLEVEL=1, card `node --check` in CI. Cross-checked
  against the ha-ipp-print review; card already diffs pushed `hass` (no
  admin-only `subscribe_trigger`), README/brand/changelog/release flow done.
- 2026-09-06 — v0.4.0 work: capabilities (bed size, duplex, DPI snap, device
  info, serial unique_id), zeroconf, services + button, copy-to-folder,
  diagnostics, card editor, purge scoping, NextDocument retry, view tests.
  See `plans/decisions/2026-09-06-capabilities-and-brands.md`.
- 2026-09-06 — v0.3.0 finally pushed + released (was 7 commits unpushed);
  CHANGELOG, release workflow, issue templates, dependabot.
- 2026-07-20 — stability review + phased fixes (P1–P4) landed, v0.2.0. See `stability-review-2026-07-20.md`.
- 2026-07-20 — test suite (37 tests) + ruff wired into CI.
