# Simulator driver

## Contract

`e2e.sim.base.SimulatorDriver` is the interface every driver implements:

| Method | Meaning |
| --- | --- |
| `prepare(prg)` | make the compiled PRG available to the simulator |
| `start(device, settings, mode, language)` | start the simulator into `mode` (`ble`/`wifi`/`offline`) and system `language` (`eng`/`deu`/...), then launch the app |
| `wait_ready(timeout_s)` | block until the app rendered its first view |
| `press(button, count)` | press a semantic device button |
| `tap(x, y, count)` | tap a device screen coordinate |
| `screenshot(path)` | capture the simulator window as PNG |
| `stop()` | terminate and release the device filesystem |
| `events()` | app console lines, oldest first |

`WineSimulatorDriver` additionally exposes `timed_events()`, which returns
`(monotonic_timestamp, line)` pairs for the same buffer, and `launch()`, the
measured way out of the glance page: page down ×2, then select (see "Opening the
app: DOWN, then SELECT"). `wait_ready` calls it.

Class attributes state what a driver can actually do: `supports_events` and
`supports_screenshots`, plus `supports_restart_in_mode`, `supports_menu_probe` and
`supports_connection_switch` (the last is native-only; see "Runtime mode and
night mode"). A driver that cannot provide them must not pretend: the engine
reports event and golden assertions as **skipped**, never passed, and a
connection step on a driver without the capability skips the scenario with the
reason instead of claiming a transition.

### Running the contract test

`python -m e2e contract-test --driver <name>` exercises every method and reports
`pass` / `fail` / `not-implemented` per case.

- `--driver null` proves the harness itself works; it runs anywhere.
- `--driver wine --prg <built.prg>` exercises the real simulator on the guest.
  A driven simulator can only prove anything with a real application: without
  `--prg`, the cases that need a launch (`start`, `wait_ready`, input,
  `screenshot`, `events`) are reported `not-implemented` with that reason, and
  the command exits `2`. The placeholder PRG the contract writes is not a
  runnable app.
- `--driver native --prg <built.prg>` is the same contract on
  `linux/bin/simulator`. It is the gate before native becomes the default; see
  "The native driver and the connection transition" for what it must prove, and
  the `ldd` check that names libraries a custom base is missing.
- The device comes from the PRG's name (`openhab-garmin-<device>.prg`, the
  build's pattern). A `--device` that names another device is **refused**, and
  an unrecognised PRG name needs an explicit `--device`: launching one device's
  build as another produced a `Symbol Not Found` and a pointless `tap` failure
  on the guest, which is a false result rather than a test.
- `app-entry` requires the app to have left the glance: `wait_ready` runs it, and
  a still-glance app fails with the glance/transition pointers instead of a
  generic timeout.
- Every `press[...]` case is **measured**: it reports `mechanism=…`, `effect=…`
  and, with `--shim-url`, `requests +N`. A press with no effect is reported
  `skipped` with that evidence, not failed, because one press legitimately does
  nothing (navigation at the top of a list). `--key BUTTON=KEYSYM` (repeatable)
  tries a different keysym.
- `press-sequence` is the input verdict **while the app is still on the glance**:
  `DOWN`, `DOWN`, `UP` must produce at least one measurable effect, and all three
  silent fails with every mechanism in the message. Once the app is open those
  keys are ordinary navigation — a one-page menu legitimately does not move — so a
  silent sequence there is reported `skipped` with the measurements, and
  `press-effect` judges input on the open app. A touch-only device (e.g. `venu2`)
  has no physical buttons, so its press cases are skipped and `tap` covers its
  input.
- `app-data-reset` relaunches the app with its cached sitemap removed and requires
  a `SITEMAP` result that is not `unchanged` **and** a non-error view, so a reset
  that breaks the app cannot pass (see "Scenario isolation: the app caches the
  sitemap"). `isolation-check` runs the same proof twice back to back.
- `press-effect` presses ENTER, MENU and DOWN (and taps on touch devices) and
  requires a different view or a screen change in the screen rectangle; a repeat
  of the same view never counts.
- `input-delivery` presses the declared select once and reports whether the app
  changed a view or its screen area. It does not assume a simulator menu, and it
  verifies the pointer is over the simulator before clicking.
- The contract starts with `language=deu` so the numeric index path is proven;
  `--language` changes it. It starts in `mode=ble`; a plain-HTTP stack needs
  `--mode wifi`, because over BLE the platform requires HTTPS and the sitemap
  request is refused with `-1001` (see "`-1001` on a healthy 200").

## The default driver is `native`

Recorded in #428: the migration is decided and the code follows it, but the input
reliability below is still open (#446).

### Measured input reliability

The native driver is the CLI default and its input path is now deterministic.
Issue #446 measured three defects, all below the harness:

1. **The first key after a focus change is dropped.** A simulator window that has
   just gained focus ignores the **first** key event it receives, whatever the
   mechanism. In a 16-run lab (two repeats of eight forms) `activate; Down;
   Return` left the app on the glance while `activate; F13; Down; Return` opened
   it; the drop survives a 3 s wait and a second activation does not re-arm it.
   The driver consumes it with a primer tap before the first key after a focus
   change (`_prime_key_delivery`). The primer is now **`Shift_L`**: it consumes
   the same drop with no keymap change, while `F13` (the #446 lab key) is sent by
   `xdotool` through a temporary keycode remap that makes Xvfb recompile its XKB
   keymap on every primer - 117 compiles in one measured session.

   The primer runs before **every** key, not once per press. A focus change
   between two keys of the same press re-arms the drop: in the 2026-12-20
   baseline, `extended/localisation-settings-menu-spa` pressed `DOWN x4`, the app
   moved its focus three times, and `ENTER` opened the wrong frame;
   `extended/localisation-sitemap-pol` lost the `ENTER` after the Audio focus
   change for the same reason. Both pass on the per-key primer. The key is still
   sent once; the primer is not a retry and `expect: input` is unchanged.

1. **The launch sequence was one page-down too long.** Measured from the glance,
   the sequence is `Down` then `Return`; `Down, Down, Return` lands on a
   different carousel item and stays. The old count of two only worked because
   defect 1 silently removed the first key. With the primer the count is the
   measured one (`launch_downs = 1` for native; Wine keeps two, because it does
   not prime). The launch opened on retry 1 in every run after this change; it
   previously failed retry 1 every time and needed the tap retry.

1. **The simulator sometimes never paints the app after the glance-to-app
   transition.** In roughly one run in four the app reports `E2E:CONNECTION` and
   a sitemap view, polls the sitemap, and emits `E2E:FOCUS`, but the display
   stays on the glance: the post-launch screen matches the pre-launch glance at
   749 px, against 4244-5890 px when the app paints. In that state no key reaches
   the app and the simulator's own `alt+s` menu does not open. The driver
   measured, at failure: X focus and `_NET_ACTIVE_WINDOW` are the simulator, no
   key is down (`XQueryKeymap`), no keyboard grab is held (`XGrabKeyboard`
   succeeds), the server keymap is unchanged, and a forced focus transition, a
   window resize, a window move, a re-map and a window-manager restart all leave
   the screen unchanged. Only a new simulator process paints.

   **The 4244-5890 px figures are not a reliable separation** (2026-12-20): the
   launch's own `Down` scrolls the glance carousel, so an unpainted launch can
   differ by 3,946-5,025 px, and a painted fenix7 sitemap by 5,036-5,890 px. The
   golden guard, not the pixel gate, is what rejected such a capture on
   `smoke/launch-and-poll`; the limitation is recorded under "The glance-to-app
   transition sometimes never paints" and stays with #446/#451.

   So `wait_ready` runs a **paint gate**: it compares the post-launch screen with
   the pre-launch glance and restarts the simulator and the app when the app was
   not painted (`NATIVE_PAINT_GATE_ATTEMPTS = 6`). Only that state is retried: a
   readiness error is surfaced immediately, because it is a result, not a stall.
   `E2E_NATIVE_PAINT_GATE=0` disables the gate for measurement.

   A scenario can deliberately compile an empty server URL
   (`localisation-error-config-url*`). The app's documented state is then
   `E2E:ERRORVIEW;id=UI:CONFIG` followed by the error view, with **no**
   `CONNECTION` and **no** `SITEMAP`; readiness accepts that state and the
   scenario asserts it. That startup state is only reachable with the widget
   manifest, so those scenarios select `build_profile: without-glance`. The gate
   does not restart an app whose newest error view is the configuration error
   (`ERRORVIEW;id=UI:CONFIG`): that view is shown directly, not through the
   glance-to-app transition, and on edge540 it differs from the glance by only
   ~1132 px.

   Every other error view is gated. `regression/unsupported-widget` produces
   `S:JSON` while the sitemap is applied, after the `LoadingView`; its painted
   error view is 8,609 px from the glance, and a stalled launch matches the
   glance at the usual 749 px. `extended/connection-offline-ble` starts on
   `S:OFFLINE`, and that painted screen is far from the glance too. The gate
   therefore restarts those stalls instead of accepting a capture the app never
   painted (#462).

   Counts in a clean container (no concurrent runs): 8/8 runs of
   `smoke/input-delivery-first-press` passed, every launch opened on retry 1 and
   every first press on attempt 1, and the gate recovered 5 first-attempt stalls
   (one run needed two restarts). The attempt budget covers a per-process stall,
   not a machine that is stalled for every process at once; when that happens the
   run fails with the message above and the `paint-gate-*.png` captures. Two
   scenarios with a one-shot shim rule (`times: N`) failed until the engine
   re-applied their rules after a restart; each then passed 2/2. The
   `localisation-error-config-url*` rounds failed readiness before this change
   and take about a minute each afterwards, with no restarts.

| | `native` | `wine` |
| --- | --- | --- |
| status | **CLI default; the three #446 defects are measured and handled as above** | second driver: Wine 9.0, an independent simulator build |
| runner base | Ubuntu **24.04** (SDK 9.3.1 needs `webkit2gtk-4.1` and `libsoup-3.0`) | Ubuntu **24.04** (Wine 9.0) |
| connection mode while the app runs | the simulator's own menu | not possible: the popups are drawn inside the window |
| on this image | works | runs; only the per-driver golden stops a scenario (measured: 4 of 5 `smoke`) |

Both drivers share one image again. SDK 9.3.1's native binary links `webkit2gtk-4.1`
and `libsoup-3.0`, which 24.04 ships, and 24.04 also ships Wine 9.0, so a native
failure can be cross-checked on the Windows simulator build instead of inferred. A
custom `RUNNER_BASE_IMAGE` that brings Wine 6.0.x back is refused by `--driver wine`
with the measured message quoted under "Driver status: Wine 9.0 and the measured
22.04 limit".

### Consequences that must be stated, not assumed

- **Goldens are per driver.** The three committed images were captured under Wine and are
  `409x600`; the native window is `446x607`. They are being re-captured on native and must
  not be trusted until they are replaced. A golden is a whole-window capture, so a driver
  change invalidates all of them even when the app renders identically.
- **Results recorded before the migration were produced by Wine.** The coverage table
  summarises scenarios across both drivers without distinguishing them per scenario, so
  "covered" is backed by a run on whichever driver was in use at that head. Every claim in
  the table that matters for a transition names its evidence in `config/scope.yaml`.
- **The menu accelerator is flaky per run**, not per attempt: it opens on attempt 1 or
  never opens in that run, with identical `getactivewindow`, `getwindowfocus` and
  `_NET_ACTIVE_WINDOW` signals (1 failing run in 4). The run instructions carry the policy
  - re-run once, and report the second failure with both driver logs - so a 25% failure
  rate is not read as a broken test.

## How the Wine driver works

The simulator is a wxWidgets Windows application with no automation API (the
investigation is recorded in [#140](https://github.com/openhab/openhab-garmin/issues/140)).
The driver runs it under Wine on the X display the runner starts and drives it
from the outside:

1. **prepare** — check that Wine, `monkeydo`, `xdotool`, `xdpyinfo` and
   ImageMagick's `import` exist, then copy the PRG to
   `<artifacts>/launch/app.prg`.
1. **start** — verify the display answers; sweep a stray simulator; rewrite
   `simulator.ini` for the device, communication state and language; start
   `wine simulator.exe` and wait for its window and transport; launch
   `monkeydo <prg> <device>` and capture its stdout. The app's property defaults
   are already in the PRG, so nothing is seeded unless the escape hatch is set.
1. **wait_ready** — wait for `E2E:LANGUAGE` plus the first `E2E:VIEW` (or
   `E2E:ERRORVIEW`), compare the reported language with the requested one, and
   record what the window title says about the device.
1. **press / tap** — `xdotool` against the simulator window after focusing it.
1. **screenshot** — ImageMagick `import -window <id>`, never the root window.
1. **stop** — terminate the app and the simulator by PID; the X display and the
   Wine prefix stay alive so the next `start` is quick.

### Start ordering: the generic title is expected

Measured on the guest: the simulator window is titled plain `CIQ Simulator`
until `monkeydo` pushes the app, even with a correct `simulator.ini` and every
device definition present. With the app pushed, the title becomes
`CIQ Simulator - fēnix® 8 47mm / … (6.0.3)`.

So the order is fixed and must not be "improved" back:

```text
display ready -> simulator.ini -> simulator window ("CIQ Simulator")
              -> monkeydo launch -> first E2E: line is the readiness gate
```

Waiting for the device name _before_ launching deadlocks for the full startup
timeout and blames the device definitions, which is a false lead. The driver
therefore:

- treats **any** window named `CIQ Simulator` as "the simulator started";
- gates readiness on the first `E2E:` line, because that proves the app is
  running rather than that a window exists;
- records the device name from the title as **corroboration**: a warning when
  the title never names a device, or names a different one, never a failure.

A launch that produces no `E2E:` line at all is the failure case, and that is
where the `link-devices` hint is accurate: the app really did not reach the
simulator.

### Cold starts and the stray-simulator hazard

Measured on the guest: the simulator window takes **36 s** on a cold Wine
prefix (2-3 s warm), and the first `E2E:` line can take up to ~55 s after
`monkeydo`. The window wait is therefore 120 s and readiness 90 s; do not shrink
either to a "reasonable-looking" few seconds.

The simulator is single-instance. A second `simulator.exe` started while one is
alive exits **silently**, and `monkeydo` then waits forever with empty output —
which looks exactly like a launch failure and burns the whole readiness budget.
`prepare()` and `start()` therefore sweep first: `wineserver -k` for this prefix
(prefix-scoped and name-based, unlike `pkill -f`) plus a bounded wait for the
old windows to disappear. When a stale simulator was found, the log says so:

```text
a simulator was already running (window(s) 8388611); stopped it with wineserver -k ...
```

Artifacts land under the run's artifacts directory:

| Path | Contents |
| --- | --- |
| `logs/driver.log` | every driver decision, including the PIDs and the ini/properties files it wrote |
| `logs/simulator.log` | Wine's stdout/stderr for the simulator |
| `logs/console.log` | `monkeydo`'s stdout/stderr, i.e. the app console with the `E2E:` lines |
| `logs/CIQ_LOG.YML` | the simulator's own runtime log, copied on `stop()`; the only place a crash or a missing symbol appears |
| `logs/ciq-log-errors.txt` | the classified runtime errors from that log, one per class |

`stop()` never uses `pkill -f <pattern>`: inside `docker exec` such a pattern
matches the exec's own command line and kills the exec. The driver keeps both
PIDs instead.

### Environment overrides

| Variable | Effect |
| --- | --- |
| `E2E_WINE_BINARY` | Wine binary, when it is not on `PATH` |
| `DISPLAY` | X display (default `:99`) |
| `E2E_WINE_STARTUP_TIMEOUT` | seconds to wait for the simulator window (default `120`); the app's first trace line is bounded by the caller (90 s by default) |
| `E2E_WINE_SETTINGS_FILE` | escape hatch: write this application-properties file before launch; the default path writes nothing because properties come from the build |
| `E2E_WINE_SCREEN_RECT` | `x,y,width,height` of the watch screen inside the window; pin it when taps miss |
| `E2E_NATIVE_SCREEN_RECT` | `x,y,width,height` of the native device canvas; the native driver detects it at start and this is the pin when a build cannot be read |
| `E2E_WINE_KEY_<BUTTON>` | X keysym for one button, e.g. `E2E_WINE_KEY_ENTER=Return`; `--key BUTTON=KEYSYM` is the CLI spelling |
| `E2E_WINE_NIGHT_MODE` | `1` starts the simulator in night mode (`nightMode=1`); start-up only, so a change means a restart |
| `E2E_WINE_KEEP_APP_DATA` | `1` keeps the app's cached sitemap and persisted property store across launches, for debugging either; the default deletes them (the store before the simulator starts) |

## Per-method status

The table describes the `wine` driver. `native` implements the same contract on
`linux/bin/simulator` and reuses these X11/monkeydo primitives; it differs in the
process it launches, the paths below `$HOME`, the lock sweep and the menu
capability (see "What the native driver does"). Rows that differ are marked.

| Method | Status | Notes |
| --- | --- | --- |
| `prepare` | implemented | Validates the external tools and copies the PRG. Runs before anything touches Wine. |
| `start` | implemented; on Wine 9.0 the app is pushed | Display check, simulator-window wait, deletion of the persisted property store (**before the simulator starts**), `simulator.ini` and the `monkeydo` launch. The device name is expected to appear only after the launch. A Wine 6.0.x base maps the window but never pushes the app; see "Driver status: Wine 9.0 and the measured 22.04 limit". |
| `wait_ready` | implemented; fails fast on a Wine 6.0.x push failure | First view **and** the reported language, both from the trace stream. When the first view is the glance it runs the measured launch sequence and requires a non-glance view. A dead app fails with an actionable message (`no console output at all` = launch/packaging or the measured Wine 6.0.x failure, `output but no E2E: line` = wrong build). Readiness does not prove the view takes input: a press first waits for that view's `E2E:FOCUS`, because `E2E:VIEW` only says the view was constructed, not painted or interactive; an error view, which has no menu, is exempt. |
| `launch` | implemented, retries until the app responds | Page down, then select, with `windowfocus` before every key, an unmapped primer key after a focus change (native), a 50 s dwell and a stable screen, then a retry loop (`LAUNCH_RESPONSE_WAIT_S` 4 s, every `LAUNCH_RETRY_INTERVAL_S` 10 s, up to `LAUNCH_RETRY_BUDGET_S` 180 s) cycling delivery variants. Wine cycles click, key tap, keydown/keyup and mouse hold; native cycles the two keyboard variants only, because a held MENU from the mouse variant opens a menu over the glance (see "The launch uses the keyboard only"). Native sends **one** page-down (`launch_downs = 1`); Wine sends two because it does not prime and its window drops the first key. Each retry logs its index, elapsed time, variant, the focus before/after every key, the exact argv and the resulting view/connection. |
| `press` | implemented, input delivered | Path per button, recorded: `E2E_WINE_KEY_<BUTTON>`/`--key` first, then a proven keysym, then the declared hit area (mouse, **pointer verified** before the click). The proven set is per driver: Wine has `Up`/`Down`, native adds `Return` and `Escape`, because on this build keys are delivered and synthetic device clicks are not (see "Keys are delivered"). `mechanism` can force `"mouse"` or `"keyboard"` for the launch retries; the window is focused before every key. A failed measured press records the X state for each attempt (`xwininfo -root -tree`, `getwindowfocus`, its geometry, `_NET_ACTIVE_WINDOW`, the pointer, and the driver's content-child/canvas belief) in the failure message and in `logs/press-x-state.txt`, so the window X routed the key to is visible rather than inferred. When the app's newest `E2E:VIEW` is a **system view** (`ActionMenu`, `SystemSyncView`) the failure also says so: those screens report no `E2E:INPUT`, so the press is delivered but cannot produce the event the step wanted, and #458 was misread as a lost key for exactly that reason. A failure with no app event, `screen=0px`, a normal sitemap view and X focus on the simulator also names the degraded long-session condition (#461) and sends the reader to a restart, because that signature is a false failure. `E2E_NATIVE_FOCUS_CLICK=1` adds an opt-in experiment: one button-1 click at the canvas centre before a retry, whose own app events are recorded; `contract-test`'s `canvas-click-focus-only` case is the proof that the click does not select. |
| `tap` | implemented, pointer verified | The window is focused and the pointer is verified to be over the simulator window before the click (see above). The screen rectangle comes from the device definition's `display.location` (`simulator.json`), with `E2E_WINE_SCREEN_RECT` as the override; a centred fit is only the last resort for an SDK without `simulator.json`. |
| `screenshot` | implemented | Captures the simulator window. Fails when the capture is not a usable PNG instead of returning a blank image. |
| `events` | implemented | `monkeydo` stdout/stderr with receipt timestamps; `stdbuf` disables its block buffering when available. |
| `stop` | implemented | Terminates the app and the simulator by PID; leaks nothing into the next scenario. |
| `restart_in_mode` | implemented (wine and native), start-up only | Relaunches the app with another `simulator.ini` (`BleState`/`WifiState`, `nightMode`) and waits until it is ready. Proves start-up mode; never claims a mid-run transition. |
| `clear_app_data` / `relaunch_app` | implemented | Deletes the sitemap cache (`APPS/DATA`, `APPS/TEMP`) before every launch — never `GARMIN/Settings` or `LOGS` — and can relaunch with a cleared cache. The persisted property store is deleted separately by `clear_persisted_store()`, before the simulator process starts and never on a relaunch (see "The store is deleted before the simulator starts"). |
| `probe_menus` | implemented (wine and native), evidence only | Clicks along the menu bar row, reports every candidate point with its screen delta and any new X window, and screenshots each step. Asserts nothing; `simulator-probe` runs it. On native the popups are X windows, so a hit is conclusive rather than an in-window guess. |
| `set_connection_mode` | implemented (native) | Sends the measured menu key plan (mnemonic, arrows, `KP_Enter`) and returns the evidence; the engine requires a new `E2E:CONNECTION;mode=...` after it (or, for the `wifi-unavailable` preparation state, that no new `CONNECTION` line appears), and `wine` raises because it cannot script the in-window menu. The plan ends in `KP_Enter`, not `Return`: at `2ad8b9b` the menu's `Return` also reached the app as a device SELECT and fired the focused control while the menu item was chosen, while `KP_Enter` activates the GTK item and the measured input table records no device action for it. Every action also counts `INPUT`/`SELECT` from its start and **fails** if the app received one ("reached the app as device input"), so a future plan key that the device maps cannot quietly press the watch; a clean action records `no app input during the action`. See "A menu action is only sent into a menu that is open". |
| mode (`ble`/`wifi`/`offline`) | start-up on both; mid-run on native | The startup keys are written and reported, and `restart_in_mode()` relaunches into another mode and says it proves start-up mode. A **mid-run transition** is `set_connection_mode()` on `native` only; under `wine` a scenario that needs one is skipped with that reason. |
| night mode | partial, start-up only | `nightMode` is an ini key: `E2E_WINE_NIGHT_MODE=1` (or a restart with `--night`) starts in night mode. The night theme changing mid-run is a menu action and stays waived. |
| language (`eng`/`deu`/...) | implemented, per code | Every code, **including `eng`**, writes the **numeric** index from `tests/config/simulator-languages.json`; `eng` is not special-cased to "remove the key" because the simulator's own default is not English on every device (edge540 starts in French, measured at #446). The reported `E2E:LANGUAGE` must match or the run fails. A code with no measured index raises in `start()` and is reported blocked; `python -m e2e language-scan --write` measures it. |
| app properties | implemented, verified at build | Compiled into the PRG through a `settings.xml` resource override; `e2e build` asserts the defaults `monkeyc` emitted, and `wait_ready` rejects a `UI:CONFIG` error view. See below. |

## Application properties

An application property is a key and value **built into the app at compile
time** from its resource defaults, and properties follow the rules of resource
overrides. The simulator's settings editor is a convenience for interactive
work; it is not the delivery mechanism, and no settings file is needed.

`e2e build` therefore compiles the requested configuration in:

1. A harness-owned copy of `resources/settings/settings.xml` is written to
   `<artifacts>/build/resource-override-<device>/settings.xml`, with the
   fixture's values as the `<property>` defaults (`${E2E_SHIM_URL}` and the
   other tokens resolve exactly as they do for the fixtures).
1. The generated jungle for the device gets that directory appended to
   `<device>.resourcePath`, immediately after `$(resBase)`, so the override
   wins over `resources/base` and the launcher-icon directories are untouched.
1. After compiling, the harness reads the settings JSON `monkeyc` emits next to
   the PRG and **asserts** that `url_0` and `sitemap_0` equal the requested
   values. A mismatch, or a missing JSON, fails the build. This runs with no
   simulator, so a silent override regression cannot reach the guest.
1. Harness-only debug properties have no `<setting>` entry by design, so
   `monkeyc`'s settings JSON does not mirror them. They are asserted in the
   generated `settings.xml` override instead, which is the file the compiler
   reads.

`--jungle` cannot carry the override (a supplied jungle is used verbatim and
the harness must not edit it), so a run that needs settings uses the generated
jungle. `--prg` remains the escape hatch for a PRG built elsewhere.

The driver's runtime backstop is unchanged: `wait_ready` raises when the app
reports `ERRORVIEW;id=UI:CONFIG` although the fixture configured a URL, so a PRG
built without the override fails the scenario instead of passing vacuously. A
scenario that deliberately empties `url_0` (for example
`extended/localisation-error-config-url`) is unaffected, because the composed
settings carry the empty string and the backstop only fires for a non-empty
requested URL. `scenario_settings` keeps that empty value instead of replacing
it with the shim URL, and the build asserts the compiled default is `""` rather
than absent (#417).

`E2E_WINE_SETTINGS_FILE` is only an escape hatch for a hand-made properties
file; the default path writes nothing.

### What the simulator does with settings (recorded, do not re-investigate)

Measured on the guest with `strace` (the **Windows** simulator under Wine): at app
start `simulator.exe` scans
`C:\users\<user>\Temp\com.garmin.connectiq\GARMIN\APPS\SETTINGS\` and
`...\GARMIN\Settings\`, then rewrites `OPENHAB-GARMIN-<DEVICE>.SET` (254 bytes)
with a property **key table only** — no values. Dropping an
`<app>-settings.json` into that directory is consumed and deleted at launch and
no value reaches the `.SET`. The `.SET` binary format is undocumented, so the
driver neither writes nor parses it.

**The native build kept a value in that store, and that cost a suite run.** At
`70ca006` the second scenario polled the **first** scenario's sitemap:

```text
critical-error-recovery
  compiled properties: sitemap_0='garmin_e2e'
  FAILED step 1 (wait_for_request): expected >=3 GET /rest/sitemaps/garmin_e2e; recorded:
    #6875 GET /rest/sitemaps/garmin_commands -> 200, 8539B     <- the previous scenario's page
```

`post-command-hold`, which legitimately uses `garmin_commands`, passed; every
failing request-wait was a scenario whose sitemap differed from the previous
one's. A persisted value outranks the compiled default, and clearing
`APPS/DATA`/`TEMP` does not touch it.

**The rule now: `APPS/SETTINGS` is deleted before the simulator process
starts.** #417 (PR #443) made a completely absent property store behave like an
unset one, so the directory can simply be deleted; the simulator then recreates
`OPENHAB-GARMIN-<DEVICE>.SET` from the PRG's compiled properties at push, which
is the isolation we want.

**Where the delete happens is load-bearing.** The simulator caches its settings
state when it starts, so a delete under a running process leaves
`Properties.getValue()` with a dangling table. Measured at `75d548d` on the
22.04 native runner: `smoke/launch-and-poll`, which deleted the store between
`_start_simulator()` and `_launch_app()`, died at step 0 with

```text
Error: Unexpected Type Error
Details: Failed invoking <symbol>
  - AppSettings.getString() at AppSettings.mc:159        <- Properties.getValue()
  - AppSettings.initialize() at AppSettings.mc:92
  - needsBasicAuth() / BaseRequest.initialize()
Encountered an app crash.
```

There was no `E2E:CONNECTION` and the app exited 2. The same head, with the store
deleted by hand and **no simulator process running**, starts normally:
`ready: language=eng mode(s)=['BLE']`, steps 0-5 pass, and the simulator
recreates `GARMIN/APPS/SETTINGS/OPENHAB-GARMIN-FENIX7.SET` from the PRG. A launch
with the wipe disabled also passes steps 0-5, so a missing store at push time is
tolerated. `clear_persisted_store()` therefore runs in `start()` before
`_start_simulator()`, and a relaunch does not call it: the simulator process
survives a relaunch.

The menu route is gone. Three designs were measured while the app still crashed
on an absent store, and none is kept: a `<APP>-settings.json` seed (consumed at
app start, no effect on the persisted value), a menu clear (`Simulation ->
Clear Persisted Content` opened on some simulator processes and not others, with
the same head producing 4/8 and then 0/8 on consecutive runs), and
restart-then-clear (it moved the failures instead of removing them). With the
store deletable, none of that is needed; do not reintroduce a menu-driven clear.

### The store is deleted before the simulator starts

`start()` calls `clear_persisted_store()` before `_start_simulator()`, so the
scenario begins from an unset store and the simulator recreates `<APP>.SET` from
this scenario's compiled properties at push. `clear_app_data()` keeps clearing
`GARMIN/APPS/DATA` and `TEMP` before each `monkeydo` launch; `relaunch_app()`
clears the cache but never the store, because the simulator process keeps
running. There is no menu step and no marker file. The menu route and the other
designs were measured and removed; see "What the simulator does with settings".

## Scenario isolation: the app caches the sitemap

The app persists the last sitemap in its **own** storage
(`source/main/data/storage/SitemapStore.mc`):

```monkeyc
private static const STORAGE_JSON  as String = "sitemapJson";
private static const STORAGE_LABEL as String = "sitemapLabel";
```

That storage lives under
`<prefix>/drive_c/users/<user>/Temp/com.garmin.connectiq/GARMIN/APPS/DATA` and
outlives a scenario, because the simulator process is new but the Wine prefix is
not. Without clearing it, the second scenario starts on the **first** scenario's
sitemap and logs `E2E:SITEMAP;result=unchanged;code=200` instead of requesting
its own page — which looks exactly like a navigation bug, a protocol failure or a
missing element:

| Symptom in a run | What it really was |
| --- | --- |
| expected `GET /rest/sitemaps/garmin_unsupported`, polled `garmin_commands` | the previous scenario's cached sitemap |
| expected `garmin_e2e`, polled `garmin_commands` | same |
| expected `E2E:ERROR;kind=temporary`, saw `SITEMAP;result=unchanged;code=200` | the injected fault never reached the app |
| expected `POST /rest/items/E2E_Toggle`, only GETs arrived | the toggle is not on the cached page |

`start()` therefore calls `clear_persisted_store()` **before the simulator
process starts**, and `clear_app_data()` **before** every `monkeydo` launch. The
clear is deliberately narrow:

| Deleted | When | Why |
| --- | --- | --- |
| `GARMIN/APPS/SETTINGS` | before `_start_simulator()`; never on a relaunch | the app's persisted property table (`<APP>.SET`). Its values outrank the compiled defaults, and the simulator caches its settings at start-up, so deleting it under a running process crashes the app |
| `GARMIN/APPS/DATA` | before every app launch | the app's `Storage`, which holds `sitemapJson`/`sitemapLabel` |
| `GARMIN/APPS/TEMP` | before every app launch | transient simulator state, when it exists |

| Kept | Why |
| --- | --- |
| `GARMIN/Settings` | device settings (language, connection state) |
| `GARMIN/APPS/LOGS` | `CIQ_LOG.YML` is the crash evidence |

The persisted property table is the fifth leak of this kind, after the sitemap
cache, the build cache, the simulator's own popups and the PRG's compiled
settings, and each one looked like an app bug at first. The rule is that no
simulator-side state may carry from one scenario to the next, and that anything
the driver cannot clear must be _measured_ per launch, not assumed. This store is
cleared before the simulator starts, which is the only moment it can be.

Deleting the settings directory used to break the app outright:
`AppSettings.getString` did `Properties.getValue( name ) as String` and then
`value.equals( "" )`, so a missing property store yielded `null` and threw
`Unexpected Type Error` at `AppSettings.mc:128`; the launch still "passed"
because an error view counts as a non-glance view - a false green - and the
failure surfaced later as "no requests recorded". #417 fixed the null read, so an
absent store behaves like an unset one. It is still not safe to delete while the
simulator runs: at `75d548d` a delete between `_start_simulator()` and
`_launch_app()` crashed the app in `Properties.getValue` (`Unexpected Type
Error`, `AppSettings.mc:159`). The order is therefore part of the rule, and
`clear_persisted_store()` refuses to run while a simulator process is alive. Two
guards keep a launch that does not really start visible:

- the contract's **`app-data-reset`** case requires a `SITEMAP` result that is
  not `unchanged` **and** that the app reached a non-error view; an `ERRORVIEW`
  fails the case and points at the compiled settings and `UI:CONFIG`;
- `wait_for_request`, `wait_for_view` and `wait_for_event` append the app's own
  state to a timeout — the last view, the event counts, the last `SITEMAP`,
  `COMMAND`, `ERROR`, `INPUT`, `SELECT` and `FOCUS` event, any `ERRORVIEW` id,
  simulator-log error classes and the console tail — instead of only "no
  requests recorded". Without it a wrong view and a crashed app read the same, and
  a classification that escalated instead of toasting stays invisible.

`E2E_WINE_KEEP_APP_DATA=1` skips the clear, for debugging the cache or the store
itself.

The isolation proof is a command, run with a single PRG twice back to back:

```bash
python -m e2e isolation-check --prg <built.prg>
```

It resets the shim before each run, launches the same app twice, prints both
request sequences, and fails when either is empty, when they differ, or when the
second run reports `SITEMAP;result=unchanged` (the cache was served). Run it on
the guest after any change to the reset, because it is the measurement the
contract case can only approximate.

Each scenario starts with no cached sitemap, so `result=unchanged` cannot leak
across runs. The shim's trace **is** reset per scenario (`POST /reset` before the
launch); its request **ids** keep climbing across the whole run, so an id like
`#137` in a failure message is a sequence number, not evidence that an earlier
scenario's request was counted.

## Mode and language

`simulator.ini` is rewritten before the simulator starts, in the simulator's own
format:

- the path is
  `<prefix>/drive_c/users/<user>/AppData/Roaming/Garmin/ConnectIQ/simulator.ini`
  — the `ConnectIQ` root, **not** a `Simulator/` subdirectory;
- the file is flat `key=value` lines with **no section header**;
- every existing key is preserved, because the simulator rewrites this file
  itself (`LastFplVersion=9` must survive) and only the keys below are replaced
  or appended.

| Requested | Keys written |
| --- | --- |
| `ble` | `BleState=2`, `WifiState=1` |
| `wifi` | `BleState=1`, `WifiState=2` |
| `offline` | `BleState=1`, `WifiState=0` |

Night mode is the same kind of start-up key: `nightMode=0` normally, `nightMode=1`
when `E2E_WINE_NIGHT_MODE` is set or a restart asks for it. **All four keys are
read at start**, so they prove "the app starts in X" and never "the app
transitions to X while running"; the distinction matters and is spelled out in
"Runtime mode and night mode".

The states are numbers, not booleans. The operator's Windows simulator writes
`BleState=2` for a connected phone; the other values follow
`System.ConnectionState` (0 = not initialised, 1 = not connected,
2 = connected). `offline` uses `0` for Wi-Fi on purpose: the app's
`hasWifiCapability()` is false then, so it goes straight to `OFFLINE` instead of
waiting for a Wi-Fi check that has nothing to talk to. `nightMode=1` and
`UseHttpsRequirements=0` in that same file confirm the numeric convention; the
driver does not set them.

### Language is a numeric index

The simulator stores the device language as an **index**, not a code: the
maintainer's working installation carries `Language=7`, and launching with it
makes the app report `E2E:LANGUAGE;code=deu`. The mapping lives in one place,
[`tests/config/simulator-languages.json`](../config/simulator-languages.json),
because the simulator's language order is undocumented and the only honest
source is measurement:

```bash
python -m e2e language-scan --prg <built.prg> --write     # on the guest
```

`language-scan` starts the simulator once per index (default `0-24`), reads
`E2E:LANGUAGE;code=...` from the app and merges `code -> index` into that file.
The whole table was measured on the guest (fenix7, SDK 9.3.0):

| Index | Code | Index | Code | Index | Code |
| --- | --- | --- | --- | --- | --- |
| 0 | `eng` | 9 | `hun` | 18 | `spa` |
| 1 | `ces` | 10 | `hrv` | 19 | `swe` |
| 2 | `dan` | 11 | `ita` | 20 | `cht` |
| 3 | `dut` | 12 | `nob` | 21 | `chs` |
| 4 | `eng` again | 13 | `pol` | 22 | `jpn` |
| 5 | `fin` | 14 | `por` | 23 | `tha` |
| 6 | `fre` | 15 | `rus` | 24 | `ind` |
| 7 | `deu` | 16 | `slo` |  |  |
| 8 | `gre` | 17 | `slv` |  |  |

Index 4 reports `eng` as well; the map keeps the first index per code. The
app's six languages are therefore all provisionable: `eng` 0, `fre` 6, `deu` 7,
`ita` 11, `pol` 13, `spa` 18, and the blocked-variant count in
`tests/docs/coverage.md` is **0**. `deu: 7` also matches the maintainer's own
`simulator.ini`, which is an independent cross-check of the table.

`--write` checks writability **before** the scan starts, because a read-only
checkout (the runner mounts `/work` read-only) would otherwise waste the whole
25-index run:

```text
cannot write /work/tests/config/simulator-languages.json: [Errno 30] Read-only file system
Re-run with a writable target and copy it back:
  python -m e2e language-scan --prg <prg> --write --output /tmp/languages.json
  cp /tmp/languages.json /work/tests/config/simulator-languages.json
```

- `eng` is the simulator's default. The driver **removes** the `Language` key for
  it rather than writing an index, so a stale `Language=7` from a previous run
  (or the maintainer's own file) cannot run an English scenario in German. After
  writing the file the driver reads it **back**: an `eng` start must leave no
  `Language` key and a requested index must be present, or `start()` fails
  instead of silently measuring another language. A stale `Language=7` once leaked
  into an `eng` run and the app reported `deu`.
- A code **with** an index is written and then **verified**: `wait_ready` fails
  the run when the app reports a different language, because a run in the wrong
  language asserts the wrong strings. The message names `language-scan`.
- A code **without** an index raises in `start()` and is reported `skipped` by
  the engine (`can_provision_language()` answers per language, not per driver),
  so an unprovisionable language can never masquerade as evidence.
- `tests/docs/coverage.md` counts a variant as blocked only while its code has no
  measured index; the measured table unblocked all 50 localisation runs.

The earlier conclusion that "device language cannot be provisioned" was wrong:
it came from writing `Language=deu`, which the simulator ignores because it wants
an index. `LANG`/`LC_ALL` on the Wine process make no difference either, and that
part still holds.

A mode change at runtime is now a driver capability, not a menu experiment. The
`native` driver scripts the simulator's own menu (see "Runtime mode and night
mode" below and [`sim/menus.py`](../runner/e2e/sim/menus.py)); the `wine` driver
cannot, and a scenario that needs a transition is reported **skipped** under it
with that reason, never passed. The two old claims in this file are retired:

- "the simulator has no menu bar" — wrong. It has a real Win32 menu bar
  (`File`, `Settings`, `Simulation`, `Data Fields`, `adb Connection`, `Help`).
  What the guest did not see was an **X window** for its popups, because Wine
  draws them inside the simulator window.
- "`Alt+F`/`Alt+S` open nothing, so the menus are unreachable" — the
  accelerators doing nothing is a property of Wine's key handling. Clicks work:
  measured on the Windows build, clicking `Settings` opens the menu and hovering
  `Connection Type` opens its submenu.

Night mode, sleep mode and HTTPS requirements are also only available through
those menus and are not scripted.

## Simulator runtime log (`CIQ_LOG.YML`)

The `E2E:` stream only carries what the app prints. A crash, a missing symbol or
a bad font appears only in the simulator's own log,
`Temp/com.garmin.connectiq/GARMIN/APPS/LOGS/CIQ_LOG.YML`. `stop()` copies it to
`<artifacts>/logs/CIQ_LOG.YML`, writes the classified entries to
`logs/ciq-log-errors.txt`, records them in `logs/driver.log`, and exposes them
through `runtime_errors()`; the engine puts them in `report.json`, the JUnit
`system-err` and the markdown notes.

| Class | Marker | What it means |
| --- | --- | --- |
| `symbol-not-found` | `Symbol Not Found` | **Build/device mismatch**: the PRG was compiled for another device, or its annotations do not match this device. Rebuild and launch that device's build; this is not an app defect. |
| `invalid-font` | `Invalid Font Specified` | **Device definition**: this device's definition does not provide the font. Not an app defect until a second device shows it too. |
| `out-of-memory` | `Out Of Memory` | App or size limit: compare the device's memory limit with the sitemap size. |

The log's header (`Language-Code`, `Part-Number`, `Firmware-Version`,
`ConnectIQ-Version`, `Appname`) is recorded too: it corroborates the environment
a run actually had, which a screenshot cannot. Only one error per class is
reported, so a thousand repeats do not drown the report.

Two cases seen on the guest, recorded so neither is filed as an app bug:

- `Symbol Not Found ... Could not find symbol 'createBufferedBitmap'` at
  `BufferedBitmapFactory.mc:35`: that line is inside the `(:exclForCiqPre400)`
  overload, which belongs in a `fenix847mm` build and is excluded for
  `fenix6pro`. It appeared only because a `fenix847mm` PRG was launched as
  `fenix6pro` — the mismatch the contract test now refuses.
- `Invalid Font Specified` at `GlanceSitemapView.mc:99` (`_textArea.draw`). It
  is not a device-definition gap: it reproduces with `TextArea` and with a
  plain `dc.drawText`, with `[FONT_SMALL, FONT_TINY, FONT_GLANCE]`,
  `[FONT_GLANCE]` and `[FONT_SMALL]`, on `fenix6pro` (CIQ 3.4.5), `fenix7`
  (5.2.0) and `fenix847mm` (6.0.x), with both the generated jungle and the full
  `monkey.jungle`. See the next section and
  [#396](https://github.com/openhab/openhab-garmin/issues/396).

### Glance: the build profiles

The app is a **widget**, and a widget that the simulator shows as part of the
glance page is started **in glance mode** (32 KB budget) until it is selected.
The driver selects it with DOWN then SELECT, which opens the app and runs
`getInitialView()`; the earlier "the simulator never selects it" reading was a
wrong key sequence, and the `AppLifecycle.setGlance()` latch hypothesis is
retired. The real glance view is still not exercised by default, because E2E
builds compile the `watch-app` profile. Three profiles exist:

| Profile | What it does | What it proves |
| --- | --- | --- |
| `watch-app` (default) | Stubs the glance view **and** writes `<artifacts>/build/manifest-watch-app.xml` with `type="watch-app"`, pointing the generated jungle's `project.manifest` at it | The right app type for a direct launch, which the driver performs with DOWN then SELECT. The glance view is stubbed, so widget and glance modes are **not covered**. |
| `without-glance` | Stubs the glance view, keeps the widget manifest | Compiles, and the widget still starts in glance mode. |
| `with-glance` | Compiles the app's own glance view | Not yet measured. The `Invalid Font Specified` crash this profile used to hit was the empty device font pack, which the runner now stages; whether the real glance renders with the pack in place is the open question, not a known defect. |

A scenario may name its own `build_profile`; the run's profile remains the default for
every scenario that does not. The `localisation-error-config-url*` scenarios select
`without-glance`: with the `watch-app` manifest the simulator exits the app before it
renders the configuration error view (measured at #446), so their documented startup state
is only reachable with the widget manifest.

`watch-app` is the only valid plain-app type in `monkeybrains.jar`
(`AppTypeManager`: `audio-content-provider-app`, `background`, `datafield`,
`glance`, `watch-app`, `watchface`, `widget`, `barrel`); `app` and `watchapp`
are rejected as `Unknown app type`. The checkout's `manifest.xml` is never
edited: the copy lives in the build output.

- The profile and the full `monkeyc` command are printed for every build, so a
  run is explainable from its log. There is no `-x` in that command:
  `monkeyc -x` is rejected together with `-f` (`The -f command line option is
  incompatible with the options -x, -m, -z`), and the jungle's
  `excludeAnnotations = glance` removes `OHApp` — the manifest entry class —
  and shared classes such as `SitemapStore`, `E2ETrace` and `AppLifecycle`,
  which are annotated `(:glance)` too. The build then fails with
  `Cannot find entry point class '$.OHApp'`.
- A green `watch-app` run says **nothing** about the widget or glance modes.
  Those scope entries are **not yet verified** in
  [coverage.md](coverage.md#summary): waived with that reason, not blocked by a
  defect.
- Capture the app's own glance before claiming anything about it:

  ```bash
  python -m e2e build --device fenix7 --with-glance
  python -m e2e run <glance-scenario> --with-glance --update-goldens
  ```

  If it still fails to draw, record what happens there; do not "fix" the
  glance to make the suite green.

The earlier `GlanceViewDelegate` idea is recorded here so it is not retried:
`Toybox.WatchUi.GlanceViewDelegate` has one method, `onGlanceEvent`, documented
as "Invoked when certain glance event occurs, none for now". There is no select
handling, so a delegate cannot be why the simulator stays in glance mode.

## `-1001` on a healthy 200

Once the launch sequence worked, the app reached the sitemap request and reported:

```text
E2E:VIEW;category=sitemap;view=LoadingView;depth=1
E2E:SITEMAP;result=error;code=-1001;bytes=-
E2E:ERRORVIEW;id=S:-1001;code=-1001
```

while the shim logged the same request as a success:

```text
GET /rest/sitemaps/garmin_e2e -> 200, 207 ms, 11,113 bytes
```

That contradiction is not a measurement error. `-1001` is
`Communications.SECURE_CONNECTION_REQUIRED`, which `docs/USAGE.md` names "secure
connection required", and `BaseRequest.checkResponseCode()` throws for anything
but `200`.

**Superseded by observation: the same BLE/plain-HTTP configuration loads the
sitemap once the launch waits long enough.**

```text
E2E:CONNECTION;mode=BLE
E2E:VIEW;category=sitemap;view=LoadingView;depth=1
E2E:SITEMAP;result=success;code=200;bytes=27936
E2E:VIEW;category=sitemap;view=HomepageMenu;depth=1
```

with `UseHttpsRequirements=0`, `Language=0`, `BleState=2` in `simulator.ini` and a
50 s settle. So `-1001` was **not** a protocol refusal and neither
`UseHttpsRequirements` nor `--mode wifi` is a fix: the earlier runs were launches
whose keys never landed (input delivery on this guest is nondeterministic, see
"Opening the app: DOWN, then SELECT"), so the request the shim logged belonged to
a launch that then failed differently. The key is still written because a working
installation has it, and `--mode`/`--language` stay because scenarios legitimately
differ in what they exercise — but the driver does not depend on either for the
request to succeed.

`bytes=27936` in that line is the app's **estimated** footprint for the
11,113-byte payload, not the body: the 16 KiB wall documented in
[fixture-limits.md](fixture-limits.md) applies to the response body.

If a run still reports `-1001`, check the settle first (the launch log says
whether the screen was stable) before suspecting the transfer; the size and
protocol measurements below only matter once the launch is deterministic.

1. **Payload size.** Build the ~1 KB variant with the checked-in fixture and run
   the same contract:

   ```bash
   python -m e2e build --device fenix7 --settings small-sitemap
   python -m e2e contract-test --driver wine --prg <built.prg>
   ```

   `small-sitemap` points the app at `garmin_localisation_long` (1,014 bytes)
   instead of the ~11 KB `garmin_e2e`. If both sizes report `-1001`, payload size
   and response time are ruled out; if only the large one does, it is a
   size/timeout effect in the simulator's HTTP stack (the 16 KiB _parse_ limit is
   a separate wall).
1. **Protocol.** Run the shim with HTTP/1.0 instead of HTTP/1.1 (the committed
   shim uses 1.1). A stack that waits for the connection to close would also fail
   after a served 200. The operator measured one HTTP/1.0 run that served a
   request in 107 ms but did not reach the app — with the broken launch sequence,
   so that result is **untested, not disproven**; repeat it now.
1. **The simulator's own view.** `CIQ_LOG.YML` records the transfer from the
   simulator side and is copied to `<artifacts>/logs/CIQ_LOG.YML`.

Record which combination produces `E2E:VIEW;category=sitemap` rather than
`SITEMAP;result=error;code=-1001`, because the two are indistinguishable in the
shim log alone.

A related app-side note from the same run: with the error view on screen the app
died with `Invalid Font Specified` at `ErrorView.mc:144` (`drawTextArea()`), the
same class of fault as the glance crash in #396 but on the error path. It now
also happens after the sitemap loads: `HomepageMenu` fails the same way, so three
different screens — glance, homepage and error view — hit it, and it reproduces
on devices emulating Connect IQ 3.4.5, 5.2.0 and 6.0.3 alike.

**It is not a simulator-version regression.** The number in the window title
(`CIQ Simulator - <device> (6.0.3)`) is the **emulated device runtime**, taken
from `Devices/<device>/compiler.json` `connectIQVersion` (fenix7 5.2.0,
fenix847mm 6.0.3, fenix9pro47mm 6.0.3, fenix6pro 3.4.5, edge540 6.0.0); it is not
the simulator's build. The maintainer runs the same SDK, so
installing an older SDK cannot test anything — that experiment is withdrawn. The
driver now logs the emulated runtime from `compiler.json` at start, so the title
number cannot be misread again.

The remaining difference between the working setup (Windows) and this one is how
Wine handles fonts. Two experiments, in order:

1. **Install a standard font set into the Wine prefix** (`drive_c/windows/Fonts`,
   or `corefonts` via winetricks when it is available in the runner image) and
   rerun the same PRG and launch sequence. If the simulator asks GDI+ for a face
   the prefix lacks, this is a runner-image fix, not an app fix.
1. **Run once with `WINEDEBUG=+font`** and capture which faces are requested and
   what Wine returns around the `Invalid Font Specified` crash. That log is the
   evidence to act on if installing fonts changes nothing.

Record both outcomes here when they are measured.

One distinction that matters when reading a run: `E2E:VIEW;category=sitemap;view=HomepageMenu`
means the view was **constructed**, not painted. The trace can assert structure
today; it cannot yet assert that anything appeared, because the paint path is
where the font failure lives.

## Runtime mode and night mode

`mode` and `nightMode` are `simulator.ini` keys, so the harness can test that
the app **starts** in BLE, Wi-Fi, Offline and night mode. A **mid-run
transition** — the connection-mode indicator changing, the Wi-Fi-only sitemap
update, the night theme — needs the simulator's own menus, because the app never
re-reads the ini.

### The menu bar is real, and where its popups are drawn decides the driver

The simulator **has** a menu bar: `File`, `Settings`, `Simulation`,
`Data Fields`, `adb Connection`, `Help`. Measured on 2026-11-28 against the SDK
9.3.0 Windows build, with the Win32 API:

| Measurement | Result |
| --- | --- |
| `GetMenu(window)` | a real menu handle, not zero |
| top-level labels | the six above, with mnemonics `&File`, `&Settings`, `Si&mulation`, … |
| `Settings -> Connection Type` | `BLE`, `WiFi`, `LTE`; each a submenu of `Not Initialized`, `Not Connected`, `Connected` |
| item command ids | BLE 6051-6053, WiFi 6054-6056, LTE 6057-6059 |
| selecting an item | the menu's check state changes (`WM_COMMAND 6052` and `6192` tested) |
| popup windows on Windows | a separate `#32768` window (the BLE submenu is 121x72) |
| popup windows under Wine | **none**: Wine draws the popup inside the simulator window |

That last row is the whole driver decision. The menu bar exists in both builds,
but:

- **Wine** gives X no window for the popup, so a driver cannot read its
  geometry. It would have to find the labels and rows by pixel probing, and a
  click that opens the right pixel region proves nothing about which item was
  selected.
- **Native GTK** menus are ordinary X windows, and the keyboard path (mnemonic,
  arrows, `KP_Enter`) is the ordinary GTK menu interface. No coordinates are
  involved, and the popup's appearance is observable with `xwininfo`.

So the connection-mode capability belongs to the `native` driver. It is
implemented as a pure key plan over the measured menu model
(`sim/menus.py`: `connection_menu_selections`, `menu_key_plan`) and a driver
method that only _issues_ the keys. The **effect** is proven by a new
`E2E:CONNECTION;mode=...` line from the app — the scenario step fails without
it, and the start-up line never counts.

The key plan itself has **not** been executed against either build yet: the
measurements above are the menu model (labels, order, ids, and that a selection
takes effect), not the mnemonic/arrow sequence. The VM gate in "What the native
driver does not prove yet" is what proves it, and a failure there names the keys
and popup ids it saw so the plan can be corrected with evidence instead of a
guess.

The earlier "no menu bar" note was a misreading of "no X window for the menu".
`WineSimulatorDriver.probe_menus()` remains diagnostic: it reports what each
point did, and an empty report is now explicitly _inconclusive_ rather than
proof that the menus are absent.

### What the harness provides now

Two drivers can select the connection state, and one can change it under the app:

| Capability | `wine` | `native` |
| --- | --- | --- |
| start in BLE / Wi-Fi / offline (`simulator.ini`) | yes | yes |
| relaunch in another start-up mode (`restart_in_mode`) | yes | yes |
| `E2E:CONNECTION` asserted at start | yes | yes |
| **push the app and run a scenario, on the 24.04 image** | yes: Wine 9.0 pushes the app (see "Driver status: Wine 9.0 and the measured 22.04 limit") | yes (window and menu measured; contract re-run pending) |
| change the mode **while the app runs** | no | yes (`set_connection_mode`) |
| menu probe report | yes (diagnostic) | yes (and popups are X windows) |

### Driver status: Wine 9.0 and the measured 22.04 limit

The image was on 22.04 only because SDK 9.3.0's native simulator linked
`webkit2gtk-4.0`, which 24.04 dropped. That base shipped Wine 6.0.3, and at
`f70e7a7` it was measured failing: the simulator starts and maps its window,
`monkeydo` connects, and the app is never pushed - no console output, no
`CIQ_LOG.YML`, and the captured device area stays 260x260 uniform black (two
runs, fresh and existing prefix). That measurement is why `--driver wine`
exited 2 instead of spending the readiness budget on a known failure.

SDK 9.3.1 removed the constraint: its native simulator links `webkit2gtk-4.1`
and `libsoup-3.0`, which 24.04 has, and 24.04 ships Wine 9.0 - the version the
original Wine runs were produced with. Both drivers therefore work in one image.

- **`run` still defaults to `native`.** It is the only driver that can change
  connection mode while the app runs, and the base move does not change that.
- **`--driver wine` is the independent cross-check.** A native failure can be
  reproduced on the Windows simulator build instead of inferred. A custom base
  with Wine 6.0.x is still refused up front, and the driver appends the same
  diagnosis to the `app-ready` error, so a 6.0.x push failure keeps reading as
  Wine's limit.
- **`native` is the CLI default, but not yet verified as reliable.** Its window
  comes up when the simulator runs in place (446x700 for fenix7 on this build).
  The first-input flake above is the open blocker (#446); do not read the default
  as a recommendation.

**Measured on the 24.04 image with SDK 9.3.1 (fenix7, 2026-12-14).** Before the
goldens were re-captured, native `smoke` failed only `smoke/launch-and-poll` and
`regression` only `unsupported-widget`, both on the golden: 809 and 765 px of
270,722, every differing pixel inside the simulator's bottom status strip at
`(84,589) 238x13`, with the 260x260 app canvas pixel-identical. Two independent
launches produce identical strips (diff 0 over the whole window), so both goldens
were re-captured and are not flaky. `--driver wine` runs `smoke` with the golden
waived visibly (goldens are native-owned, see "Driver status"); a Wine run is a
behavioural cross-check, not a pixel verdict. Restoring Wine also required
accepting the openbox frame in the pointer guard: the frame is larger than the
client, so the old check refused every click while the app was pushed and polling
normally.

`python -m e2e simulator-probe --driver native --prg <built.prg>` runs the menu
experiment and the mode restarts in one go, in **your own container** (a restart
disturbs a running suite); `--driver wine` is still accepted. The transition
scenarios are run with `--driver native`:

```bash
# The run prints `built <path>` for every PRG it compiles; the path is
# artifacts/build/<device>/<digest>/openhab-garmin-<device>.prg.
python -m e2e run extended/connection-ble-wifi --driver native \
    --prg artifacts/build/fenix7/<digest>/openhab-garmin-fenix7.prg
```

Under `--driver wine` each `connection-*` scenario is reported **skipped** with
the reason that the driver cannot script the menu; it is never reported passed.
A dry run reports the switch as skipped too.

### The compiled PRG lives under a per-build directory

Every run compiles the checkout it was mounted with (see `e2e/build.py`), and the
output now goes to `artifacts/build/<device>/<digest>/openhab-garmin-<device>.prg`,
where `<digest>` covers the source tree, the build profile and the compiled
property defaults. Two scenarios that differ only in their sitemap therefore get
their own binary instead of overwriting each other, and a source change lands in
a new directory rather than under a name an earlier run could reuse.

`artifacts/build` is a **cache**: deleting it costs a rebuild and nothing else.
The run prints `built <path>` for every PRG it compiles, so the exact path to
pass to `--prg` is in the log rather than assumed.

### The experiment results

| # | Experiment | Outcome |
| --- | --- | --- |
| 1 | click the menu bar | menus open: a click on `Settings` opens it, hovering `Connection Type` opens its submenu. Under Wine the popup is in-window and invisible to X; on Windows it is a separate `#32768` window |
| 2 | drive a transition | implemented for the `native` driver from the measured menu model: mnemonic + arrows + `KP_Enter`, proven by a new `E2E:CONNECTION`. Under Wine the item cannot be selected deterministically, so the capability is not claimed there |
| 3 | native Linux simulator | GTK menus are X windows, which is why the capability is native-only. Run `python -m e2e contract-test --driver native --prg <prg>` on the VM to exercise it |
| 4 | restart fallback | start-up mode and night mode stay available through `restart_in_mode`, documented as **start-up** coverage |

The coverage consequence is recorded in `tests/config/scope.yaml`:
`communication.transitions.from-ble` (BLE → Wi-Fi and BLE → offline),
`communication.transitions.to-ble` (Wi-Fi → BLE and offline → BLE) are covered
by the four `connection-*` scenarios, and those scenarios are the only claim.
`communication.transitions.wifi-to-offline` is waived: its scenario was removed
after 0/5, which #458 traced to the period's `Return` menu key also being SELECT
(the menu pressed the watch and left the app on its system sync screen); the
post-menu press is delivered with `KP_Enter`, but the transition's `OFFLINE` is
still only 2/4-2/5 because a `BACK` after the failed sync has ended does not call
`onStopSync`. The measurements and the YAML are in #458. `communication.transition-indicators` stays waived: the
rendered indicator and the settings-menu value have no trace field, so the
scenarios capture them and list the review in `manual_checks`.
`sitemap.theme` stays waived (night mode is still start-up only), and
`lifecycle.connection-return` stays waived only for the error-view/latency part
after a long outage.

### Start-up mode is not a transition

- "The app **starts** in Wi-Fi" is covered by `restart_in_mode` and by the
  existing `mode: wifi` scenarios. It exercises the start-up branch.
- "The app **transitions** to Wi-Fi while running" exercises the connection-mode
  indicator, the Wi-Fi sync path and the sitemap update after the switch. It is
  covered by `extended/connection-*` on the `native` driver, whose `connection`
  step requires a new `E2E:CONNECTION` line; the wine fallback skips those
  scenarios rather than pretending to run them.

## Window size is per device

The simulator persists a window size per device and sizes the window to that
device's art: measured on the guest, **fenix7 is 409x600** and **fenix847mm is
713x961**. Each device's `simulator.json` (`display.location`, `keys[].location`)
is in that device's own art space and maps **1:1 to its own window**, so the
driver reads the geometry on every run and never assumes a size.

`wait_ready` records the size and then checks that the declared
`display.location` fits inside it:

```text
window geometry: 713x961 at (+0,+0)
declared display 134,221 454x454 fits the 713x961 window 1:1
```

If it does not fit, the run stops, because that means the window is another
device's size or the simulator ignored the device — the failure mode that made a
409x600 assumption look correct for fenix7 only:

```text
the simulator window is 409x600, but fenix847mm declares display.location
134,221 454x454, which does not fit inside it.
```

An `E2E_WINE_SCREEN_RECT` pin overrides the check (the operator's rectangle wins
when the definition is wrong). The window position is re-read immediately before
every click, because it changes between runs.

## The launch uses the keyboard only

Measured A/B on the same VM, minutes apart:

| head | `regression/critical-error-recovery` |
| --- | --- |
| `635fb99` | **passed** 159.4 s, 49 requests |
| `731e29c` | **failed** 255.7 s, 0 requests |

`731e29c` fixed the click arithmetic (the press point was made relative twice), so the
launch's mouse variants went from raising `xdotool` exit 1 to **actually pressing** - and
every scenario then stayed on `GlanceSitemapView`.

The mechanism is the `declared hit areas (hold)` variant: it presses `onMenu` at `1,244`,
and a **held MENU on the glance** opens a menu, after which the following
DOWN/DOWN/RETURN selects inside that menu instead of opening the app. Before the
arithmetic fix that variant never landed, so the launch was silently carried by the
keyboard path.

So the native launch rotation is the two keyboard variants, `keyboard keydown/keyup` first;
a touch-only device still launches with a tap, and scenario presses prefer the keyboard
(see below).

**And a fact worth recording**, because it invalidates older conclusions: the mouse press
path was _silently unusable_ before `731e29c` - every click raised `xdotool` exit 1 - while
the harness reported it as a variant that "produced no connection". Any conclusion drawn
from a mouse press before that head was drawn from a click that never happened.

### Keys are delivered; synthetic clicks at device coordinates are not

Measured at `70ca006`, and it is a property of the build, not of a scenario:

```text
click target: window 2097164 (top level) at window (356,145); screen (735,387);
  getmouselocation reports window 4194566 at (735,387)
FAILED step 4 (press): press ENTER x1: the app reported no input derived from the press:
  mechanism=mouse (simulator window 2097164 at (356,145), pointer verified)
```

The pointer was at exactly `+379+242 + (356,145) = (735,387)` - the arithmetic and the
delivery were right, and the app ignored the click. At the same head, every launch attempt
reached the app through `keydown/keyup` on `Down` and `Return`. So on the native build
**keys are delivered and synthetic clicks at device coordinates are not**, and navigation
uses the keyboard:

| button | keysym | path |
| --- | --- | --- |
| `UP`, `DOWN` | `Up`, `Down` | keyboard |
| `ENTER` | `Return` | keyboard |
| `BACK` | `Escape` | keyboard |
| `MENU`, `START` | none | declared hit area (click) |

`MENU` and `START` stay on the hit area on purpose: their bindings (`ctrl+m`, `ctrl+s`) are
the **simulator's own accelerators**, so sending them would open the simulator's menu
instead of pressing the watch's button. A control with no keysym keeps the corrected click,
and the click is measured like any other press - a click that the app ignores still fails
the step.

### The first key after a focus change is dropped (measured)

A simulator window that has just gained focus ignores the **first** key event it receives.
Measured in a 16-run lab at #446 (two repeats of eight forms, each on a fresh simulator
and app):

| form | outcome |
| --- | --- |
| `activate; Down; Return` | stays on the glance: the `Down` was dropped |
| `activate; F13; Down; Return` | opens: `F13` consumed the drop |
| `activate; Down; Down; Return` | opens: the drop removed one, so one page-down landed |
| `activate; F13; Down; Down; Return` | stays: two page-downs is the wrong sequence |
| `activate; F13; wait 3 s; Down; Return` | opens: the drop is not a timing race |
| `activate; F13; Return` | stays: the primer itself opens nothing |

The native driver consumes the drop with a `Shift_L` tap before each key after a
focus change (`_prime_key_delivery`). `Shift_L` is mapped, so the tap needs no keycode
remap and no XKB recompile; `E2E_NATIVE_PRIME_KEYSYM=F13` selects the #446 lab key for
an A/B, and `E2E_NATIVE_NO_PRIME=1` disables the primer. The tap itself is not a
device action: the measured contract is that a primer tap with no following key opens
nothing.

The drop is also why the launch used to send two page-downs: the first was always dropped,
so two arrived as one. With the primer the launch sends the measured **one** page-down, so
a press that does arrive is never a repetition of an earlier one.

### The glance-to-app transition sometimes never paints (measured)

In about one run in four the app opens - `E2E:CONNECTION`, a sitemap view, `E2E:FOCUS`, and
a steady stream of sitemap polls - while the display stays on the glance. The post-launch
screen then matches the pre-launch glance at **749 px**, against **4244-5890 px** when the
app paints, and no key reaches the app: the simulator's own `alt+s` menu does not open
either. At failure the driver measured X focus and `_NET_ACTIVE_WINDOW` on the simulator, no
key down (`XQueryKeymap`), no keyboard grab (`XGrabKeyboard` succeeds), an unchanged server
keymap, and no change from a forced focus transition, a resize, a window move, a re-map or a
window-manager restart. Only a new simulator process paints.

`wait_ready` therefore runs a paint gate: it compares the post-launch screen with the
pre-launch glance (and rejects a blank window, which has 2 colours) and restarts the
simulator and app when the app was not painted, up to `NATIVE_PAINT_GATE_ATTEMPTS` (6).
Only the not-painted state is retried: a readiness error is surfaced immediately, and an
app whose newest error view is the configuration error (`ERRORVIEW;id=UI:CONFIG`) is not
gated, because that view is shown directly rather than through the glance-to-app transition
(edge540's configuration error view differs from the glance by only ~1132 px, so the pixel
check would restart a correct run). Every other error view did go through that transition
and is gated: on `regression/unsupported-widget` the painted `S:JSON` view is 8,609 px from
the glance and a stalled launch is 749 px, and `extended/connection-offline-ble` starts on a
painted `S:OFFLINE` view that is equally far away (#462).
`E2E_NATIVE_PAINT_GATE=0` disables it for measurement. A restart discards
an app that may already have consumed a one-shot scenario rule (`times: N`), so the engine
re-applies the scenario's startup shim rules through `driver.on_restart`.

A run must not be diagnosed while another run is using the same container: a second
simulator holds port 1234 and the app can connect to the wrong one, which looks exactly
like this stall. The gate restarts the simulator, not the machine, so it covers a stall
that is per process; a machine-wide stall fails the run with the captures attached.

**The 749-vs-4244 px separation is not reliable, and this is still open (#446/#451).**
Measured on 2026-12-20: the launch's own `Down` scrolls the glance carousel before the app
is pushed, so an **unpainted** launch differs from the pre-launch glance by
**3,946-5,025 px** - inside what the section above calls the painted range. Six paint-gate
attempts on `smoke/launch-and-poll` were followed by a screen that was still the glance
(35 ink blobs, the golden's floor is 40); a painted fenix7 sitemap was measured at
5,036-5,890 px, so a pixel threshold cannot separate the two states either. The
**golden guard** is what rejected the capture, and the scenario failed honestly. Raising
the gate's floor to the painted value rejects genuine fenix7 paints; a view-aware floor
does not separate them either. The gate remains as it is, the limitation is recorded here,
and a green campaign still starts from a fresh runner. This is not the #461 session
degradation: the app had opened (its trace reports the view and `FOCUS`), and a
container restart does not change it.

The two builds are not interchangeable here, so the keysym set lives per driver
(`_proven_keysym`): the native driver widens it, Wine's keeps its two, and neither claims a
keysym it has not seen work.

## Input

`press` and `tap` first focus the simulator window:

```bash
xdotool windowactivate --sync <window>   # needs a window manager
xdotool windowfocus --sync <window>      # works on bare Xvfb
```

Xvfb runs without a window manager, so `windowactivate` normally fails. That is
recorded as a note and is not fatal, because `windowfocus` uses `XSetInputFocus`
and is sufficient for synthetic key and pointer events. If `windowfocus` fails,
the driver raises: without focus the events would land on another window, and a
"passing" run would have pressed keys into the void.

Button definitions are **hit areas, not keyboard keys**. `simulator.json`
declares each physical button as a rectangle with a behaviour, for example
`fenix7`:

```json
"keys": [
  {"behavior": "onSelect",     "id": "enter", "location": {"x": 356, "y": 145, "width": 44, "height": 69}},
  {"behavior": "previousPage", "id": "up",    "location": {"x": 1,   "y": 244, "width": 44, "height": 69}},
  {"behavior": "onMenu",       "id": "menu",  "isHold": true, "location": {"x": 1, "y": 244, "width": 44, "height": 69}},
  {"behavior": "nextPage",     "id": "down",  "location": {"x": 21,  "y": 336, "width": 44, "height": 69}},
  {"behavior": "onBack",       "id": "esc",   "location": {"x": 356, "y": 336, "width": 44, "height": 69}}
]
```

`press` maps the semantic button (`onSelect` → `ENTER`, `previousPage` → `UP`,
`nextPage` → `DOWN`, `onBack` → `BACK`, `onMenu` → `MENU`) and delivers it by the path the
driver has proven: a keysym where one is proven ("Keys are delivered; synthetic clicks at
device coordinates are not"), otherwise a **click of the declared rectangle**, with
`isHold` producing a press-and-hold (mouse down, `HOLD_MS`, mouse up).

The declared rectangles are already in the window's **client space**, so there
is no window-size scaling. Measured on the guest: the client area is
`409x600`, and `fenix7` declares `display.location = {79,149,266,266}` — the
260 px screen drawn at 266 px by the simulator itself, inside a 409-wide client
area. Multiplying those numbers by `window/declared` was wrong and moved a
click off the bezel; `press` and `tap` now share one `CoordinateMapper`, so a
tap and a click of the same declared point land on the same pixel. A test
asserts exactly that agreement.

`E2E_WINE_SCREEN_RECT` is the only transform: it pins the screen rectangle and
the same scale/offset re-anchors the key hit areas, for a window that really is
showing a different rectangle. `logs/driver.log` records the mechanism for every
press: the clicked window point and the mapper source, or the keysym.

### Input: the sequence that was missing

**Input reaches the simulator; the earlier "no input" conclusion was wrong.**
From the glance page the app opens on **DOWN, then SELECT**. Every measurement
below pressed SELECT first, so the table records what those sequences did, not
whether input arrives. The working run and the two defects it exposed are in
[simulator-input.md](simulator-input.md).

The table is kept as history: every row was measured with the screen rectangle
cropped before and after, the shim's `/__requests` polled after every step, and —
from `658f500` on — an **idle baseline**: two captures a second apart with no
input, so a screen that redraws on its own cannot be mistaken for a press that
worked.

| Input | Screen change | Requests |
| --- | --- | --- |
| `Down` (`nextPage`), `Up` (`previousPage`), repeated | 0 | 0 |
| keys `a`, `b` | 0 | 0 |
| `Return`, `KP_Enter`, `Escape`, `Menu`, `space`, `F5`, `F6` | 0 | 0 |
| mouse click on the declared `enter` hit area, pointer verified | 0 | 0 |
| mouse click inside the screen, pointer verified | 0 | 0 |
| the same clicks with `matchbox-window-manager` and `windowactivate --sync` | 0 | 0 |
| the same clicks inside a Wine virtual desktop (`wine explorer /desktop=ciq,1024x768`) | 0 | 0 |

Three earlier numbers of 749/731/638 px for `Down`/`Up` were **the app's first
draw landing late**, not input: with the idle baseline in place every press
measures **0 px**, including the arrow keys whose changes those numbers were.
That is exactly the false positive the baseline exists to catch, and it is why
the per-press measurement is evidence and `press-sequence` is the verdict.

With the pointer verified over the simulator window id at the hit areas and
inside the screen, and with a window manager present or absent, and in a Wine
virtual desktop, every select-first click was silent. That was a sequence
problem: the glance carousel needs DOWN before SELECT. The pointer, focus,
window manager and event source were never the variable.

The consequence, corrected for the next reader:

> The glance needs DOWN, then SELECT. All earlier attempts pressed SELECT first.
> Input was never broken, and UI-level assertions are available on this host.

The source analysis in [simulator-input.md](simulator-input.md) (XTEST is an
ordinary XI2 slave; Wine builds `WM_INPUT` from the same hardware message as the
legacy messages; no synthetic flag exists) is why the input path was the wrong
place to look. The device-backed pointer run showed the same thing from the
other side: a real device moved the pointer, and a select-first click still did
nothing.

The `press`/`tap` machinery is kept and is correct: it delivers input. What was
missing was the sequence the readiness path used, and `launch()` now sends the
measured one. The contract cases (`app-entry`, `input-delivery`, `press-effect`)
measure that sequence.

**`press-effect` must not pass without an effect, and now cannot.** It once passed
while the app was not running at all, because a pixel comparison cannot tell "the
press changed the screen" from "the screen redraws on its own". Two idle captures
are taken `PRESS_BASELINE_INTERVAL` apart before any input, and a press must
change the screen rectangle by **more** than that idle delta (and by at least
`PRESS_PIXEL_THRESHOLD`). The detail reports both numbers:

```text
press-effect  pass  tap: screen change 60000px in the screen rectangle (idle baseline 5000px)
```

and a case with no `E2E:` output at all fails immediately with "the app produced
no E2E: console output at all … This is a launch problem, not a press problem",
so an unstarted app can never satisfy it.

`press` therefore picks its path and records it:

1. `E2E_WINE_KEY_<BUTTON>=<keysym>` (or `--key BUTTON=KEYSYM`) always wins;
1. a documented keyboard binding (currently `UP=Up`, `DOWN=Down`) is used
   instead of the declared hit area;
1. otherwise the declared `keys[].location` rectangle is clicked;
1. the last resort is the documented keysym (`START=ctrl+s`, `ENTER=Return`,
   `BACK=Escape`, `MENU=ctrl+m`).

`--key` exists so a candidate key can be tried without a code change. Given the
measurements above it is an escape hatch, not a workaround:

```bash
python -m e2e contract-test --driver wine --prg <prg> --key ENTER=Return
python -m e2e contract-test --driver wine --prg <prg> --key ENTER=KP_Enter --key MENU=Menu
```

Each measured press reports its path, its effect and (with `--shim-url` or
`E2E_SHIM_URL`) the shim requests it caused, in the normal contract output:

```text
press[DOWN]   skipped  mechanism=keyboard (keysym Down); effect=none; screen=0px; requests +0 — no effect in isolation; the press-sequence case is the delivery verdict
press[ENTER]  skipped  mechanism=mouse (window (378,180)); effect=none; screen=0px; requests +0 — no effect in isolation; the press-sequence case is the delivery verdict
press-sequence fail   a sequence of DOWN, DOWN, UP produced no effect on any press
```

On this guest `press-sequence` fails because its sequence is DOWN, DOWN, UP: it
never presses SELECT after the DOWN, so it cannot open the glance. The case
needs the two-step sequence; the environment is not the cause.

**The per-press measurement is evidence; the sequence is the verdict.** A single
`DOWN` at the top of a glance list legitimately changes nothing, so a per-press
pass/fail verdict would be unfair to a working input path. `press-sequence`
presses `DOWN`, `DOWN`, `UP` and requires at least one measurable effect, which is
a fair test for cumulative navigation and still catches a completely dead input
path (all three silent = fail, with every mechanism in the message). A press that
has no effect is never reported as a pass, and a repeated view is never an
effect: `press-effect` requires a _different_ `VIEW` (category or name), or, once
the app has left the glance, a change inside the declared screen rectangle.

`tap` remains a call-level case because its coordinate is arbitrary; its detail
names the verified window and point, and no effect is asserted there.

### The pointer must be verified, not assumed

A click that lands on the **root window** is indistinguishable from a simulator
that ignores the mouse. That is not hypothetical: on the guest,
`xdotool getmouselocation` reported window `543` (the root) while the simulator
was `85983235`, and Wine logged no button or motion events at all. Every "the
mouse is silent" measurement before this check had that failure mode.

`press` and `tap` therefore never click blind:

1. resolve the simulator window id for _this_ run (it changes between runs);
1. read its geometry immediately before moving, and move the pointer to
   `window origin + declared point`;
1. read `xdotool getmouselocation` back and require the pointer to be at that
   point **and** over the simulator window — the same window id, another window
   belonging to the same PID, or a window whose rectangle lies inside the
   simulator window's. Wine creates several X windows per process (a splash and
   the client area were both seen), so only a window outside the simulator is
   refused;
1. only then send the button. The verified window id and point appear in
   `last_press()` and in `logs/driver.log`.

If the pointer is not over the simulator the driver raises:

```text
DriverError: the pointer never reached the simulator window: `xdotool getmouselocation`
reports window 543, which is the root window, not the simulator (85983235).
```

That is a hard error rather than a silent press, and the pointer is re-moved once
with freshly read geometry first, because a window that moved between reading its
position and moving the pointer looks identical. If `xdotool getmouselocation` is
unavailable the driver records a warning and continues, so an old xdotool does not
break the run.

Verifying the pointer is still necessary: a click that lands on the root window
is silent for a different reason. It is no longer the explanation for the guest's
silence; the select-first sequence was. Keep the check so a future failure does
not repeat the earlier confusion.

### Opening the app: DOWN, then SELECT

The app opens from the glance on **page down (twice in the measured runs), then
SELECT** (measured 2026-11-26). `WineSimulatorDriver.launch()` implements exactly
that and `wait_ready` calls it, so the app now reaches `getInitialView()` and the
sitemap request runs.

An earlier three-run comparison of `Down`, `Down`, `Return` suggested per-key
focus made it deterministic (2/2 with focus, 0/1 without), but the later runs
below show that was luck: the same focused command also fails. Focus is still
taken before every key, because it costs nothing and focus did move between keys
in one run, but it is not the deciding factor.

**Input delivery is nondeterministic on this guest, so `launch()` retries.** The
guest ran the same command in the same container, same PRG, same 50 s dwell and
same focused client window three times:

| Keys | Result |
| --- | --- |
| `xdotool key --clearmodifiers Down` ×2, `Return` | worked: `E2E:CONNECTION`, `SITEMAP;result=success;code=200`, `LoadingView` |
| `xdotool key Down` ×2, `Return` | failed: no `E2E:CONNECTION` |
| `--clearmodifiers` again, after resolving the client window explicitly | failed: no `E2E:CONNECTION` |

So `--clearmodifiers`, the window choice and the variant are all fine; the same
command alternates between working and doing nothing, roughly one run in two, and
the successful runs took anywhere between one and several minutes after launch.
The answer is a loop, not a better single sequence:

1. **Settle until the app is interactive** (below), then send **one** sequence.
1. **Wait `LAUNCH_RESPONSE_WAIT_S` = 4 s** for `E2E:CONNECTION` or a non-glance
   view. `E2E:CONNECTION` is the app starting, which is the guest's success
   signal; a different view or an `ERRORVIEW` also counts.
1. **Repeat every `LAUNCH_RETRY_INTERVAL_S` = 10 s** for up to
   `LAUNCH_RETRY_BUDGET_S` = 180 s (`E2E_WINE_LAUNCH_RETRY_BUDGET`,
   `E2E_WINE_LAUNCH_RETRY_INTERVAL`), stopping the moment the app responds. The
   whole `wait_ready` budget is 300 s.
1. **Cycle the four delivery variants** — declared hit areas, keyboard taps,
   keydown/keyup held 50 ms, and a held mouse button — as cheap alternatives
   inside the loop, not as one-shot attempts. The variant does not appear to
   matter; retrying the same one is what succeeded on the guest. On native the
   rotation is the two keyboard variants only (see "The launch uses the keyboard
   only"): there the mouse variants did not merely fail, they disturbed the
   glance.

Each retry logs its index, elapsed time, variant, the `E2E:CONNECTION` state and
the view, so the flakiness is data in the log:

```text
launch retry 3: variant=keyboard keydown/keyup; elapsed=71.4s
launch step page down 1/2: focus before=10485763; focus after=10485763; view=glance/…; connection=none
command: xdotool keydown --clearmodifiers Down
launch retry 3 (keyboard keydown/keyup) opened the app: VIEW;category=sitemap;view=LoadingView;depth=1
```

The settle itself has three properties:

1. **The window is focused before every key** (`windowfocus`, which needs no
   window manager; `windowactivate` is attempted once and is not relied on).
1. **The glance is given time to become interactive, not just to draw.** The app
   must have been running for `LAUNCH_DWELL_S` = **50 s** since app start
   (`E2E_WINE_LAUNCH_DWELL`), and the screen must be stable (two captures 1 s
   apart that match), bounded at `LAUNCH_SETTLE_MAX_S` = 90 s
   (`E2E_WINE_LAUNCH_SETTLE`). The guest's verified manual command waits 50 s
   after `monkeydo`; a launch at 41.7 s failed every attempt even though the
   screen had been stable for a while.
1. **Every key is sent like the verified command**: focus, a 0.3 s pause, the
   key, then a 2 s gap before the next (`LAUNCH_KEY_GAP_S`), the exact argv
   logged (`command: xdotool …`), and `xdotool getwindowfocus` recorded before
   **and** after every key. After every mouse click it captures
   `launch-step-<step>.png`.

Before the first sequence it also sends one `Down` and measures the screen with
a before/after capture:

```text
selection probe at 52.1s since app start: one page down changed the screen by 4200px — the glance selection moved. This is an early signal only; the launch retries below decide whether input lands.
```

A zero there is **not** a verdict: the probe runs before the first retry, and the
guest has shown `0px` on a run whose second retry then opened the app. The
message says so, and records the elapsed time, so the two are not read as a
contradiction. `E2E_WINE_LAUNCH_DOWNS` changes the page-down count for a device
whose app entry is a different number of pages away.

Success requires `E2E:CONNECTION`, a view whose category is not `glance`, or an
`ERRORVIEW`, so a silent retry cannot pass as a launch.

The app also latches glance mode in its own process:

```monkeyc
if( AppLifecycle.isGlance() ) { return; }   // onStart, onActive, ...
function getGlanceView(...) { AppLifecycle.setGlance(); ... }
```

`setGlance()` sets a process-wide flag, and the simulator does not give the
glance the separate process hardware gives it. Three builds on the guest:

| Build | App source | Result |
| --- | --- | --- |
| `watch-app`, glance stubbed | unchanged | glance only, no request |
| `watch-app` | `getGlanceView()` returns `null`, `setGlance()` kept | still `LANGUAGE` + `category=glance` |
| `watch-app` | `getGlanceView()` returns `null` with no `setGlance()` | `LANGUAGE` only, `monkeydo` exits 0: no first view at all |

Neither the harness nor a build profile may patch the lifecycle: a test build
that changes the semantics would test a different application. The three rows
above were measured with the select-first sequence; they are kept only to show
what that wrong sequence produced. With the measured launch sequence the app
reaches the sitemap, and the `app-entry`, `input-delivery`, `press-effect` and
`press-sequence` cases measure the app, not the sequence.

Two related measurements, so they are not repeated: replacing the glance with a
cleared background changed nothing, and `GlanceViewDelegate` is not a candidate
(it only has `onGlanceEvent`, "none for now"). A widget left in glance mode also
has a 32 KB budget, which is why the glance-only `Invalid Font Specified` may
share the cause. Both are recorded in #396.

`tap(x, y)` takes **device screen pixels**. The driver maps them into the
window through the watch-screen rectangle declared by the device definition:
`simulator.json`'s `display.location` (`x`, `y`, `width`, `height`) is the
authoritative screen position, already in window client space. For example
`fenix847mm` declares `{x: 134, y: 221, width: 454, height: 454}`. The same
mapper and the same optional pin are used as for the key hit areas, so a tap and
a press cannot disagree about where the window is.

`E2E_WINE_SCREEN_RECT=x,y,width,height` overrides the declared rectangle when a
build's window differs. A centred, aspect-preserving fit is only the last
resort, for an SDK whose device definitions ship no `simulator.json`.

For Wine, capturing the root window is not an option: there the root capture was
measured as a single colour, so it would silently satisfy a golden assertion. The
native build is the opposite — `import -window <id>` returns one black colour and
the root carries the content — which is why `native.screenshot()` captures the
root and crops the window out, and refuses a single-colour result either way.
Never trust either capture method without the colour count.

## Failure modes

Every failure names the stage, the timeout, and the next concrete step, so a log
is enough to act on it. The next step is **driver-specific**:
`SimulatorDriver.stage_hint()` names no mechanism by default, and the Wine
driver overrides it with its prefix and the entrypoint's
`link-devices`/`link-fonts` staging. Advice about a Wine prefix is nonsense on a
driver that launches the simulator another way, so a driver overrides the hint
instead of inheriting it. The rows below describe the Wine driver. A simulator
that dies before its window is a **Wine/X state** failure, not an app failure,
and it is what the native driver removes by construction: no prefix, no
`wineserver`, and a lock sweep that runs before every start. It is recorded,
not silently retried.

| Message | Meaning | Next step |
| --- | --- | --- |
| `no X display is answering on ':99'` | the display never came up, or `DISPLAY` names the wrong one | run `xdpyinfo -display :99` in the container; the entrypoint starts Xvfb before staging the SDK |
| `a simulator was already running (window(s) …); stopped it` | a stray simulator was swept before start; the run continues | none, unless it repeats: check that nothing else starts a simulator |
| `the simulator opened an error dialog` | the Wine prefix has no device definitions, or the simulator cannot start | `python -m e2e link-devices`, then check the prefix's `AppData/Roaming/Garmin/ConnectIQ/Devices` |
| `simulator-window … no window titled 'CIQ Simulator' appeared` | the simulator process never produced a window | read `logs/simulator.log`; the device definitions are only one cause at this point |
| `the simulator exited with code 3 before its window appeared` | observed on the guest in two runs (`localisation-settings-menu-fre` and one other). The app is not involved: the simulator process died before mapping a window, which points at a stale Wine/X state (prefix, `wineserver`, display) rather than the PRG. Not proven, and deliberately not retried automatically. | read `logs/simulator.log`; `wineserver -k`, then `xdpyinfo -display :99`; compare with a `--driver native` run, which has no Wine prefix and sweeps its own lock |
| `device title … does not match` / `does not name a device` | **warning only**; the trace stream already proved the app is running | check `LastUsedDevice` in `simulator.ini` if results look wrong |
| `monkeydo exited with code …` | wrong PRG or device name | read `logs/console.log` |
| `app-ready … no console line` | the app started but produced no `E2E:` line | check the PRG is a debug build and the device wiring (`link-devices` is accurate here) |
| `warning: the app is still on the glance page` | the launch sequence did not open the app | read the `launch attempt …` lines: mechanism, point or keysym, and the view each step produced. `E2E_WINE_LAUNCH_DOWNS` changes the page-down count |
| `app-entry … still showing the glance` | `getInitialView()` did not run; the launch sequence did not open the app | read the `launch attempt …` lines: each records the mechanism, the point or keysym, and the view it produced. `E2E_WINE_LAUNCH_DOWNS` changes the page-down count |
| `app-ready … no console output at all` | the app never started: `monkeydo` produced nothing, so this is launch/packaging for that device, not the glance | read `logs/console.log` and the build log; confirm the PRG is the device's build and fits its memory; launch `monkeydo <prg> <device>` by hand |
| `app-ready … output but no 'E2E:' line` | something ran, but not this E2E build | pass the debug PRG built by `e2e build`; a release build prints no trace |
| `press-effect … no E2E: console output at all` | the app was not running, so no pixel change is attributable to input | same as `app-ready`: fix the launch first |
| `press-effect … beat that` | the screen changes on its own by at least the idle baseline, so the press is indistinguishable | freeze the animated region or assert a view instead of pixels |
| `press-effect … no different VIEW` | the press produced a repeated view or none | check the launch log first: the app is only entered by page down then select |
| `press[<button>] … effect=none` | the press ran but changed nothing measurable. A single press can legitimately do nothing. Reported as evidence (`skipped`); the sequence is the verdict | check the mechanism and verified pointer in `logs/driver.log`; then the order of the presses |
| `press-sequence … produced no effect` | no press in the sequence had an effect **while the app was still on the glance**, so delivery has not been shown | read the three mechanisms; delivery on this guest is nondeterministic and the launch retries, so a single silent sequence is not conclusive. `--key DOWN=<keysym>` tries another binding. On an open app the case reports `skipped` instead |
| `the pointer never reached the simulator window` | the click would have gone to the root window or another client, so it was refused | the window moved or is not mapped on this display; re-run, and confirm `xdotool getmouselocation` names the simulator window. This is the failure mode behind every "the mouse is silent" measurement |
| `app-data-reset … did not request its sitemap` | the relaunch answered from the app's cached sitemap; the storage was not cleared | read the `cleared the app's sitemap cache` line for the paths actually removed, and check `E2E_WINE_KEEP_APP_DATA` is not set |
| `app-data-reset … showed an error view` | the launch did not come up from its compiled settings after the cache was cleared | the reset deletes only `APPS/DATA` and `APPS/TEMP`, so the app's persisted values survive; an error view means it could not initialise, e.g. a build without #417 throwing in `Properties.getValue` (`Unexpected Type Error` at `AppSettings.mc:159` in `CIQ_LOG.YML`) |
| `the app reported system language …` | the numeric index was written but the app reports another language, so the index is wrong or was ignored | run `python -m e2e language-scan --prg <prg> --write` and check `tests/config/simulator-languages.json` |
| `language 'pol' has no measured simulator index` | the code is not in the measured map, so the run would be in another language | measure it with `language-scan --write`; until then the run is reported blocked |
| `the app showed the configuration error view` | the PRG was built without the requested properties | rebuild with `e2e build --settings <fixture>`, or pass a PRG built that way |

## The Windows `shell.exe` bridge does not work

Tried on the guest: running the SDK's Windows `shell.exe` under Wine as
`monkeydo -s`, on the theory that it could replace the Linux SDK for launching
the app. It connects (`Found Transport: tcp / Connecting...`) but produces no
app output and the device screen stays black.

The Linux `shell` binary from the official SDK remains the supported path. This
is a recorded conclusion, not an open question, so it does not have to be
re-investigated.

## The native Linux simulator: input and text (#402)

The mounted SDK also ships a native build,
`linux/bin/simulator` (31,142,896 bytes, ELF x86-64, GTK3 + WebKit). It runs the
same `monkeydo` push protocol, so it fits the existing driver shape. It was
exercised end to end on 2026-11-26 in a disposable `ubuntu:22.04` container: it
accepts input, loads the sitemap and **paints the text**, exactly as the Wine
simulator does.

That earlier note said Wine would stay the driver because "a second driver buys
nothing today". The menus ended that: under Wine the menu popups are drawn
inside the window, while GTK menus are X windows, so the native build is the one
that can change connection mode while the app runs. `native` is therefore the
target driver, added as `--driver native`. `wine` remains the default until the
native driver has passed the same corpus on the VM; every report and artifact
directory names the driver, so a verdict is never ambiguous.

### Getting a window under Xvfb

The SDK 9.3.0 binary required Ubuntu 22.04: 24.04 dropped `webkit2gtk-4.0`, and
`ldd` reported 12 missing libraries there. SDK 9.3.1 links `webkit2gtk-4.1` and
`libsoup-3.0`, so 24.04 works; with the following the count is 0 (measured with
`ldd linux/bin/simulator`):

| Purpose | Packages |
| --- | --- |
| simulator runtime | `libgtk-3-0t64 libwebkit2gtk-4.1-0 libsoup-3.0-0 libsm6 libsecret-1-0 libnotify4 libusb-1.0-0 librsvg2-common` |
| display and capture | `xvfb x11-utils x11-xkb-utils xauth xdotool imagemagick` |
| `monkeydo` (`monkeybrains.jar`) | `default-jre-headless` |

`librsvg2-common` alone is not enough; the pixbuf cache has to be regenerated or
the first draw aborts on an Adwaita SVG:

```bash
/usr/lib/x86_64-linux-gnu/gdk-pixbuf-2.0/gdk-pixbuf-query-loaders \
  > /usr/lib/x86_64-linux-gnu/gdk-pixbuf-2.0/loaders.cache
```

The binary on the read-only mount is `-rw-rw-r--`, so it must be made
executable. Do it **in place** in the writable staging copy — `chmod +x
/tmp/ciq-sdk/linux/bin/simulator` — and run it from its own directory; see
"Stage the binary in place; never copy it elsewhere" below.

Three things, and only these three, are needed to get a window:

| Requirement | Failure without it |
| --- | --- |
| `XDG_DATA_DIRS=/usr/local/share:/usr/share` | GTK cannot load Adwaita's settings, logs `Gtk-CRITICAL: _gtk_style_provider_private_get_settings` and never maps a window |
| `GTK_THEME=Adwaita`, `GDK_BACKEND=x11` | the theme and backend are explicit rather than inherited |
| device definitions in `$HOME/.Garmin/ConnectIQ/Devices` | the Linux build reads the same location as `monkeyc`; `python -m e2e link-devices` already stages it |

**No window manager is needed.** Xvfb alone maps a **446×607** window titled
`CIQ Simulator - fēnix® 7 / quatix® 7 (5.2.0)` (measured on the 22.04 runner;
an earlier spike saw 446×700 on a different build, which is why the capture
never assumes a geometry). `matchbox-window-manager` was
tried and is actively unhelpful: it maximises the window to the display size,
which destroys the `display.location` rectangle (fenix7: `x=77, y=146, 260×260`)
that pixel checks crop to.

### Stage the binary in place; never copy it elsewhere

The mounted SDK is read-only and its `linux/bin/simulator` has no exec bit
(`-rw-rw-r--`), so it cannot be executed where it sits. The obvious fix — copy
the binary somewhere writable and `chmod +x` the copy — produces a binary that
starts and then asserts on its first draw:

```text
Gtk-CRITICAL **: gtk_image_set_from_pixbuf: assertion 'image.IsOk()' failed
```

with the backtrace in `InitFromImage()`. The simulator resolves its resources
relative to its own path, and a lone copy has no SDK tree around it.

The working arrangement is the one the entrypoint already creates: the entire
SDK is copied to the writable staging directory (`/tmp/ciq-sdk`), so the tree
around the binary is intact. Set the exec bit there and run it in place:

```bash
chmod +x /tmp/ciq-sdk/linux/bin/simulator
cd /tmp/ciq-sdk && linux/bin/simulator      # resources resolve from its own dir
```

Never `chmod` the mount and never copy just the binary. This was measured while
the native driver was being tried; the native driver itself is parked, but the
lesson is the reason a future one must not "stage" the executable.

### The single-instance lock is `$HOME/Sim-root`

The native simulator holds `$HOME/Sim-root`, a file containing the PID of the
instance. A simulator that died without being reaped stays a **zombie**, and
`kill(pid, 0)` still succeeds for it, so every later start opens the file
`O_EXCL`, sees it, and exits with code 255 within a second — after nothing but
the harmless AT-SPI `dbind-WARNING`. There is no other message. Recovering is
one line:

```bash
rm -f "$HOME/Sim-root"
```

This is the Wine driver's "stray simulator" hazard in a different shape; a
native driver would have to sweep the lock, not just the process.

### What does work

- **Input.** `xdotool windowfocus <window>`, then `xdotool key Down`, `Down`,
  `Return` (XTEST, no window manager, no pointer verification) opens the app
  from the glance: `E2E:CONNECTION;mode=BLE`,
  `E2E:VIEW;category=sitemap;view=LoadingView;depth=1`. Native X input is
  ordinary input, as expected.
- **HTTP.** With `UseHttpsRequirements=0` in
  `$HOME/.Garmin/ConnectIQ/simulator.ini` — the same key and the same flat
  `key=value` format the Wine driver writes — the app loaded the real sitemap
  through a local shim: `E2E:SITEMAP;result=success;code=200;bytes=29680`,
  followed by `E2E:VIEW;category=sitemap;view=HomepageMenu;depth=1`.

Native input deserves to be stated on its own: the older story — "input is
impossible on Linux" — was really "input is impossible **through Wine** with a
select-first sequence". XTEST against a native GTK window is ordinary X input and
is now measured working. Wine is still the default driver, but the native build
has the same primitives: `press`, `screenshot` and the `monkeydo` event stream,
behind the same `SimulatorDriver` interface, plus the menu capability Wine
lacks.

### What the native driver does

`e2e/sim/native.py` drives `linux/bin/simulator` directly. It reuses the Wine
driver's X11, monkeydo and instrumentation code (both push the app with
`monkeydo` and take input through `xdotool`) and overrides only what differs:

| Concern | Native behaviour |
| --- | --- |
| executable | `linux/bin/simulator` (or `bin/simulator`), made executable **in place**; never copied, because its resources are resolved relative to it (a lone copy asserts in `InitFromImage`) |
| `simulator.ini` | `$HOME/.Garmin/ConnectIQ/simulator.ini`, same flat keys as Wine (`BleState`, `WifiState`, `Language`, `UseHttpsRequirements`) |
| device definitions | `$HOME/.Garmin/ConnectIQ/Devices` (staged by `python -m e2e link-devices`) |
| fonts | `$HOME/.Garmin/ConnectIQ/Fonts` (staged by `python -m e2e link-fonts`) |
| single-instance lock | `$HOME/Sim-root`; a stale or zombie PID is signalled and the file removed before a start |
| process environment | `DISPLAY`, `XDG_DATA_DIRS`, `GTK_THEME=Adwaita`, `GDK_BACKEND=x11` |
| app data cleared | the `GARMIN/APPS/DATA` and `TEMP` leaves are deleted before each app launch, and `GARMIN/APPS/SETTINGS` **before the simulator process starts**, below the **measured** root `$TMPDIR/com.garmin.connectiq` (on the VM: `/tmp/com.garmin.connectiq`) and below `$HOME/.Garmin/ConnectIQ` for a build that keeps them there; each path is logged. The store must go before the simulator exists: deleting it under a running process crashes the app in `Properties.getValue`. With no process running, the simulator recreates `<APP>.SET` from the PRG's compiled properties at push. `GARMIN/Settings` and `LOGS` are never **deleted**: the first is device state and the log is the crash evidence. The tree is the same shape as Wine's prefix tree, and `/tmp` survives a container restart (not a recreate) |
| runtime log | `CIQ_LOG.YML` below the persistence root or `$HOME/.Garmin/ConnectIQ`, classified like the Wine one |
| pointer guard | a native GTK top-level has no input child, so `xdotool getmouselocation` can report window 0 under a pointer that is inside it. For native the rectangle decides in that case; a point **outside** the window still fails, so the guard is not skipped and the blind-click pass it prevents cannot come back. Under Wine the pointer resolves to the openbox **frame** around the simulator (measured: a 411x611 frame around the 409x600 client); the frame is accepted only when it contains the simulator window **and** the click point is inside the simulator rectangle, so chrome and a covering window still fail |
| capture | `import -window <id>` returns **one black colour** for the native GTK window (measured: 1 colour against 203 in a root capture). `screenshot()` captures the root and crops the simulator window rectangle out of it, and refuses a single-colour result: a uniform capture cannot support a pixel verdict |
| device canvas | **measured** after the app is up, not taken from `display.location` (that is art space, and the declared rectangle lands on window background). The detector finds the screen-sized region with the most non-background pixels and uses it for taps, declared hit areas and cropping; `E2E_NATIVE_SCREEN_RECT=x,y,width,height` pins it. The measured size must equal the device's declared screen, and a failure reports the window size, the background colour and the capture path |
| launch sequence | the keydown/keyup **hold** is tried first: on the VM, plain XTEST key taps did nothing and the hold opened the app. The rotation is the two keyboard variants only — the mouse variants were removed at `70ca006` because a held MENU from them opens a menu over the glance (see "The launch uses the keyboard only") |
| language | the ini is read back after writing: `eng` must have no `Language` key and a requested code must have its numeric index, or the start fails instead of running in a stale language |
| connection mode | `set_connection_mode()`: the menu key plan from `sim/menus.py`, verified by the engine from `E2E:CONNECTION`. Each of the two selections is driven **and proven separately**: any viewable popup is closed first, `Settings` is opened and observed (accelerator tap, then Alt held, then a **mouse click on the label read out of the window capture** - see "The menu never opened" below), and the popup is closed and re-checked before the next selection. Nothing is sent into a menu that is not open — exhausting the retries fails the step naming the window list, the focus state, the active window, the window manager and the variants that were tried |

The driver never claims that a menu action worked. It sends the keys, records
the popup windows that appeared (X can see them natively) and returns that
evidence; `_do_connection` in `e2e/engine.py` fails the step unless the app
prints a new `E2E:CONNECTION;mode=<target>` after it.

### The menu never opened, so the driver has two measured levers

Measured at `4dad35c`, on a bare `Xvfb`: **neither accelerator opened
anything**, in either transition scenario, in three attempts each.

```text
the menu did not open, attempt 1 (tap):  4 child window(s), 0 new (none), viewable new: none; retrying
the menu did not open, attempt 2 (hold): 4 child window(s), 0 new (none), viewable new: none; retrying
the menu did not open, attempt 3 (tap):  4 child window(s), 0 new (none), viewable new: none; retrying
FAILED step 4 (connection): the simulator's menu did not open after 3 attempt(s), so no arrow was sent
```

The same sequences had opened menus minutes earlier (`bd3af54`: `connection-ble-offline`'s
Wi-Fi leg opened seven viewable popups while `connection-ble-wifi` failed to open
its own), so this is not a build difference - it is nondeterminism. Two levers
address it, and they are tried in this order, each measured:

1. **A window manager.** Without one, no window is ever _active_, and a GTK
   accelerator has nothing to route to. The image installs `openbox` and
   `wmctrl`; the entrypoint starts `openbox` on the display **before** staging,
   with `<decor>no</decor>` so a titlebar cannot move the client window (the
   canvas detection and the 446x700 goldens are anchored to the window as it is),
   and waits for `wmctrl -m` to name it. A WM that never takes the root is a
   warning, not a dead runner. The driver asks `wmctrl -m` once, uses
   `xdotool windowactivate --sync` when a WM answers and `windowfocus` when none
   does, and records the WM name and `_NET_ACTIVE_WINDOW` in every menu failure.
   `matchbox` is not used: it is recorded as destroying the screen rectangle.

**Measured at `2b6d76d`: none of that policy had ever been in force.** The
entrypoint wrote `<position force="no</position>` (an unclosed element with an
unescaped `<`), so openbox rejected the whole file:

```text
/tmp/e2e-openbox-rc.xml:16: parser error : Unescaped '<' not allowed in attributes values
      <position force="no</position>
```

It ran on **defaults** and mapped an "Openbox Syntax Error" dialog that held
`_NET_ACTIVE_WINDOW` and `getwindowfocus` for long stretches (measured: 40+ s at
the start of one run, and again at the end of a failing one). A dialog that takes
the active window at arbitrary moments is the intermittent first-press thief: the
key is sent while it owns the window and reaches nothing. **Every native
measurement before this fix ran under openbox's defaults, not the focus policy
above** (`focusNew no`, `followMouse no`, `focusLast yes`, `underMouse no`,
`raiseOnFocus no`, `decor no`). The element is closed, the entrypoint runs
openbox with `--sync` and fails on a `parser error` line or a "Syntax Error"
window instead of warning, and a unit test parses the generated rc as XML.

1. **Click the `Settings` label.** A pointer clicks this window reliably (the
   offline-command press is a verified click), so the third variant reads the
   menu bar out of the window capture and clicks it: the top
   `MENU_BAR_HEIGHT` rows are split into **ink runs**
   ([`sim/menubar.py`](../runner/e2e/sim/menubar.py)), and the measured label
   order (`File`, `Settings`, `Simulation`, `Data Fields`, `adb Connection`,
   `Help`) picks the second. No OCR and no hard-coded offset: the point is a
   function of the capture, so a build that draws its menu differently either
   yields the right label or refuses. `E2E_NATIVE_SETTINGS_POINT=x,y` pins the
   point and `E2E_NATIVE_MENU_BAR_HEIGHT=<rows>` pins the strip; both are logged.

The rotation is `tap`, `hold`, `click`, and `MENU_OPEN_ATTEMPTS` retries stay in
place whatever the primary mechanism becomes.

**Measured at `a2d0523` on the VM: the window manager is the mechanism.**

```text
window manager on :99: Openbox (wmctrl exit 0)
menu opened by tap on attempt 1: viewable window(s) [4205406]
menu opened by tap on attempt 1: viewable window(s) [4205406]
```

Both legs of `connection-ble-offline` opened on the **first** tap attempt with
openbox active, and that run reached the offline-command step with
`E2E:CONNECTION;mode=OFFLINE` observed. The same scenario minutes earlier without
a WM failed all three attempts with no new window. So `openbox` is a **requirement
of this capability**, not a convenience, and the accelerator is reliable once a
window is active. The click lever stays as a fallback and as the guard's
diagnosis; it did not need to fire.

If a window manager turns out to change the window geometry or position, the
goldens are **not** the symptom: a golden is a crop of the window rectangle, so a
window that merely _moves_ is position-independent and needs no re-capture. What a
moved window breaks is the coordinate math (see "One coordinate frame for a
press"), which is why the window origin is read fresh before every press. Re-capture
the three goldens only if the window **size** changes.

### The action baseline is frozen, and the strip test is relative

Measured at `5ddfe24`: the clean step said `0 viewable` while the baseline handed to
the retry loop held three windows, so attempt 1 read `3 viewable before, 0 newly
viewable` and the menu the tap had opened was invisible for the rest of the action -
the label read then found the strip inked (`1 label run [0-446]`), proving it had
opened.

Two rules follow, and both are now the code:

- the baseline is **exactly** the set the log line names - the viewable popups after
  cleaning, normally none - and it is frozen for the rest of the action. Anything
  viewable outside it is the menu, so a popup arriving after the cleanup is success
  rather than invisibility, and a leftover popup is closed at entry rather than
  absorbed.
- a **strip that changes** is evidence too. The GTK popup can be drawn into an
  already-mapped window, in which case no new viewable id appears at all and the
  strip is the only thing that changes. The comparison is **relative**: the strip is
  sampled once for the action (every 4th pixel, ~791 samples) and a menu counts as
  open only when at least 5% of the samples differ. An absolute test cannot work in
  both directions - measured at `a094cc9`, a _closed_ bar reads
  `1 run covering 446/446`, so "one long run" called the menu open before any key was
  sent and the arrows went into the app, while `ble-wifi` passed once and failed once
  with identical code. Only a change distinguishes a menu from a menu bar.

`_menu_state` now names the baseline it used: `N child window(s), K viewable at
action baseline [ids], V viewable now, D newly viewable ([ids])`.

### The menu-bar reader ignores border rows

Measured at `9edcbc2`, from the `menu-bar-strip.png` the guest returned (446x26, 205
colours):

| rows | content |
| --- | --- |
| 0-4 | a border: two colours, a darker line across all 446 columns |
| 7 | glyphs, 31 colours |
| 22-24 | the lower border, `(222,221,220)` / `(165,165,163)` |

That is a genuine menu bar, and the reader still reported
`1 label run(s) [0-446] -> Settings at not found`: it took the strip's most common colour
as the background and counted the **border line** as ink, so every column was inked and
the whole width merged into one run. The conclusion drawn from it ("a popup covers the
bar") was wrong twice over - the sampled capture comparison said _unchanged_, which
agreed with the measurement.

A row whose ink covers at least 95% of the width is now treated as a border and dropped
before the column runs are computed. A strip with no text rows left - which is what a
popup over the bar looks like - yields no runs, and the reader says so, which is the
correct answer for a bar with no labels to click.

The test fixture is the measured **structure** (border rows, glyph row, six label spans),
not the guest's PNG: that file lives on the VM and cannot be fetched from the workstation.
When it can be copied into the tree, replace `tests/menu_bar_strip.py` with it - a reader
test built from the artefact that actually failed is the cheapest kind.

### The click target: explicit, but not the cause

`E2E_NATIVE_CLICK_WINDOW` chooses which window a click is delivered to, and the default is
`top`:

| Value | Behaviour |
| --- | --- |
| `top` (default) | `xdotool mousemove --window <top level> <x> <y> click 1` |
| `child` | the same through the measured content child |
| `absolute` | the unnamed move: pointer moved, X delivers to whatever is under it |

**This is not established as the fix, and these docs should not imply it is.** At
`42d1076`, `top` passed twice (238.0 s, 248.6 s) while `child` failed three times, so
`top` was made the default. At `4c20d37` that default failed `connection-ble-wifi` twice
with the _same_ signature as `child`:

```text
menu bar strip: unchanged since the clean capture (784 samples) -> no menu over the bar
attempt 1 (tap):  0 viewable at action baseline, 0 viewable now, 0 newly viewable
menu bar (top 26 rows): 8 label run(s) ... -> Settings at (72, 13)   <- the reader works
```

Two runs against three is not a variable. What the evidence supports is a **per-run**
condition: a run either opens the menu on attempt 1, or never opens it in three attempts
with two input mechanisms (accelerator and label click). Random per-attempt flakiness
would sometimes succeed on attempt 2 or 3; this never does. Activation is the cheapest
candidate, so it is now measured with four signals on one line - `getactivewindow`,
`getwindowfocus`, the simulator id and `_NET_ACTIVE_WINDOW` - before every attempt and
after every activation:

```text
activation (before attempt 1 (tap)): getactivewindow 2097164, getwindowfocus '2097164', simulator 2097164, _NET_ACTIVE_WINDOW 0x200003
```

If those lines are identical in a passing and a failing run, activation is not the
variable either, and the next step is a diff of the two logs rather than another
hypothesis.

### Which window receives input: two switches instead of a theory

Measured at `bbe48c6`: nine launch retries, keyboard and mouse, correct coordinates in
both frames (`window (21,336) -> screen (401,579)`, pointer reports `(401,579)`), the
top level focused - and the view never left the glance, once. That is not a coordinate
problem; it reads as the device not accepting input at all. Reverting the pointer and
strip changes did not bring the launch back, so the remaining variable is **activation**,
and two switches make it measurable rather than guessable:

| Variable | Effect |
| --- | --- |
| `E2E_NATIVE_NO_WM=1` | behave as if there were no window manager: no `windowactivate`, `windowfocus` only, logged as such |
| `E2E_NATIVE_ACTIVATE_CHILD=1` | `windowactivate` the simulator's **content child** instead of its top level |
| `E2E_NATIVE_FOCUS_CLICK=1` | opt-in experiment: one button-1 click at the canvas centre before a press retry, recorded with any app event it produces. Only usable if `contract-test` shows the click is focus-only |

The second exists because the window model is now known: the content child is
`448x609 at +378+241` around the `446x607` top level (`825c33b`), and it is the window
the pointer resolves to, so it is the plausible activation target. Each activation is
logged as `activation target: window 4194566 (content child); active window now 0x…`,
so one run says which window the WM made active.

The same head is therefore measurable three ways without another code change: default,
`E2E_NATIVE_NO_WM=1`, and `E2E_NATIVE_ACTIVATE_CHILD=1`.

### The simulator's own children: content, panel and a 1x1 helper

Measured at `825c33b`, with the geometry/class/name descriptions the driver now logs:

```text
simulator windows: 3 permanent viewable child(ren) [4194318, 4194412, 4194566] of 3 viewable
  window 4194318:   1x1   at +-100+-100, class ?, name ?
  window 4194412: 397x107 at +761+486,  class ?, name ?
  window 4194566: 448x609 at +378+241,  class ?, name ?
```

The simulator top level is `446x607 at +380+243`, so `4194566` - two pixels larger on
each side - is its **content child**: the window that receives the pointer and the
clicks, exactly as `pointer reports window 4194566 at (736,388)` said. `4194412` is a
`397x107` panel and `4194318` a `1x1` offscreen helper. All three are chrome or
content, none is a popup.

**Measured at `bee02ff`, the current build has no such content child:**

```text
tree: 0x400149 (448x609 openbox frame)
        0x20000c "CIQ Simulator - fēnix® 7 ..." ("simulator" "Simulator") 446x607+1+1
        + 55 more 1x1 children
```

The simulator toplevel `0x20000c` is the content window, and its only children are
1x1 helpers (plus the openbox frame around the toplevel). `_input_child` therefore
requires a child to be at least the canvas's size before it can be the content
window, and otherwise returns the toplevel. A 1x1 helper that contains the canvas
centre is not a content window, and treating it as one made the pointer guard true
for the wrong reason.

That settles two rules:

- the permanent set is **"the windows that exist before the first menu"**, with no
  further condition. A window that covers the canvas cannot be excluded from being
  chrome, because the content child covers it _by design_: an attempt to treat
  coverage as a discriminator classified the content window as a popup, closed it
  before every press (`cleared 1 covering window(s)` five times per run) and broke the
  launch outright;
- `WM_CLASS` and `_NET_WM_NAME` come back **empty** for all three, so geometry is the
  only descriptor this build offers. The descriptions are therefore logged for
  information only - they are what made the window model diagnosable in one run, and
  nothing acts on them.

### One frame for the pointer, not just for the press

Measured at `a094cc9`, twice with the same message:

```text
pointer parked at (2, 2) in window 2097164      <- parking works, window-relative
FAILED step 11 (press): the pointer never reached the simulator window:
  `xdotool getmouselocation` reports window 1293, which is the root window
```

Parking worked, so the window was mapped and on the display. The press move was the
problem: the press point was being returned in **screen** coordinates while
`_move_verified`/`_absolute` added the window origin again, so the pointer landed
off the window. One frame now, end to end:

- a declared hit area is a **window** point (`_press_point` returns it unchanged);
- validation bounds it to the window (`0 <= x < width`); the canvas is not a
  requirement, because a bezel button sits outside the screen by design;
- `_move_verified` re-reads the geometry, calls `_prepare_press_frame` with it and
  converts to the absolute point **once**, printing both sides:

```text
pointer target: window (356,145) -> screen (736,388) with the window at +380+243 446x607
pointer reports window 2097164 at (736,388)
```

A disagreement is visible in two adjacent lines, and the failure message repeats the
target and the reported location.

### Readiness requires a connection mode

Measured at `5ddfe24`: a launch reported `ready: language=eng mode(s)=['<none>']` and
**passed** step 0, then failed 60 s later with `no request matching GET
/rest/sitemaps/...`. An app that never establishes a connection mode never requests
a sitemap, so that message describes the wrong cause.

Readiness now fails when the scenario requested a mode that maps to `E2E:CONNECTION`
names and no `CONNECTION` event appeared at all, and says so: which mode was
requested, that there was no `CONNECTION` event, that the later "no request" would
misdescribe it, and where to look (the simulator's `BleState`/`WifiState`, the menu
state under `--driver native`, and the app's console log). The launch fixtures in
`test_wine_driver.py` now model a real launch by including a `CONNECTION` line.

### Readiness requires the first sitemap attempt

Measured at `70ca006`: five native runs failed **step 1** with `expected at least N
request(s) within 30 s`, while the same suite served `81`, `151`, `91` and `151`
requests in the runs that got further. The app polls; it had simply not started when
the scenario's first count began, because readiness returned as soon as a view
existed.

`wait_ready` now waits (up to `FIRST_POLL_TIMEOUT_S` = 30 s) for the first
`E2E:SITEMAP` event before the scenario starts, so every later `wait_for_request`
counts from a poll the app has already made. The event is emitted per attempt, so it
means the app has already asked the server for its page. It is not a timing guess:
either the poll happened, and is recorded with its result, or readiness fails naming
the missing poll instead of letting a later `no request matching ...` misdescribe it.

An app that reports `OFFLINE` does not poll, so the wait is skipped there and the log
says why. `first_poll_timeout_s` is the budget; the driver unit tests set it to zero
and drive the trace themselves.

### Declared hit areas are in window pixels, not screen pixels

Measured at `e03b878`: `ble-offline` reached the offline-command press and failed
with

```text
the declared ENTER via onSelect at 356,145 44x69 maps to screen (757,513),
which is inside the window but outside the canvas
```

`356` cannot be inside a 260-wide canvas at any offset, and the device definition
already says why. `fenix7` declares its keys as

```json
{"behavior": "onSelect", "id": "enter", "location": {"x": 356, "y": 145, "width": 44, "height": 69}}
{"behavior": "nextPage", "id": "down",  "location": {"x": 21,  "y": 336, "width": 44, "height": 69}}
{"behavior": "onBack",   "id": "esc",   "location": {"x": 356, "y": 336, "width": 44, "height": 69}}
```

`x=1`, `x=21` and `x=356` in a window a little over 400 wide are the **bezel button
columns**, and `ScreenRect` is documented as "the watch screen inside the simulator
window, **in window pixels**". So `keys[].location` and `display.location` share the
window's coordinate space, and a physical button legitimately sits **outside** the
canvas: the screen is the region between the button columns.

Wine never had to know this because its window sits at the origin, so window and
screen coordinates coincide. On native the window is at `+380+243`, so:

- `_press_point()` maps a declared hit area as **window origin + declared location**:
  `onSelect` at `(356,145)` becomes `(736,388)`, with no scale and no canvas
  involvement. `(757,513)` was the previous version's attempt to place the key space
  onto the canvas: right idea for a tap, wrong space for a button;
- validation bounds the press to the **window**, not the canvas. Requiring the
  canvas was the defect that failed this press;
- the space is logged once, so the mapping is auditable: `hit-area space: window
  pixels`, then the arithmetic `screen = window origin + declared location`, the
  translated point, and a note that a bezel button legitimately sits outside the
  canvas.

`tap(x, y)` is different and unchanged: its coordinates are device screen
coordinates, so it maps through the measured canvas.

### One predicate for both ends of a menu action

Measured at `7078b94`: both scenarios got through the menu and the transition and
then failed in the **exit** guard, naming the simulator's own windows:

```text
FAILED step 4 (connection): the menu this action opened is still viewable:
  window(s) [4194318, 4194412, 4194566] after 3 Escape(s)
FAILED step 4: window(s) [4194318, 4194412, 4194720] ...
FAILED step 4: window(s) [4194318, 4194412, 4194874] ...
```

`4194318` and `4194412` are the ids the readiness snapshot recorded as permanent,
so the exclusion applied at entry but not at exit: the exit check compared against
a baseline that had already been filtered, and the filtered-out windows came back
as "not in the baseline". The third id differs in every run (`4194566`, `4194720`,
`4194874`), which rules out fixing this with an id list: one of the simulator's own
children is recreated during the session, so **identity cannot distinguish it from a
popup**.

What distinguishes them is the baseline each action takes for itself. "Opened by
this action" now means _viewable now and not in the viewable set recorded
immediately before this action sent a key* - the same predicate at entry and at
exit, which excludes the simulator's children, any recreated child and any leftover
popup by construction. The startup snapshot remains only for the log and for the
entry check when no action baseline exists yet. Both ends log symmetrically:

```text
menu baseline (before WiFi -> Connected): 16 child window(s), 3 popup(s) closed after 1 Escape(s)
menu exit: 5 child window(s), 3 in baseline, 1 opened by this action [5000001], closed after 1 Escape(s)
```

so a failure now says at a glance whether it is a real leak or a baseline mistake -
the distinction three rounds of this bug turned on.

**And the retry loop must not lose a late popup.** Measured at `e03b878`: the action
baseline was `0 viewable`, attempt 1 reported `3 viewable before, 0 newly viewable`,
and the label read then found the whole strip inked - so the tap _had_ opened the
menu, just not by the time that attempt's own check ran (a GTK popup is rasterised
on llvmpipe). The `Escape` between attempts then destroyed the evidence, and attempt
2 re-baselined on the popup. The loop therefore

- takes the action baseline **once** and compares every attempt against it,
- checks for an already-open menu **before** sending each attempt's key and credits
  the previous attempt if one is there,
- takes one final look after the poll before deciding, and only then resets with
  `Escape`,
- polls for `MENU_OPEN_TIMEOUT_S` (3 s) in 100 ms steps, and logs each attempt
  against the action baseline: `attempt 1 (tap): 16 child window(s), 3 viewable at
  action baseline, 6 viewable now, 0 newly viewable (none)`.

### The leak guard must know the simulator's own windows

Measured at `17d4fec`: the clean-state guard failed **step 0 of every scenario**.

```text
FAILED step 0 (launch): DriverError: a menu was already open at simulator start:
  window(s) [4194318, 4194412, 4194566] are viewable after 3 Escape(s)
```

Those three ids are sequential and appear before the app is pushed: they are the
GTK simulator's own auxiliary children, not popups, and `Escape` cannot close them
because they are not menus. The driver therefore snapshots the **permanent**
viewable children at readiness, before it has opened a menu, logs
`simulator windows: 3 permanent viewable child(ren) [4194318, 4194412, 4194566]
(excluded from the menu leak check)` once, and excludes them from every later
check - so a real leak next to them is still caught.

A guard that blocks every scenario is worse than the leak it was added for, and
its test is built from the measured baseline (`4 child window(s), 3 viewable,
sequential ids`), not from a synthetic empty one.

### One frame for a press, including the launch sequence

Measured at `17d4fec`, during the **launch** sequence:

```text
warning: launch retry 2 failed: the declared DOWN via nextPage at 21,336 44x69 maps to
         screen (43,370), outside the window at +380+243 446x607
```

`(43,370)` is window-relative and plainly inside a 446x607 window, but the check
compared it against the window's _screen_ rectangle. The launch sequence presses
declared hit areas **before** `_detect_screen_rect` runs, so the mapper fell back
to the device definition's own space: window coordinates. The previous revision
compared absolute against size; this one compared relative against the screen
rectangle - the same class of bug, the opposite direction.

`_prepare_press_frame()` now guarantees the frame before the mapper is asked: with
no canvas yet it derives a provisional one from `display.location` **plus the fresh
window origin**, so the mapper always produces screen coordinates and the absolute
click is right even under a WM that placed the window at `+380+243`. The validation
then compares screen against the window's screen rectangle, and prints both frames
derived once:

```text
press point: device (21,336) -> window (43,370) -> screen (423,613); window 446x607
at +380+243, canvas 260x260 at +457+378 (+77+135 in the window)
```

The test uses exactly those numbers and requires the point to be **inside**.

### A static undefined-name check, because one reached the main input path

`42ff821` died at launch in every scenario with `unexpected NameError: name
'ENV_KEY_PREFIX' is not defined` - a name used in a press-refusal message and never
imported, reachable only when that message is built, which 1036 passing tests never
did. `pyflakes` is now a pinned test dependency and
`tests/test_undefined_names.py` fails on **undefined names only** (unused imports
remain a style question the project has not made a rule). It immediately found two
older ones, both fixed here: `RUNNABLE_LANGUAGES` in the `coverage --json` path
(a latent `NameError` in a command the docs advertise) and a string annotation for
`Scenario` in `settings.py`, which now has a `TYPE_CHECKING` import.

### A NameError in a failure message is a launch-path bug

Measured at `42ff821`: every native scenario died at launch with

```text
launch retry 2: variant=declared hit areas (hold); elapsed=75.6s
unexpected NameError: name 'ENV_KEY_PREFIX' is not defined
```

The new frame code built its refusal message with a name it had not imported, and
the **declared hit areas** variant of the launch sequence is the first path that
reaches it - so mouse presses failed in every scenario, including
`smoke/launch-and-poll`, while the keyboard variants passed. 1036 passing unit
tests did not see it because no test drove `press(..., mechanism="mouse")` through
the frame helpers: a `NameError` inside a message only fires when that message is
built.

Both halves are now covered: `press(ENTER, mechanism="mouse")` is exercised with
`xdotool` mocked (the happy path issues the click) and the outside-the-window
branch is asserted to build its message. The engine also reports the origin of an
unexpected exception:

```text
unexpected NameError: name 'ENV_KEY_PREFIX' is not defined
  at /work/tests/runner/e2e/sim/native.py:1557 in _validate_press_point
  f"or {ENV_KEY_PREFIX}{key.button.value} with a keysym."
```

The engine's exception path is the only place a harness bug's origin survives when
the launch loop turns it into `errored` with no verdict, so the frame is carried
there deliberately.

### A menu action only starts from a verified clean menu state

Measured at `2e1e52e`: `connection-ble-offline` began with **three** popups left
open by the scenario that ran before it, in the same simulator process.

```text
the menu did not open, attempt 1 (tap): 16 child window(s), 3 viewable before, 0 newly viewable (none), active window 0x40000c, window manager Openbox
menu bar (top 26 row(s) of the 446x607 window): 1 label run(s) [0-446] -> Settings at not found
```

The baseline logic was right to refuse them as "newly viewable"; the _diagnosis_
was wrong. Two things follow from the same cause: `alt+s` does nothing while a
popup holds the keyboard grab, and the label read captures the popup instead of
the menu bar, which is why the strip came back as `1 label run [0-446]` (fully
inked). Nothing was wrong with the reader.

So a menu action now **enters clean** rather than assuming it:

1. Every viewable non-simulator window is closed at the start of each action,
   with bounded `Escape` presses, re-checked by map state, and the baseline is
   logged: `menu baseline (before WiFi -> Connected): 16 child window(s), 3
   viewable, all closed after 1 Escape(s)`. A popup that survives fails the
   action naming its ids, because a viewable popup covers the menu bar and takes
   the grab.
1. The same check runs at simulator start (`menu baseline (simulator start)`), so
   a leak from an earlier run in the same display is caught at the beginning
   rather than the middle of a scenario.
1. A menu this action opened and left viewable fails **this** action
   (`the menu this action opened is still viewable`), even if the app's mode
   changed. Leaks are otherwise silent until they break a later scenario, which
   is exactly what happened.
1. The label read refuses outright when a popup is viewable, instead of reading
   the popup's strip and reporting `Settings at not found`.

**Clean simulator state** therefore means, and is what a scenario is entitled to
assume: no viewable window besides the simulator's own, no stale `$HOME/Sim-root`
lock, and cleared app state (`GARMIN/APPS/DATA`, `TEMP` and `APPS/SETTINGS`).
This is the third instance of cross-scenario leakage in this project - after the
sitemap cache (#402) and the shared build cache - so the state is verified at the
start rather than trusted between scenarios.

### One coordinate frame for a press

Measured at `2e1e52e`, with openbox placing the window at `+380+243`:

```text
canvas agreed on round 2 of 4 at +77+135 in the 446x607 window
window origin +380+243; canvas re-anchored from +77+135 to +457+378 (+77+135 in the window)
```

The canvas was stored in **screen** coordinates, the mapper correctly produced a
screen point, and the bounds check compared that point against the window **size**,
so a valid press was rejected as `(757,513) outside the 446x607 window`. The
arithmetic was right; the frame was wrong.

Now:

- the canvas is kept **window-relative** (`_canvas_offset`) as well as on screen;
- `_prepare_press_frame()` runs before **every** press with geometry read
  _fresh_ (`xdotool getwindowgeometry`), re-anchors the canvas to the current
  origin and logs it, so a window manager that places or re-places the window
  cannot leave a stale offset behind;
- `_validate_press_point()` compares in the same frame as the click (the window's
  screen rectangle) and then requires the point to be inside the **canvas**,
  saying which of the two it missed. A press is never rejected "because it was
  compared to the wrong rectangle".

Wine keeps its window-relative mapper, which is why this lives as two overridable
hooks rather than in the shared press path.

### The canvas rectangle is derived, not discovered once

Measured at `a2d0523`, in one session: the detector returned `+78+139` (99.7%
ink), `+78+136` (99.9%), `+78+91` (95.9%) and `+77+237` (97.1%) for the same
screen. A 260x260 region of a mostly-dark watch face matches in several places,
and **ink density cannot tell them apart** — a blank screen is nearly all ink, so
a high fraction is a symptom, not a signal. Consequences: `connection-ble-wifi`
failed at the menu (the click lever then read `1 label run [0-446]`, a strip that
was entirely inked, i.e. the wrong crop), and `connection-ble-offline` failed at
the press with

```text
the declared ENTER via onSelect at 356,145 44x69 maps to window (757,513),
outside the 446x607 simulator window
```

The refusal was correct; the point was computed from a canvas that is not the
device's screen. So the rectangle is now **derived from agreement**: the locator
runs up to `CANVAS_DETECT_ROUNDS` times and the canvas is accepted only when two
**consecutive** captures give the same offset. A build that never agrees is
refused with every offset it saw and `E2E_NATIVE_SCREEN_RECT` named as the pin,
instead of a plausible-looking rectangle that silently mis-maps every click. The
press refusal now names the measured canvas and the log lines that report each
round, so the coordinate in the message is read as a symptom of the canvas rather
than as a device-definition problem.

### A popup is open when it _becomes viewable_, not when it is new

Measured at `a2d0523` with the WM active, `connection-ble-wifi`:

```text
the menu did not open, attempt 1 (tap): 16 child window(s), 0 new (none),
                                        viewable new: none, active window 0x60000c, window manager Openbox
```

Sixteen child windows and nothing "new": the simulator **reuses** its popups, so a
window that already existed before the action is exactly as open as a newly
created one. The guard's baseline is therefore the set of windows that are
**viewable now**, and "open" means "not viewable before, viewable now" — a map
state transition on identity rather than an identity difference. The bug made the
verdict depend on how many menus the session had already driven, which is why one
scenario passed while the other failed minutes apart.

### A menu action is only sent into a menu that is open

Measured on the VM at `bd3af54`, on both transition scenarios: the `alt+s`
accelerator that opens `Settings` **sometimes does nothing**, and the driver then
sent `Down Down Down Right ...` into the app window and waited 120 s for a
`E2E:CONNECTION` that had never been requested — a failure message that blamed
the app's connection mode for a menu that never opened.

```text
connection menu: Settings -> Connection Type -> WiFi -> Connected <- alt+s …; popup window(s) none
connection menu: Settings -> Connection Type -> BLE  -> Not Connected <- alt+s …; popup window(s) none
FAILED step 4 (connection): no new E2E:CONNECTION;mode=WIFI within 120s
```

The same log also showed that the **second** selection of every pair reported
`popup window(s) none` in every run, pass or fail: the return leg was never
driven by the menu, and the scenarios passed that step only because the app
reported the starting mode anyway.

So each selection is now evidence-gated:

1. Close any popup that is still **viewable** before starting (`Escape`, bounded,
   re-checked by map state).
1. Focus the window and send the accelerator, retrying up to
   `MENU_OPEN_ATTEMPTS` times with the two measured variants — a single tap, and
   `Alt` held around the letter — until a **new viewable** window appears within
   `MENU_OPEN_TIMEOUT_S`.
1. Send the arrows only once that has been observed, then close and re-check.
1. Exhausting the retries raises `the simulator's menu did not open after 3
   attempt(s), so no arrow was sent`, with each attempt's window list, the
   viewable set and the reported X focus.

Each selection is logged as `menu opened by <variant> on attempt <n>: viewable
window(s) [...]`, so a run states for every leg whether the menu was actually
driven. That distinction is what makes the coverage claim honest: a green run
counts for a direction only when the log shows its selection opening, which the
`communication.transitions.*` entries record per direction.

**The activation key is `KP_Enter`, not `Return`.** At `2ad8b9b` the menu's
`Return` activated the GTK item _and_ reached the app as a device SELECT: a
command scenario that had only driven the menu printed
`E2E:INPUT;button=select`, `SELECT;kind=Switch;result=command` and
`COMMAND;result=success;code=200` while the connection switch was still being
driven, so the focused control fired before the scenario pressed anything.
`KP_Enter` activates the same GTK menu item and the measured input table records
no device action for it ("Input: the sequence that was missing" below). After the
change, `connection-ble-wifi` produced both transitions with **0** `INPUT` and 0
`SELECT` lines; the command scenario fires only on its own press.

Without a window manager, GTK reaches the menu bar only when the simulator holds
the X input focus, which is the likely cause of the intermittent accelerator. Two
levers were considered and neither is adopted here, because neither was measured:
a minimal window manager (`openbox`; `matchbox` is recorded as breaking the
display rectangle) to make one window active, and `xdotool windowactivate`, which
needs a window manager and is therefore unavailable. If the retries keep firing
on the VM, measuring `openbox` is the next step — and the retries stay as the
guard either way.

### Input after the simulator's own menu

Measured on the VM at `2b91ae0`: after the connection menu had been used, a press
placed at the declared hit area (pointer verified, `settled=True`) produced **no
pixel change and no app event**, twice, while the same press worked before the
menu. That symptom has three causes, and the driver must not guess between them:

1. **A menu window above the click point.** The button event goes to the popup
   instead of the simulator. Every window that appeared during the menu action is
   therefore checked for its **map state** (`xwininfo -id <id> -stats`), and only
   `IsViewable` counts as open: a closed GTK popup stays a child of the root
   until it is destroyed, so a root-child listing reports it long after it can no
   longer take a click. That distinction matters — an earlier version of this
   check judged by the listing and refused every run with the same seven popups
   that a passing run had just recorded as normal. A viewable leftover is closed
   with a bounded series of `Escape` presses and re-checked; one that survives
   fails the step naming the ids and their map state.
1. **The app not taking input** — a paused app answers nothing, and
   `AppLifecycle.isActive()` gates its toasts the same way. This is _not_
   pre-checked with a canary: a one-row menu legitimately produces no
   `FOCUS`/`SELECT` on `DOWN`, which is exactly what the `garmin_offline` fixture
   has, so a "DOWN must emit an event" gate would fail correct runs. The
   scenario's own measured press answers it instead: `expect: input` fails on a
   press that produced no app event, and the failure now appends the driver's
   `input_diagnostics()` — every viewable window besides the simulator plus the
   focused window — so the two causes are distinguishable from that one message.
1. **The press arrived on a system screen.** `ActionMenu` and `SystemSyncView`
   are drawn outside the app's `ViewStack` and report no `E2E:INPUT`, so a
   delivered press there produces exactly the same "no app event" as a lost key.
   The press failure therefore prints the app's newest `E2E:VIEW` when it is one
   of those. Measured at #458, this was the whole answer: see "A menu key is also
   a device key" below.

Focus is re-established after the menu, and a mismatch is recorded rather than
failed, because `press()` re-focuses the window immediately before every key or
click; failing on a transient mismatch would only add false negatives.

**A menu key is also a device key.** The simulator maps X keys to device buttons
as well as to GTK, so the plan's keys are not private to the menu. Measured on
2026-12-19 at `2cacfed` with the pre-#457 plan, whose activation key was
`Return` (this build's SELECT): `extended/connection-wifi-offline-command` failed
5/5 on a freshly restarted container, and the app's own trace showed why.
Every menu action delivered `E2E:INPUT;button=select` and
`E2E:SELECT;kind=Switch;result=command` while the menu was being driven, so the
app ran its focused control (twice per `connection` step). The command sent in
the `wifi-unavailable` preparation state failed
(`E2E:COMMAND;result=error;code=-104`) and left the app on
`E2E:VIEW;category=sync;view=SystemSyncView`. The scenario's next ENTER was then
delivered to that system screen, which reports no `E2E:INPUT`, and the step
failed with "the app reported no input from 2 presses", `screen=0px`, while the
app was painted and focused. **The key was never lost.** The failure capture
differs from the Wi-Fi homepage by 10,838 px - it is the sync screen - and the
app's newest `VIEW`, not its newest `FOCUS`, is the field that says so.

`KP_Enter` is not mapped to a device button (#457), and with it the post-menu
press is delivered: **17 of 17** `expect: input` presses after a driven menu
passed - six `extended/probe-post-menu-press` runs and eleven
`connection-wifi-offline-command` runs, all in **one** X session with no container
restart. So the "cumulative menu actions" reading did not explain that
scenario's failures; the leak did.

**A long-lived X session still degrades, and that is a second, separate
condition.** On 2026-12-19, after about twenty menu-heavy runs in one four-hour
session, the first press of the **smoke** scenarios stopped producing app events:
`no input from 2 presses`, `screen=0px`, the app on `HomepageMenu` and focused on
the simulator. Four of the first five scenarios of a `run --all` failed that way
with **no menu involved**. `docker restart openhab-garmin-e2e-runner-1` restored
delivery, and the same four smoke scenarios then passed **4/4** on the fresh
session. It follows the session rather than the scenario, and the menu-leak guard
cannot see it.

**What was instrumented, and what it measured (#461).** A read-only X observer
was run alongside the scenarios for the whole session. It sampled, every few
seconds, the window tree (mapped, unmapped and override-redirect), the Xvfb
process (own fds, RSS, threads), the container cgroup memory and OOM state, the
process table (simulators, `monkeydo`, zombies), `XGetInputFocus` and
`_NET_ACTIVE_WINDOW`, `XQueryKeymap` (held keys), the full core keymap and the
modifier map, a pointer button mask, and whether a core keyboard grab could be
taken. It also selected key events on every window, and a second observer logged
XInput2 raw key events, which are delivered regardless of grabs.

- **120 menu actions in one simulator process** (30 Wi-Fi ↔ BLE cycles, a
  measured `expect: input` press after each): every press was delivered. One
  first attempt was lost and the driver's existing single retry delivered it;
  that is the #446 first-key drop, not this condition.
- **156 menu actions across 13 fresh simulator processes** on the same display
  (13 × three cycles, the shape of a menu-heavy session): all 13 runs passed, in
  a session already more than two hours old and carrying about 300 cumulative
  menu actions.
- **No resource grew monotonically.** The window tree stayed at 19 windows idle
  and 116 with the app (the menu popups are created once and reused); Xvfb kept
  11–13 fds and 40–59 MB RSS; the container stayed around 400 MB of the 3.9 GB
  VM with 1.7 GB available and no OOM line in the kernel log; the keymap and
  modifier-map hashes never changed; `XQueryKeymap` showed only the transient
  held keys of the action being driven, never a stuck modifier; a core keyboard
  grab was free whenever it was sampled outside an action.
- **The keys reach the X server.** Raw XI2 events recorded every key, including
  the XTEST synthetic ones. Ordinary clients cannot see keys while the simulator
  holds the keyboard grab it takes when focused, which is expected and is why a
  second client is not evidence either way.

So no leak of windows, clients, fds, memory or keymap was found, and this
observer did not reproduce the degradation by menu volume, simulator launches or
age inside those limits. The trigger remains unidentified session state; a
container restart is measured to clear it. It is tracked in #461, not hidden
behind a retry.

**Preventive reset, between scenarios.** `e2e run` counts menu actions and
simulator launches in a state file keyed to the pid and start time of the Xvfb
serving `DISPLAY`, so a day of repeated runs in one container is measured as one
session. Before each scenario it compares those counters and the X server's age
with `E2E_SESSION_MENU_LIMIT` (default 60) and `E2E_SESSION_MINUTE_LIMIT`
(default 45; `E2E_SESSION_RESET=0` disables both). When a proxy fires, it stops
stray simulator processes, openbox and Xvfb, starts Xvfb and openbox again with
the argv they were running with, waits for the display and the window manager,
sweats the counters and continues with the next scenario. A campaign therefore
crosses a two-hour boundary without ever interrupting a running scenario.

The defaults sit below every measured failure point (about 150 menu actions,
about 100 minutes, about 58 scenarios in the 2026-12-20 campaign) and above a
clean `run --all`, which drives about 18 menu actions: a clean campaign resets
only on the age proxy, twice in about two hours, for a few seconds each.

The reset is a **prevention**, never a retry. `expect: input` is unchanged, a
lost press still fails, and no sleep was added. The campaign summary always says
whether a reset happened and where: `maintenance:` lines on the console,
`## Session maintenance` in `summary.md`, and a `maintenance` block (events plus
final counters) in `report.json`. A reset that cannot complete stops the run with
a configuration error instead of leaving the next press to be misread as an app
defect.

A press failure with that signature - no app event, `screen=0px`, the newest view
a normal sitemap view, and the driver reporting that X has the simulator focused -
still names #461 in its message, so the campaign summary cannot read as an app
regression. It stays a **failure**.

**Operational rule.** Start a campaign from a freshly restarted
`openhab-garmin-e2e-runner-1`, so the counters and the session start together and
the first reset is a real 45 minutes in. If unrelated presses still fail with
this signature, restart the runner and re-run the four `smoke/*` press scenarios
before investigating the app; a fresh session is the discriminator. The campaign
procedure records the same rule (tests/docs/scenarios.md, "Start a full campaign
from a restarted runner").

To keep the menu side honest, `_drive_menu` **refuses** an action that reaches
the app: it counts `INPUT`/`SELECT` from the moment the action starts and fails
with "the menu action ... reached the app as device input" plus the plan that was
sent. Re-patched to `Return` on the VM, the command scenario now fails at the
connection step itself (`INPUT x1, SELECT x1`) instead of later at a press, and
the `KP_Enter` plan records `no app input during the action` on every action. A
press failure also names a system view when the app's newest `VIEW` is one,
because that is the difference between "the key never arrived" and "the key
arrived somewhere else".

On this build a plain XTEST **key tap** is not delivered to the window at all —
only a held `keydown`/`keyup` reaches the app — so `native` sets
`keyboard_hold = True` and every key it sends is held. Wine taps as before.

### The native driver gate on the VM

The driver is written and unit-tested on a workstation without Linux; the VM
runs are the verdict. At `a11848e` the contract passed `interface`, `prepare`,
`start`, `wait_ready`, **`app-entry`**, `screenshot`, `events` and `stop` — the
app runs on native for the first time, in a 446x700 window. The remaining
failures exposed five bugs, all fixed since:

1. **The pointer guard was Wine-shaped.** It assumed the pointer resolves to a
   window with a client pid, which is true for Wine's several windows per
   process. A native GTK top-level is one window with no input child, so
   `xdotool getmouselocation` reported window 0 under a pointer that was inside
   it, and every mouse press and tap was refused. For `native` the guard now
   falls back to the window rectangle when the reported window is 0 or the root
   and the point is inside; a point outside still fails, so the blind click the
   guard prevents cannot come back.
1. **The app-data clear missed the cache.** The native simulator keeps its tree
   at `$TMPDIR/com.garmin.connectiq` (on the VM `/tmp/com.garmin.connectiq`),
   not below `$HOME`, so `APPS/DATA` was never cleared and a relaunched app kept
   reporting `unchanged`. `_app_data_dirs` is now rooted at the measured
   location (with `$HOME/.Garmin/ConnectIQ` still searched), and the log names
   every path it removes.
1. **Every native screenshot was pure black.** `import -window <id>` returns one
   colour for the GTK window (measured: 1 colour against 203 in a root capture),
   so every `screen=0px` effect and every golden compared a black rectangle.
   `screenshot()` now captures the root and crops the window out, and refuses a
   single-colour capture instead of passing it.
1. **The declared device rectangle was wrong for native.** `display.location`
   is art space; the canvas is elsewhere, so taps and hit areas were mapped to
   window background. The canvas is now **measured** from the capture (the
   screen-sized region with the most non-background pixels), its size is
   asserted against the device's declared screen, and `E2E_NATIVE_SCREEN_RECT`
   is the pin when the detector cannot read a build.
1. **The launch only worked on its third variant.** Plain XTEST key taps did
   nothing and only the keydown/keyup hold opened the app, so native tries the
   hold first.
1. **A stale `Language` could leak.** The ini is now read back after writing:
   `eng` must have no `Language` key and a requested code must have its index,
   or the start fails instead of running in a previous run's language.

Remaining gate, in order:

1. `contract-test --driver native`: `input-delivery`, `press-effect`,
   `press-sequence`, `app-data-reset`, `tap` and the mouse `press[...]` cases
   must pass. `press[START]`, `press[UP]` and `press[DOWN]` report
   `effect=none` because the app is already on `HomepageMenu` and a one-page
   menu does not move; that skip is honest and expected.
1. One full scenario (`smoke/launch-and-poll`) and one golden capture at
   446x700, then the other two goldens, to prove the pipeline end to end.
1. The menu plan: `extended/connection-ble-wifi` must show a new
   `E2E:CONNECTION;mode=WIFI` and later `mode=BLE`. If the mnemonic/arrow plan
   does not activate the item, the popup check and the failure message name the
   step, and Wine stays the driver for this capability with that evidence
   recorded here.
1. `extended/connection-ble-offline`: the offline command refusal and toast.

The two `fenix7` goldens were **re-captured on the native build** (`446×607`) and
independently reviewed against the live trace; they are the current baselines:

- `tests/goldens/fenix7/homepage.png` — native capture
- `tests/goldens/fenix7/unsupported-widget-error.png` — native capture

The third is still a Wine capture and **not** a native baseline:

- `tests/goldens/edge1060/homepage.png` — Wine, `675×1024`. Re-capturing it needs a
  native `edge1060` launch, and that currently ends before the app is reached (no
  `E2E:CONNECTION`, no request, 243 s), so the device is a recorded gap rather than
  a verified capture.

A golden is a **new baseline**, never an overwrite to make a run pass: say which
driver produced it in the review notes, and compare rather than re-capture when a
run fails for a behaviour reason.

### Two traps when driving either simulator

- **The device canvas is not at `display.location`, and its scale differs per
  build.** The #402 spike measured the 260×260 screen drawn at 309×309 at
  `(53,147)` in a 446×607 native window; the current native build is also
  446×607 and the declared rectangle lands on window background, so the canvas is
  **measured** at every native start (see "The native driver does") and its size
  must equal the device's declared screen. Wine maps `display.location` 1:1 in
  its 409×600 window and `E2E_WINE_SCREEN_RECT` pins a different rectangle for
  input; native uses `E2E_NATIVE_SCREEN_RECT` for the same purpose. A golden is
  the whole window, so no rectangle is used to cut one.
- **Under Wine the device window only exists after the push.** `simulator.exe`
  starts with just the 342×666 control window; the device window appears when
  `monkeydo` pushes the app. Searching for it before the push returns nothing,
  and keys sent to the control window do nothing.

### The font pack was the whole cause

The native simulator opens `$HOME/.Garmin/ConnectIQ/Fonts/` before every draw
(traced with `strace -e trace=openat,stat,access`):

```text
openat(AT_FDCWD, "/root/.Garmin/ConnectIQ/Fonts/", O_RDONLY) = 7
```

The open succeeds, and with that directory empty the device faces cannot be
resolved: the app crashed with `Invalid Font Specified` and the screen stayed on
the watch face. Garmin's own `samples/TrueTypeFonts` failed identically, and
installing `fonts-roboto` did not help, because the runtime resolves device font
_filenames_ through its own FNT/FreeType path (`FNT_intf.cpp`,
`FT_Get_WinFNT_Header` are in the binary), not fontconfig families. The SDK
archive ships no device fonts at all: `find <sdk> \( -iname '*.fnt' -o -iname
'*.ttf' \)` returns 8 files, all assets of `samples/Analog`.

Copying the pack from a working Windows installation
(`%APPDATA%\Garmin\ConnectIQ\Fonts`, 2,756 entries: 1,332 `.cft` compiled faces,
46 `.ttf`, 1,378 `.md5`) into `$HOME/.Garmin/ConnectIQ/Fonts` changed everything.
Measured on both hosts with the same debug PRG, the same `monkeydo` push and the
same `Down`, `Down`, `Return` sequence:

| Host | Sitemap | Text on screen | `Invalid Font Specified` | `ErrorView` |
| --- | --- | --- | --- | --- |
| native `linux/bin/simulator` | `SITEMAP;success;code=200;bytes=29680`, `HomepageMenu` | **yes**: OCR of the screen crop reads "My Home / Text / Default / Point and Slider" | no | draws "Request failed" |
| `simulator.exe` under Wine | same response, same view | **yes**, identical OCR | no | draws "Request failed" |

`compare -metric AE` between the native and the Wine screen crops is **0** for
both the sitemap and the error view (`RMSE 0 (0)`): one rasteriser, no Wine
artefact. The two simulators are interchangeable for rendering.

### The font pack is a harness requirement

Because the app crashes on its first draw without the pack, the harness treats it
like the SDK mount: licensed assets that are mounted or copied, never committed
and never baked into an image.

- `python -m e2e link-fonts` copies the pack into
  `$HOME/.Garmin/ConnectIQ/Fonts` and links that directory into the Wine
  prefix's `ConnectIQ/Fonts`. The home copy is real files on purpose: the Wine
  simulator did not follow a symlink chain into the read-only mount and still
  raised `Invalid Font Specified`.
- `python -m e2e sdk-check` fails — and `entrypoint.sh` therefore refuses to
  start the runner — when the directory is missing, empty, or holds no `.cft` or
  `.ttf` file. The message names the directory, says the SDK archive does not
  ship the fonts, and names `%APPDATA%\Garmin\ConnectIQ\Fonts` as the source.
- `preflight` reports it as `sdk.fonts` in the `sdk` group, so CI's
  `--skip docker,sdk,ports` skips it with the rest of the SDK.
- `run --update-goldens` refuses without the pack and names the directory. With
  the pack present the capability is available to **every** driver, because the
  gate is the assets, not the driver name.

Compose mounts the pack read-only at `/opt/ciq-fonts` from
`CIQ_FONTS_HOST_PATH` (see `tests/compose/.env.example`).

### Verdict and cost

The native driver is the CLI default. Wine is the second driver, restored by the
move to 24.04 with SDK 9.3.1, so a native failure can be checked on an
independent simulator build. The image cost is paid rather than deferred: the
base is `ubuntu:24.04`, which carries the `webkit2gtk-4.1`/`libsoup-3.0` stack
for `native` and Wine 9.0 for `wine` in one image. Dropping Wine would remove the
`i386` architecture and `wine/wine32:i386/wine64` - roughly the bulk of the
2.8 GB image - but there would then be no second simulator to cross-check
against. `monkeyc`, the unit tests, the fixtures and the compose pins do not
depend on either driver's packages.

What did change for the visual tier: goldens can be captured from either host,
so "goldens must come from Windows" is retired — but the three committed goldens
were captured on Wine and must be re-captured on native and reviewed before a
native run can claim them (see "The native driver gate on the VM").

## Stopping the simulator

`pkill -f <pattern>` inside a `docker exec` also matches the exec's own command
line, so `docker exec runner pkill -f simulator.exe` kills the `exec` itself
before it can report anything. This cost two commands on the guest. A driver
that has to stop the simulator must use a PID it obtained explicitly - the
window PID from `xdotool getwindowpid`, or a recorded child PID - or
`pkill -x wine`, which matches the process name only.

`WineSimulatorDriver.stop()` follows that rule: it keeps the `Popen` handles of
`simulator.exe` and `monkeydo`, terminates those PIDs (TERM, then KILL after a
timeout) and never calls `pkill`. It leaves `wineserver` and the X display
running so the next `start` does not pay for prefix initialisation again.

## What is not verified in this change

The driver was written and reviewed without Wine, a display or the SDK. The
proof is a driver run on the guest, which the operator performs. Since `658f500`
the guest has confirmed the language path end to end (`deu` provisioned through
index 7) and the input limitation below.

1. Build the debug PRG with the contract's fixture:
   `python -m e2e build --device fenix6pro --settings default` (it prints the
   PRG path and the compiled properties). `--settings` is what compiles the
   app's property defaults in, and the build fails if `monkeyc`'s settings JSON
   does not echo them.
1. Run `python -m e2e contract-test --driver wine --prg <built.prg>` inside the
   runner container. It may take several minutes: the driver settles ~50 s, then
   retries the launch sequence for up to 3 minutes until `E2E:CONNECTION`
   appears. Every case should pass; if `app-entry` fails, the `launch retry …`
   lines say how many retries ran, with which variant, and what the view and
   connection state were each time.
1. Run `python -m e2e run smoke/launch-and-poll --driver wine` (or `--prg
   <built.prg>`; the run command builds per scenario, with that scenario's
   fixture) and confirm the request assertions are evaluated, not skipped.
1. Open `logs/driver.log` and `logs/CIQ_LOG.YML`: the first should show the
   `simulator.ini` keys (`Language=7` for `deu`, `Language` removed for `eng`,
   `UseHttpsRequirements=0`), the transport, `app properties come from the
   build`, the launch attempts, the device title and the window geometry; the
   second is the evidence when anything crashed. `logs/ciq-log-errors.txt` lists
   the classified errors.
1. Run one language scenario (`extended/localisation-sitemap`): all six
   languages should execute (no `skipped` runs) and each should confirm its
   reported language. Run one mode scenario (`extended/wifi-mode`) to confirm
   the mode verification path.
1. Confirm the sitemap loads. With the settle in place the same BLE/plain-HTTP
   stack succeeds (`SITEMAP;result=success;code=200`); `--mode` selects what a
   scenario exercises, not a workaround. If a run reports `-1001`, read the
   launch log first — it says whether the screen was stable before the keys — and
   only then the ordered measurements in "`-1001` on a healthy 200".
1. If taps miss on a device, compare a screenshot with `display.location` in
   the device's `simulator.json` and pin `E2E_WINE_SCREEN_RECT` for the next run.
   The `wait_ready` window-fit check already refuses a window that cannot contain
   the declared rectangle.

### The native driver and the connection transition

**The window manager is required, and measured.** On the VM at `a2d0523`, with
openbox active, both legs of `connection-ble-offline` opened on the first tap
attempt (`menu opened by tap on attempt 1: viewable window(s) [4205406]`) and the
transition was observed; minutes earlier without a WM the same scenario failed
all three attempts with no new window. `connection-ble-wifi` then passed twice at
`2e1e52e`, and both scenarios reached the menu and the transition at `7078b94`.
The click lever exists as the fallback and was not needed. What remains open is the
guard bookkeeping those runs exposed - reused popups, a moving canvas, leftover
popups between scenarios, a mixed coordinate frame, and permanent windows mistaken
for menus at both ends of an action - all fixed since, and the exit predicate is the
last of them.

These were written and unit-tested without a Linux host; the gate below was
executed on the VM and the five transition scenarios are its record. They are the
gate before `native` replaces `wine`, in this order:

1. `python -m e2e contract-test --driver native --prg <prg>` — every case must
   pass. `prepare` prints the executable it chose (a copy when the SDK mount is
   not executable), the `Sim-root` sweep and the device definition.
1. `python -m e2e run smoke/launch-and-poll --driver native` — launch, press and
   screenshot on one scenario.
1. Re-capture one golden (`fenix7/homepage.png`) on native with
   `run smoke/launch-and-poll --driver native --update-goldens`, review it, and
   repeat for the other two. The current files were captured on Wine; do not
   overwrite them to make a run pass.
1. `python -m e2e run extended/connection-ble-wifi --driver native`. The pass
   condition is a **new** `E2E:CONNECTION;mode=WIFI` and later `mode=BLE`. If the
   mnemonic/arrow plan does not open or activate the item, the step fails with
   the keys and popup ids it saw; record that here and keep Wine for this
   capability rather than weakening the assertion.
1. `extended/connection-ble-offline`: watch for the offline
   `SELECT;result=offline`, `ERROR;id=offline-command` and `TOAST;id=UI:03`
   triple and for polling that resumes after the switch.
1. `extended/connection-wifi-ble` and `extended/connection-offline-ble`: each
   must print a new `mode=BLE`, then receive a sitemap request and build
   `HomepageMenu`; the offline start must replace its `S:OFFLINE` view.
1. `extended/connection-wifi-offline-command`: the command must fail with
   `COMMAND;result=error;code=-104`, and the app must print `mode=OFFLINE` only
   after the system sync screen is dismissed (see "Wi-Fi to offline: the failed
   command path and its pre-transition blocker"). **Not in the tree:** it was
   removed at 0/5, which the menu-key leak in #458 explains, but restoring it
   after that fix still passed only 2/5 because the app's `OFFLINE` depends on a
   user cancel that only counts while the failed sync is still active (measured
   below). The app-side path and the YAML are recorded in #458.

`python -m e2e run --all --dry-run` covers the wiring of all five without a
simulator; it reports the switch as skipped, never passed.

### Wi-Fi to offline: the failed command path and its pre-transition blocker

An earlier revision of this file treated Wi-Fi → offline as non-deterministic: a
bare menu switch from `WIFI_CONNECTED` passed at `d8b9490` and failed at
`f7217d2` on unchanged code, because `tryWifiConnectionAndTriggerNextRequest()`
tests `hasWifiCapability()` before its state check and whether a tick arrives was
not under the harness's control. Two measurements at `2ad8b9b` (2026-12-18)
refine that:

- A **bare** switch to `offline` (Wi-Fi _Not Initialized_) did transition on a
  tick — the connection step took 14.3 s including the menu action, and the
  scenario before it had left a live poll timer. That is reachable, not
  guaranteed, and it is not the claim any scenario makes.
- The app's documented path is the interesting one: a command sent from
  `WIFI_CONNECTED` is deferred to a Wi-Fi sync; the sync fails, and its stop asks
  for a Wi-Fi check. To make the command the _cause_, the removed scenario put
  the simulator into `wifi-unavailable` (Wi-Fi **Not Connected**, BLE Not
  Connected): the capability stayed true, so the app stayed in
  `WIFI_CONNECTED` and the quiet window proved it, and only the failed sync
  could request the check.

Measured: after the action-menu selection the app printed
`E2E:COMMAND;result=error;code=-104` and
`E2E:VIEW;category=sync;view=SystemSyncView`. It did **not** print `OFFLINE`
while that screen was up: on the simulator `onStopSync` is the API's "user
cancels the sync" callback, not something `notifySyncComplete(error)` triggers by
itself. Dismissing the sync screen with `BACK` — the user's action — fired
`onStopSync`, set `_wifiCheckRequest`, and the post-sync request took the check
branch: `E2E:CONNECTION;mode=OFFLINE` followed, with zero requests reaching the
shim.

So the app's contract ("a manually triggered command sent via Wi-Fi fails =>
state transitions to OFFLINE") holds on this simulator build only after the user
dismisses the failed-sync screen. That is the API's per-device `onStopSync`
behaviour that `BaseSyncDelegate` itself documents, not an app defect, and the
removed scenario drove the dismissal rather than hiding the dependency.

**It is not automatic:** the failed command leaves the system sync screen up and
no `onStopSync` fires; the user's `BACK` is the measured trigger. The coverage
note for `communication.transitions.wifi-to-offline` records the same
dependency.

| Transition | Status | Evidence |
| --- | --- | --- |
| BLE → Wi-Fi | **proven** | `connection-ble-wifi`: new `E2E:CONNECTION;mode=WIFI`, menu popups observed |
| BLE → offline | **proven** | `connection-ble-offline`: new `E2E:CONNECTION;mode=OFFLINE`, menu popups observed |
| Wi-Fi → BLE | **proven** | `connection-wifi-ble`: new `mode=BLE`, resumed request and `HomepageMenu` |
| offline → BLE | **proven** | `connection-offline-ble`: new `mode=BLE`, resumed request and `HomepageMenu` replacing `S:OFFLINE` |
| Wi-Fi → offline | **observed; scenario not restored; waived** | `COMMAND;result=error;code=-104`, sync screen up, `BACK` dismisses it, then `mode=OFFLINE`; not deterministic because a `BACK` that arrives after the sync has ended does not call `onStopSync` (2/4 and 2/5 measured). The post-menu press itself is delivered with `KP_Enter` (#458) |

The non-determinism above is still true of a **bare** switch, which is why no
scenario asserts one; `communication.transitions.wifi-to-offline` is the command
path only.

Measured on 2026-12-19 at `2cacfed`, with the menu-key leak of #458 fixed
(`KP_Enter`) and the restored YAML run from a freshly restarted runner
container: the post-menu press is delivered every time (**17/17** across every
run that reached it), and the transition itself passed **2/4**. Every failure was
the `CONNECTION;mode=OFFLINE` wait after the `-104`; in a re-used X session the
same YAML passed 2/5. At each failure the app was back on the Wi-Fi homepage (the
capture matched the homepage within a clock tick) and printed no `CONNECTION`
line for the full 120 s.

That is the app's own dependency, not an input failure: `onStopSync()` is the only
thing that sets `_wifiCheckRequest`, and it did not run. The simulator calls it
only when the user cancels an **active** sync; `notifySyncComplete(error)` does
not call it, and at each failure the sync screen had cleared by itself without
the callback ever firing, so the `BACK` neither dismissed nor cancelled anything.
Variants that pressed `BACK` as soon as the sync screen appeared (1/4) and that
waited for the sync view before the `-104` (1/3, stopped early) were no better, so
the order of the two waits is not the cause, and no driver retry can make the
cancel land inside a window the platform closes.

`communication.transitions.wifi-to-offline` therefore stays **waived** with these
numbers. What #458 corrected is the reason: the post-menu press is not lost. The
app was either on the system sync screen its own spurious command had opened (the
old `Return` menu key) or the sync had ended without the cancel that requests the
check. Making the sync last longer would change the failure code away from
`-104`, and the app is out of scope for a harness change.

Two related facts, so they are not re-derived:

- **A `COMMAND;result=success` while the app reports offline is possible.** The
  simulator's Wi-Fi state does not change the host network, so a command the app
  decides to send is still served. The connection state is the assertion
  surface; a successful command is not evidence that the app was online. The
  converse ordering was also measured: a press that lands during a state change
  can execute a command before the app's next report.

## Fallback if Wine cannot drive the simulator menus

The connection-mode capability is implemented on the **native** driver, not on
Wine: under Wine the popups are in-window and the item cannot be selected
deterministically (see "The menu bar is real, and where its popups are drawn
decides the driver"). If the native menu plan turns out not to activate the item
on the VM, the fallback is the one from #140: restart-based mode transitions with
reduced coverage. `start()` already takes the mode per launch, so a scenario can
re-launch into another mode without a scenario-format change — but that proves
start-up mode, and the transition scenarios must then be reported skipped with
that reason rather than made green.
