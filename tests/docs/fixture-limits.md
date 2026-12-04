# Fixture size limit

The Connect IQ simulator enforces a smaller JSON response limit than a physical
watch. This page records the measured boundary, what it means for the app, and
the fixture-authoring rule the harness enforces.

## Measured limit

| Item | Value |
| --- | --- |
| Environment | Connect IQ SDK 9.3.0, Windows `simulator.exe` (simulator UI 5.2.0), `fenix7`, 2026-11-25 |
| Accepted response | **16,384 bytes** |
| Rejected response | **16,385 bytes** |
| Rejection | `Communications.NETWORK_RESPONSE_TOO_LARGE` (-402) |
| App trace | `E2E:ERROR;kind=critical;id=communication.sitemap;code=-402;source=sitemap` and `E2E:ERRORVIEW;id=S:-402;code=-402` |

How it was measured:

1. Built the app for `fenix7` with the `fast-polling` fixture and a compiled
   `url_0` pointing at a local HTTP server plus `sitemap_0` set to a test name.
1. Started the Windows simulator, switched **Settings > Glance Launch Mode >
   Launch in Normal Mode**, and pushed the PRG with `monkeydo`.
1. Served a valid sitemap JSON body of an exact byte length and binary-searched
   the length until the app's trace flipped from a successful sitemap to the
   `S:-402` error view.
1. Confirmed the endpoints explicitly: 16,384 bytes produced
   `E2E:SITEMAP;result=success;code=200`; 16,385 bytes produced the critical
   `-402` error and the full-screen error view.

The existing `extended/oversized-response` and
`extended/localisation-error-memory-class` scenarios use a 2 MiB body, which is
also rejected; they do not tell us where the boundary is.

## Simulator versus hardware

The 16,384-byte boundary is the **simulator's** limit. Real Garmin watches are
reported to accept larger sitemap responses; the app's -402 handling is the same
on both, but no hardware measurement is recorded here.

Because the pinned E2E guest runs the simulator, 16 KiB is the binding limit for
every BLE scenario and every fixture in this repository. It is **not** the
binding limit once the app is in Wi-Fi mode: that channel is smaller still, and
only on the simulator - see the next section. Do not infer a hardware limit from
these numbers.

The app has a second, separate limit: `SitemapStore.STORAGE_JSON_MAX_SIZE` is
81,920 bytes of **estimated** JSON size for the offline cache. It is looser than
the network limit for these fixtures, not tighter: the 11,113-byte
`garmin_e2e` payload estimated 24,944 bytes and the 15,712-byte near-limit
payload estimated 30,872 bytes, both cacheable. The network limit is what binds
first.

## The Wi-Fi sync channel is smaller than 16 KiB (simulator only)

A sitemap fetched inside Garmin's Wi-Fi **sync** mode (`Communications.startSync`
/ `startSync2`) does not go through the same channel as a normal BLE request, and
the simulator's limit for it is lower. This is a **simulator limitation, not app
behaviour**: it reproduces on the Windows simulator and on the Linux simulator,
and it does not reproduce on a physical device. A `-402` over Wi-Fi therefore
**says nothing about the app** and is not an app finding. The simulator's lower
JSON limit is tracked in
[#298](https://github.com/openhab/openhab-garmin/issues/298); this page and
[#450](https://github.com/openhab/openhab-garmin/issues/450) record the Wi-Fi
measurement and the fixture rule that follows from it.

Measured at #446 by running `extended/wifi-mode` with two sitemaps on the pinned
SDK (Connect IQ 9.3.0), everything else identical:

| Sitemap | REST body | BLE | Wi-Fi sync |
| --- | ---: | --- | --- |
| `garmin_localisation` | 11,224 B | `200` | `E2E:SITEMAP;result=success;code=200` |
| `garmin_e2e` | 12,430 B | `200` | `E2E:SITEMAP;result=error;code=-402` (`bytes=-`) |

Only these two points were measured, so the exact Wi-Fi boundary is somewhere
between 11,224 and 12,430 bytes. It is lower than both the 16,384-byte BLE limit
and the 12,288-byte authoring budget, so the budget alone is **not** enough for a
scenario that touches Wi-Fi. Treat ~11 KiB as the practical ceiling and stay
comfortably below it. (The stable-profile size table further down was measured in
a separate run and lists different byte counts for the same sitemaps; the sizes
above are the ones the Wi-Fi boundary was measured at, so use those when sizing a
Wi-Fi scenario.)

What follows from the measurement:

- Any scenario that reaches Wi-Fi — starting in `mode: wifi`, a BLE -> Wi-Fi
  transition, a Wi-Fi sync test, or **a command sent over Wi-Fi** — must use a
  Wi-Fi-safe fixture below ~11 KiB, not merely one that fits the 12,288-byte BLE
  budget. `garmin_localisation` (11,224 B) is the measured safe fixture;
  `garmin_e2e` (12,430 B) is **not** safe over Wi-Fi even though it is fine over
  BLE.
- `extended/wifi-mode` therefore uses `garmin_localisation`, and the
  -402-over-Wi-Fi path stays unexercised. That is a simulator limitation recorded
  above, not an untested app path (see `tests/docs/coverage.md`).
- A transition that reaches Wi-Fi without fetching a sitemap does not hit this
  limit, because the app does not poll in Wi-Fi mode. `extended/connection-ble-wifi`
  keeps `garmin_e2e` on that basis; if it ever adds a Wi-Fi fetch or a command
  over Wi-Fi, it must move to a Wi-Fi-safe fixture first.

The same runs showed a second, separate limitation: after a successful Wi-Fi sync
the app never leaves the platform's `SystemSyncView` on the simulator - no
`VIEW;category=sitemap` and no sitemap poll for at least 60 s, because
`SitemapRequest.beginSync()` suspends the poll loop and only `endSync()` resumes
it. Whether that is the simulator never ending the sync or the app not finishing
it is not determined here. It is why the documented "renders from the cached
sitemap and does not poll" behaviour cannot be machine-asserted on this harness.

## Fixture rule

- A normal fixture's `GET /rest/sitemaps/<name>` body must be **at most
  12,288 bytes** (75% of the measured limit). This leaves room for item states,
  labels and a future openHAB serialization change without silently turning a
  working scenario into a -402 case.
- That budget is a **BLE** budget. A scenario that uses Wi-Fi at any point must
  use a Wi-Fi-safe fixture below the ~11 KiB practical ceiling above:
  `garmin_localisation` (11,224 B) is the measured safe one, as are the smaller
  `garmin_commands` (8,369 B), `garmin_dynamic` (7,704 B),
  `garmin_localisation_long` (1,014 B), `garmin_unsupported` (1,250 B) and the
  dev-only `garmin_confirm` (1,037 B). `garmin_e2e` (12,430 B in the Wi-Fi runs),
  `garmin_limit_near` and `garmin_limit_over` are **not** Wi-Fi-safe. See #450.
- Split a sitemap by scenario boundary instead of growing it. The current split
  is element/rendering (`garmin_e2e`), commands (`garmin_commands`), dynamic
  visibility/colors (`garmin_dynamic`), localisation (`garmin_localisation`,
  `garmin_localisation_long`), unsupported widgets (`garmin_unsupported`) and
  the dev-only confirmation page (`garmin_confirm`).
- The two generated limit fixtures are exempt from the 12,288-byte authoring
  budget because they deliberately straddle the hard boundary:
  `garmin_limit_near` must be at most 16,384 bytes and `garmin_limit_over` must
  be above it. The fixture guard checks both sides, so a generator change cannot
  silently turn the near scenario into a -402 case or the over scenario into a
  passing one.
- `tests/fixtures/openhab/expected.yaml` holds the budget and the boundary
  wiring; `tests/fixtures/openhab/generate_size_fixtures.py` regenerates the two
  limit sitemaps.

Current measured REST body sizes (stable profile; dev adds `garmin_confirm`):

| Sitemap | Bytes | Notes |
| --- | ---: | --- |
| `garmin_e2e` | 11,113 | elements, nesting, ranges, icons, empty page |
| `garmin_commands` | 8,369 | toggle, generic switch, rollershutter, player, gates |
| `garmin_dynamic` | 7,704 | group control, colors, visibility |
| `garmin_localisation` | 3,822 | localisation menu |
| `garmin_localisation_long` | 1,014 | long dynamic error value |
| `garmin_unsupported` | 1,250 | unsupported widget path |
| `garmin_confirm` | 1,037 | dev overlay only |
| `garmin_limit_near` | 15,712 | 672 bytes below the measured limit |
| `garmin_limit_over` | 21,947 | above the measured limit |

The single pre-split `garmin_e2e` sitemap was **26,609 bytes**, so even after the
DSL fixes it could never reach the app on the pinned simulator: the response was
rejected with -402 before parsing. That is the real-world finding behind this
split, not just a fixture housekeeping change.

## Scenarios

- `extended/limits-near-limit` starts with `garmin_limit_near` and asserts that
  the sitemap is served, the `HomepageMenu` renders and no error view appears.
- `extended/limits-over-limit` starts with `garmin_limit_over` and asserts the
  critical `S:-402` error and the full-screen error view.

With the same SDK 9.3.0 simulator, the near payload produced
`E2E:SITEMAP;result=success;code=200` followed by
`E2E:VIEW;category=sitemap;view=HomepageMenu`; the over payload produced
`E2E:ERROR;kind=critical;id=communication.sitemap;code=-402;source=sitemap` and
`E2E:ERRORVIEW;id=S:-402;code=-402`. Those are exactly the events the two
scenarios assert.

## Measuring and enforcing

The CI `fixtures` job runs:

```bash
python -m e2e verify-fixtures --profile stable --log openhab.log \
  --strict --sizes --dump-dir ../compose/sitemaps
```

`--sizes` fetches every expected sitemap, prints the REST body sizes, enforces
`max_sitemap_bytes` and the near/over boundary, and writes the payloads to the
artifact directory. `e2e setup` runs the same size check. `e2e run` checks the
item and sitemap sets before every scenario but skips the per-sitemap size
fetches; CI is the size guard.
