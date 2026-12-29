# Request JPEG pages for feeder scans

Status: accepted by the user and implemented in 0.13.4 (2026-12-29). This
replaces "select a native PDF profile first" from the
[compatibility foundation](2026-10-08-compatibility-foundation.md) for feeder
scans only. Flatbed scans still prefer native PDF.

## Problem

Feeder scans through the integration were far slower than the same stack
scanned with NAPS2. The timing logs added in 0.13.3 showed where the time goes.
Measured on the HP M283fdw (10.11.30.190) on 2026-12-29 with the same six
pages, feeder, 300 dpi, color, region 2550x4200:

| Request | Total | Notes |
|---|---|---|
| `application/pdf` through Home Assistant 0.13.3 | 172.2 s | One PDF of 4,257,829 bytes. 10.3 s to headers, 160.6 s of body. No retries, 0.09 s to assemble. |
| `image/jpeg` sent directly from a Mac | 83.7 s | Six documents, 3,059,015 bytes. Three dense pages took 16 to 20 s each. |

The integration added under 2 s. The scanner itself produces a multi-page PDF
about half as fast as separate JPEG pages.

Not separated: the PDF run had the 1.5 s JobInfo poll running and the JPEG run
did not. The NAPS2 time for the same stack was not recorded.

## Decision

- Feeder scans prefer `image/jpeg`, then `application/pdf`, then `image/png`
  (`FEEDER_FORMATS`). Flatbed scans keep `OUTPUT_FORMATS`.
- If a feeder page would exceed the 40 megapixel image limit, the scan falls
  back to the native PDF order instead of failing. Example: legal length at
  600 dpi.
- A JPEG page is wrapped in a one-page PDF without re-encoding
  (`_write_jpeg_pdf`). Pillow's PDF writer decodes and re-compresses at quality
  75, which loses quality and costs time on small hosts. Pillow still opens and
  fully decodes each JPEG, so a truncated page fails the scan. PNG pages and
  JPEGs that are not grayscale or RGB still go through Pillow.
- The PDF is written by hand, not with pypdf, because the pypdf calls needed to
  add an image stream are private and Home Assistant may ship any pypdf from
  4.0 up.

## Consequences

- Scanners that advertise JPEG for the feeder now send one document per page,
  and the integration merges them with pypdf as it already does for per-page
  scanners.
- Scanners with unknown format metadata still get the historical PDF request.
