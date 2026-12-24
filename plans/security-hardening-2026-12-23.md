# Security hardening after the 0.13.0 review

Status: H6 to H9 done in 0.13.2 (2026-12-23); H10 to H15 queued. Source: the security and privacy review of 0.13.0 on
2026-12-23. Findings 1 to 5 shipped in 0.13.1
([decision](decisions/2026-12-23-permissions-and-private-storage.md)). This
plan turns findings 6 to 15 into tasks. Task IDs keep the review's numbering.

Every task follows the project rule: write the failing test first, then the
fix, then run `pytest -q`, `ruff check custom_components tests` and
`npm run test:card`. Line numbers are as of 0.13.1.

## Order and releases

| Release | Tasks | Why together |
|---|---|---|
| 0.13.2 | H6, H7, H8, H9 | All complete the 0.13.0 migration. Public files stay exposed until these land. |
| 0.14.0 | H10, H11, H12 | Scanner input limits. H10 changes a dependency floor, so it is a minor release. |
| No release | H14 | Repository and workflow settings only. Can be done first, it blocks nothing. |
| 0.14.0 or later | H13, H15 | Low impact. H13 changes entity attributes, so it needs a changelog note. |

H6 and H9 touch the same function. Do H6 first, then H9. H7 and H8 both change
the repair flow and its strings. Do them in one change.

## H6: Finish the migration without hard links

- Priority: P2. Size: small.
- Problem: `_move` publishes the verified copy with `os.link`
  (`custom_components/escl_scan/migration.py:166`). Filesystems without hard
  links (CIFS, exFAT, some NFS exports) raise `OSError`. `migrate` skips the
  file, so the repair reports "remaining" forever and the public original stays.
- Fix as built: when `os.link` raises `OSError` other than `FileExistsError`,
  rename the verified temporary file to the destination if that name is free.
  The planned exclusive-create copy was dropped: a crash during it would leave a
  partial file under the final name, and every retry would then fail the digest
  check. A rename is atomic. The check-then-rename race is acceptable because
  nothing else writes a finished scan's name. Every later check is unchanged.
- Tests (`tests/test_migration.py`):
  - `os.link` patched to raise `PermissionError`: the file moves, the content
    matches, the source is gone, no `.tmp` remains.
  - Fallback copy patched to fail midway: the source stays, no partial
    destination remains.
  - An existing different destination is still left untouched in fallback mode.
- Done when: the three tests pass and step 4 of the repair text in
  `docs/scanning.md` no longer requires hard links.
- Compatibility: none. Filesystems with hard links keep the current path.

## H7: Do not close the repair while skipped files stay public

- Priority: P2. Size: medium.
- Problem: `_candidate` (`migration.py:117`) silently drops files that match the
  scan name pattern but have more than one hard link or no `%PDF-` header. When
  no candidate remains, the flow deletes its record and closes
  (`repairs.py:49`). Those files are still served from `/local/`.
- Fix as built: `preview` also returns the matching names it skipped, with a
  reason. They are shown only in the final step, not in the confirm step, to
  keep the confirm text unchanged. When candidates are empty but skipped files exist, show a final
  step that lists them and requires an explicit acknowledgement before the
  record is removed. Symlinks keep being ignored: they are not regular files and
  the target may be outside the folder.
- Tests:
  - A hard-linked scan PDF and a matching non-PDF file appear in the skipped
    list, and the flow does not finish on the first confirm.
  - Acknowledging the final step removes the record and the issue, and leaves
    both files in place.
  - With no skipped files the flow finishes exactly as today.
- Done when: the tests pass, `strings.json` and `translations/en.json` carry the
  new step, and `docs/scanning.md` step 5 matches.
- Compatibility: a repair flow already open during the upgrade restarts from the
  first step. That is acceptable.

## H8: Give the repair a way out

- Priority: P2. Size: small. Do together with H7.
- Problem: the flow aborts with `unavailable` when the saved source folder was
  renamed, replaced by a link, or when local media is unavailable
  (`repairs.py:28`, `:32`, `:48`). The issue is fixable-only, so it can never be
  resolved except by removing the integration.
- Fix: replace the abort with a menu step offering "Check again" and "Stop
  tracking this folder". Stopping removes the saved sources and the issue, and
  creates a notification naming the folders that were not checked. Do not
  delete or move anything in that branch.
- Tests:
  - Source folder renamed: the menu appears, "Stop tracking" removes the record
    and the issue, and no file changes.
  - Local media missing: the menu appears, "Check again" returns to the confirm
    step once media is back.
- Done when: the tests pass and the abort reason `unavailable` is only used
  when the config entry or the saved folder list no longer exists.
- Note: a folder that was only renamed looks empty, not unavailable, so the
  repair closes normally. The menu appears when the path is replaced by a link
  or local media is missing.
- Compatibility: none.

## H9: Remove stale temporary copies

- Priority: P2. Size: small. After H6.
- Problem: both `_copy_into` (`coordinator.py:246`) and `_move`
  (`migration.py:155`) write `.<32 hex>.tmp` first. A crash or power loss
  between the write and the cleanup leaves a full copy of the document in the
  destination. Nothing removes it. Destinations are permanent, so it stays.
- Fix: one helper that deletes regular files matching `^\.[0-9a-f]{32}\.tmp$`
  older than one hour in a given folder. Call it at the start of `_copy_into`
  and at the start of `migrate`. The age limit keeps it from racing a copy that
  is running now. Never recurse and never follow symlinks.
- Tests:
  - An old matching file is removed by the next copy and by the next migration.
  - A fresh matching file, a non-matching hidden file and a symlink with a
    matching name are all kept.
- Done when: the tests pass.
- Compatibility: a user file named exactly like that pattern would be deleted.
  The pattern is 32 random hex characters, so this is not a realistic conflict.
  State it in the changelog anyway.

## H10: Raise the pypdf floor

- Priority: P2. Size: small, plus a compatibility check.
- Problem: `manifest.json:23` requires `pypdf>=4.0`. Releases before 6.7.2 have
  published advisories for infinite loops and memory exhaustion while reading a
  file, which is the code path used here (page tree and cross-reference
  parsing). The scanner supplies the PDF, so the input is untrusted.
  `requirements-test-minimum.txt:11` pins 4.0.0 on purpose.
- Before changing anything: read the advisory pages on
  `github.com/py-pdf/pypdf/security/advisories` and write the chosen floor and
  the advisory IDs into this file. The review found conflicting fixed versions
  between trackers. Then check which pypdf version Home Assistant 2024.12.0
  constrains in `homeassistant/package_constraints.txt`. If that constraint is
  below the chosen floor, either raise `hacs.json` to the first Home Assistant
  version that allows it or keep the floor and record why.
- Fix: update `manifest.json` and `requirements-test-minimum.txt` to the chosen
  floor.
- Tests: the existing merge, rotate and page-count tests must pass on the
  minimum job with the new pin.
- Done when: the "Minimum HA compatibility" job passes with the new floor and
  the decision is recorded in `plans/decisions/`.
- Compatibility: another custom integration that pins an older pypdf would
  conflict. Mention it in the changelog.

## H11: Cap the number of documents in one job

- Priority: P2. Size: small.
- Problem: `_stream_documents` loops until the scanner stops returning documents
  (`coordinator.py:957`). Validation happens after the loop. A faulty or hostile
  scanner can return one-byte documents until the 1 GiB byte budget is used,
  which creates up to a billion scratch files and list entries.
- Fix: add `MAX_SCAN_DOCUMENTS = 1000` next to the other limits and raise
  `_StorageError` with a clear message when `doc_index` reaches it. The existing
  `except BaseException` branch already removes the scratch files.
- Tests (`tests/test_coordinator.py`):
  - With the limit patched to 3, a fake client that returns 4 documents fails
    the scan, leaves no scratch files and does not replace the latest result.
  - Exactly 3 documents still complete.
- Done when: the tests pass and `docs/scanning.md` lists the limit with the
  other limits.
- Compatibility: batches above 1000 sheets in one job fail. No feeder supported
  today holds that many.

## H12: Reject document type declarations in scanner XML

- Priority: P3. Size: small.
- Problem: the three parsers call `ET.fromstring` on scanner responses
  (`scanner.py:266`, `:306`, `:386`). Entity expansion attacks need a
  `<!DOCTYPE` declaration. The 1 MiB response cap and current Expat limits
  already bound the damage, but Python's documentation advises against the
  standard parser for untrusted data, and eSCL never uses a DOCTYPE.
- Fix: one helper used by all three parsers that raises `ValueError` when the
  bytes contain `<!DOCTYPE` or `<!ENTITY`, then calls `ET.fromstring`. No new
  dependency.
- Tests (`tests/test_parsers.py`): each parser rejects a response with a
  DOCTYPE and an internal entity, and still accepts the existing fixtures.
- Done when: the tests pass.
- Compatibility: a device that sends a DOCTYPE would stop working. None of the
  recorded fixtures does. Check `tests/` fixtures and the live test notes before
  release.

## H13: Keep paths and scanner error text out of history

- Priority: P3. Size: small.
- Problem: the sensor records `file_path`, `copied_to` and `error`
  (`coordinator.py:414-418`, `sensor.py:46` excludes only two attributes), and
  both events carry them. Scanner response text reaches the HTTP 502 body
  (`__init__.py:436`). None of it is document content, but it stores local paths
  and device text in the database.
- Fix: add `file_path`, `copied_to` and `error` to `_unrecorded_attributes`.
  Return a fixed message in the 502 body, as the back-side view already does
  (`__init__.py:529`), and keep the detail in the log.
- Tests:
  - The three attributes are in the sensor's unrecorded set.
  - A failing start returns 502 without the exception text.
- Done when: the tests pass and `docs/api.md` matches.
- Compatibility: automations that read these attributes live keep working.
  History and long-term queries lose them. The 502 message text changes; the
  card shows it, so check the card test for the old text.

## H14: Harden workflows and the release path

- Priority: P3. Size: small. No release needed.
- Problem: actions are referenced by movable names
  (`.github/workflows/validate.yml:17` `@master`, `:24` `@main`,
  `release.yml:32` `softprops/action-gh-release@v3` with `contents: write`).
  `validate.yml` declares no `permissions`. The release job does not depend on
  the checks. There is no `SECURITY.md`.
- Fix, in this order:
  1. Add `permissions: contents: read` at the top of `validate.yml`.
  2. Pin every action to a full commit SHA with the version in a comment.
     Dependabot already updates GitHub Actions monthly and keeps SHA pins
     current.
  3. Make the release job run the test jobs first, or call `validate.yml` as a
     reusable workflow and add `needs:`.
  4. Add `SECURITY.md` pointing to GitHub private vulnerability reporting, and
     enable that feature in the repository settings.
  5. In the repository settings, confirm that the default workflow token is
     read-only and add a tag protection rule for `v*`.
- Checks: `validate` passes on a pull request; a tag pushed on a commit with a
  failing test publishes nothing (try it on a fork or with a pre-release tag).
- Done when: no workflow line references a branch or a major-version tag, and
  steps 4 and 5 are confirmed in the settings.
- Not verified in the review: the current repository settings. Items 4 and 5
  need the owner's account.

## H15: Small exposure reductions

- Priority: P3. Size: small.
- Problem A: the options form sends the saved scanner password back to the
  browser as the field default (`config_flow.py:325`). Only administrators can
  open it.
- Fix A: show the field empty. An empty submission keeps the saved password. Add
  a "Remove saved password" checkbox, because empty can no longer mean "clear".
- Problem B: the download is served `inline` from Home Assistant's own origin
  (`__init__.py:574`). The card already downloads it as a file.
- Fix B: send `Content-Disposition: attachment` and
  `Content-Security-Policy: sandbox`.
- Tests:
  - The options form schema has no default for the password, an empty
    submission keeps it, and the checkbox clears it.
  - The download response carries both headers.
- Done when: the tests pass and `docs/api.md` and `docs/installation.md` match.
- Compatibility: A changes how a password is cleared. B stops direct links from
  opening the PDF in a browser tab; they download instead. Both need a
  changelog note.

## Not planned here

- Certificate pinning on first use. It is an open question in
  `open-questions.md` and needs its own decision.
- Replacing local media as the migration target. Documented in 0.13.1 instead.
