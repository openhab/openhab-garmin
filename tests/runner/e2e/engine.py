"""Scenario execution engine.

Wires the pieces together: prepare openHAB and the shim, instantiate a
simulator driver, run the steps, and collect a :class:`ScenarioResult`.

Failure policy:

- an assertion that does not hold fails the scenario immediately, so the
  artifacts show the state at the point of failure instead of a cascade;
- an infrastructure error (openHAB unreachable, shim unavailable, driver not
  implemented) is reported as a failed step with the underlying message, never
  as a pass;
- steps that cannot be evaluated in the current mode (dry run without events or
  screenshots) are reported as **skipped** and counted in the report. They are
  never silently treated as successful.

The engine never talks to openHAB through the shim for setup: seeding items
directly keeps the shim trace a record of what the *app* did, which is what the
assertions are about.
"""

from __future__ import annotations

import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Tuple

from . import assertions
from . import fixtures as fixtures_module
from .assertions import AssertionFailure, DEFAULT_STABLE_DIFF_RATIO
from .config import ConfigError, Device
from .openhab import OpenHabClient, OpenHabError
from .reporting import ERRORED, FAILED, PASSED, SKIPPED, ScenarioResult, StepResult
from .scenarios import CONNECTION_PREPARATION_MODES, Scenario, Step
from .settings import AppSettings, load_settings, scenario_settings
from .shim import ShimClient, ShimError, ShimRequest
from .sim import Button, CONNECTION_TRACE_MODES, DriverError, SimulatorDriver, create_driver
from .sdk import SdkError, SdkLayout, require_fonts
from .trace import EventMatch, TraceEvent, TraceLog, parse_lines

Log = Callable[[str], None]

#: How long a press waits for the view on screen to report ``E2E:FOCUS`` before
#: the step fails. Measured at `c6f9fe1`: the platform reports ``E2E:VIEW`` for
#: HomepageMenu before ``E2E:FOCUS``, and a press issued in between was consumed
#: while the menu was still being built (`press ENTER ... no input from 2
#: presses`, twice). A view that reports neither provenance of focus is a defect
#: the step must name, not press past.
FOCUS_GATE_TIMEOUT_S = 10.0
FOCUS_GATE_INTERVAL_S = 0.1

#: Views the platform draws outside the app's own ``ViewStack``. They report
#: ``E2E:VIEW`` but no ``E2E:FOCUS``, and a press on one produces no
#: ``E2E:INPUT``, so they must be named explicitly in a press failure: measured
#: at #458, the app was showing ``sync/SystemSyncView`` when its post-menu press
#: "produced no input", and the failure was read for two sessions as a key that
#: never reached the simulator.
SYSTEM_VIEWS: Tuple[str, ...] = ("ActionMenu", "SystemSyncView")


@dataclass
class _Context:
    """Mutable state shared by the steps of one scenario."""

    scenario: Scenario
    device: Device
    driver: SimulatorDriver
    openhab: OpenHabClient
    shim: ShimClient
    settings: AppSettings
    workdir: Path
    goldens_dir: Path
    dry_run: bool
    update_goldens: bool
    skip_events: bool
    deadline: float
    log: Log
    screenshots: Dict[str, Path] = field(default_factory=dict)
    requests: List[ShimRequest] = field(default_factory=list)
    trace: Optional[TraceLog] = None

    def remaining(self) -> float:
        return max(0.1, self.deadline - time.monotonic())


def _handler_name(action: str) -> str:
    return "_do_" + action


class ScenarioRunner:
    """Execute one scenario."""

    def __init__(
        self,
        scenario: Scenario,
        device: Device,
        *,
        openhab_url: str,
        shim_url: str,
        artifacts_dir: Path,
        goldens_dir: Optional[Path] = None,
        driver_name: str = "null",
        dry_run: bool = False,
        update_goldens: bool = False,
        skip_events: bool = False,
        sdk_layout: Optional[SdkLayout] = None,
        prg: Optional[Path] = None,
        log: Optional[Log] = None,
    ) -> None:
        self.scenario = scenario
        self.device = device
        self.openhab = OpenHabClient(openhab_url)
        self.shim = ShimClient(shim_url)
        self.artifacts_dir = Path(artifacts_dir)
        self.goldens_dir = Path(goldens_dir) if goldens_dir else self.artifacts_dir.parent / "goldens"
        self.driver_name = "null" if dry_run else driver_name
        self.dry_run = dry_run
        self.update_goldens = update_goldens
        self.skip_events = skip_events
        self.sdk_layout = sdk_layout
        self.prg = prg
        self.log = log or (lambda message: None)

    # -- public -----------------------------------------------------------
    def run(self) -> ScenarioResult:
        scenario = self.scenario
        started = time.monotonic()
        workdir = self.artifacts_dir / scenario.suite / scenario.name
        workdir.mkdir(parents=True, exist_ok=True)

        result = ScenarioResult(
            scenario_id=scenario.scenario_id,
            name=scenario.name,
            suite=scenario.suite,
            tier=scenario.tier,
            device=self.device.id,
            mode=scenario.mode,
            fixture=scenario.fixture,
            profile=scenario.openhab.profile,
            language=scenario.language,
            source=str(scenario.source),
            status=ERRORED,
            dry_run=self.dry_run,
            artifacts_dir=str(workdir),
        )

        driver: Optional[SimulatorDriver] = None
        context: Optional[_Context] = None
        try:
            driver = create_driver(
                self.driver_name,
                layout=self.sdk_layout,
                artifact_dir=workdir,
                log=self.log,
            )
            if not driver.can_provision_language(scenario.language):
                result.status = SKIPPED
                result.skip_reason = (
                    f"language {scenario.language!r} cannot be provisioned by "
                    f"driver {driver.name!r}: it has no measured simulator index, "
                    "so this run would execute in another language and prove "
                    "nothing. Measure the index once with "
                    "`python -m e2e language-scan --prg <built.prg> --write`; "
                    "see tests/docs/simulator-driver.md."
                )
                self.log(f"SKIPPED {scenario.scenario_id}: {result.skip_reason}")
                return result
            context = _Context(
                scenario=scenario,
                device=self.device,
                driver=driver,
                openhab=self.openhab,
                shim=self.shim,
                settings=scenario_settings(scenario, shim_url=self.shim.base_url),
                workdir=workdir,
                goldens_dir=self.goldens_dir,
                dry_run=self.dry_run,
                update_goldens=self.update_goldens,
                skip_events=self.skip_events,
                deadline=started + scenario.timeout_s,
                log=self.log,
            )
            context.trace = TraceLog(driver.events)

            self._preflight()
            context.settings = self._prepare_stack()
            driver.prepare(self.prg or workdir / "app.prg")

            failed = False
            for step in scenario.steps:
                if time.monotonic() > context.deadline:
                    raise AssertionFailure(
                        f"scenario budget of {scenario.timeout_s}s exhausted before step "
                        f"{step.index} ({step.action})"
                    )
                step_result = self._execute(step, context)
                result.steps.append(step_result)
                if step_result.status == FAILED:
                    failed = True
                    result.failures.append(step_result.message)
                    break

            if not failed:
                result.status = PASSED
            else:
                result.status = FAILED
        except AssertionFailure as error:
            result.status = FAILED
            result.failures.append(str(error))
        except fixtures_module.ScenarioSkipped as error:
            result.status = SKIPPED
            result.skip_reason = str(error)
            self.log(f"SKIPPED {scenario.scenario_id}: {result.skip_reason}")
        except (DriverError, OpenHabError, ShimError, ConfigError) as error:
            result.status = FAILED
            result.failures.append(f"{type(error).__name__}: {error}")
        except Exception as error:  # noqa: BLE001 - always produce a report
            result.status = ERRORED
            result.failures.append(describe_unexpected(error))
        finally:
            if driver is not None:
                try:
                    driver.stop()
                except Exception:  # noqa: BLE001 - never mask the real failure
                    pass
                # The simulator's own log is the only place an app runtime error
                # (Monkey C stack, missing symbol, bad font) appears; stop()
                # collects and classifies it, and the report carries the result.
                try:
                    runtime_errors = getattr(driver, "runtime_errors", None)
                    if callable(runtime_errors):
                        result.runtime_errors = [
                            dict(item.to_document()) for item in runtime_errors()
                        ]
                except Exception:  # noqa: BLE001 - diagnostics must not fail a run
                    result.runtime_errors = []
            if context is not None and not self.dry_run:
                try:
                    context.requests = self.shim.requests()
                except ShimError:
                    context.requests = []
            if context is not None:
                result.requests = len(context.requests)
            result.duration_ms = (time.monotonic() - started) * 1000.0

        return result

    # -- preparation ------------------------------------------------------
    def _preflight(self) -> None:
        scenario = self.scenario
        current_mode = scenario.mode
        for step in scenario.steps:
            if step.action == "press" and not self.device.supports_buttons:
                raise ConfigError(
                    f"{scenario.scenario_id}: step {step.index} presses a button but device "
                    f"{self.device.id} has input {self.device.input!r}"
                )
            if step.action == "tap" and not self.device.supports_touch:
                raise ConfigError(
                    f"{scenario.scenario_id}: step {step.index} taps the screen but device "
                    f"{self.device.id} has input {self.device.input!r}"
                )
            if step.action == "focus" and not self.device.supports_buttons:
                raise ConfigError(
                    f"{scenario.scenario_id}: step {step.index} scrolls the highlight "
                    f"but device {self.device.id} has input {self.device.input!r}"
                )
            if step.action == "connection":
                target = step.get("mode")
                if target in CONNECTION_PREPARATION_MODES:
                    # A preparation state is only meaningful from WIFI_CONNECTED:
                    # that is the only state in which a command is deferred to a
                    # Wi-Fi sync, and so the only state the command-triggered
                    # OFFLINE path exists in.
                    if current_mode != "wifi":
                        raise ConfigError(
                            f"{scenario.scenario_id}: step {step.index} prepares "
                            f"{target!r}, which only applies while the app is in "
                            f"'wifi' (a command is deferred to a Wi-Fi sync only "
                            f"from WIFI_CONNECTED); the app is in {current_mode!r}. "
                            "Switch to 'wifi' first."
                        )
                    continue
                if target == current_mode:
                    raise ConfigError(
                        f"{scenario.scenario_id}: step {step.index} switches to {target!r}, "
                        f"but the app is already in that mode (the launch mode or an earlier "
                        "connection step). The app emits E2E:CONNECTION only on a change, so "
                        "no new event could prove this step; switch to a different mode in "
                        "between."
                    )
                current_mode = target

    def _prepare_stack(self) -> AppSettings:
        scenario = self.scenario
        settings = scenario_settings(scenario, shim_url=self.shim.base_url)

        if self.dry_run:
            self.log(
                f"[dry-run] {scenario.scenario_id}: skipping openHAB readiness, item seeding "
                "and shim script installation"
            )
            return settings

        self.openhab.wait_ready()
        self.shim.wait_ready()

        # Profiles are exclusive: one openHAB serves one fixture tree. A
        # scenario written for `dev` cannot run on a `stable` stack, and failing
        # it in the guard would read as a product failure. Detect what is
        # running and skip with the reason instead; the run summary reports
        # which profiles it covered, so "complete" means one pass per profile.
        if not self.dry_run:
            running, distances = fixtures_module.detect_profile(
                self.openhab,
                wait_s=fixtures_module.DEFAULT_WAIT_S,
                interval_s=fixtures_module.DEFAULT_INTERVAL_S,
            )
            wanted = scenario.openhab.profile
            if running != wanted:
                detail = ", ".join(
                    f"{name}: {missed[0]} item(s)/{missed[1]} sitemap(s) missing"
                    for name, missed in sorted(distances.items())
                )
                raise fixtures_module.ScenarioSkipped(
                    f"needs the {wanted!r} openHAB profile, but the running stack "
                    f"serves {running!r} ({detail}). Profiles "
                    "are exclusive, so run this scenario against the "
                    f"{wanted!r} stack: set COMPOSE_PROFILES={wanted} and start "
                    f"openhab-{wanted}, then `python -m e2e run {scenario.scenario_id}`. "
                    f"If openhab-{wanted} already existed, restart it once the "
                    "other stack releases the port: a container that failed to "
                    "bind stays `Up (healthy)` without serving anything. "
                    "A complete pass is one run per profile; see "
                    "tests/docs/scenarios.md."
                )

        # Refuse to run against an instance that dropped the fixture models.
        # HTTP 200 on /rest/ proves nothing; the sets are what the scenario
        # asserts against (issue #394).
        fixture_report = fixtures_module.verify(self.openhab, scenario.openhab.profile)
        self.log(f"fixtures: {fixture_report.summary()}")

        if scenario.openhab.items:
            seeded = self.openhab.seed(scenario.openhab.items)
            self.log(f"seeded {len(seeded)} item state(s)")

        self.shim.reset()
        if scenario.shim_rules:
            installed = self.shim.install_script(scenario.shim_script)
            self.log(f"installed {installed} shim fault rule(s)")

        return settings

    # -- step execution ---------------------------------------------------
    def _execute(self, step: Step, context: _Context) -> StepResult:
        started = time.monotonic()
        handler = getattr(self, _handler_name(step.action), None)
        if handler is None:  # pragma: no cover - guarded by the loader
            raise ConfigError(f"no handler for action {step.action!r}")

        try:
            status, message, artifacts = handler(step, context)
        except AssertionFailure as error:
            status, message, artifacts = FAILED, str(error), []
        except (DriverError, OpenHabError, ShimError) as error:
            status, message, artifacts = FAILED, f"{type(error).__name__}: {error}", []

        if status == FAILED:
            # The screen at the point of failure is the evidence a reader needs
            # when the app is on a different view than the step expected; the
            # step's own artifacts are empty because it never got to capture
            # anything. Best effort: a driver that cannot capture must not turn
            # one failure into two.
            shot = self._failure_screenshot(step, context)
            if shot is not None:
                artifacts = list(artifacts) + [str(shot)]
                message += f"\n  screenshot at failure: {shot}"

        duration_ms = (time.monotonic() - started) * 1000.0
        prefix = f"step {step.index} ({step.action})"
        if status == FAILED:
            self.log(f"FAILED {prefix}: {message.splitlines()[0]}")
        else:
            self.log(f"{status.upper()} {prefix}{': ' + message if message else ''}")
        return StepResult(
            index=step.index,
            action=step.action,
            status=status,
            duration_ms=duration_ms,
            message=message,
            artifacts=list(artifacts),
        )

    def _failure_screenshot(self, step: Step, context: _Context) -> Optional[Path]:
        """Capture the screen when a step failed, for human review.

        Never raises and never replaces the failure: a driver without
        screenshots, a closed window or a dry run simply has no artifact.
        """
        if context.dry_run or not context.driver.supports_screenshots:
            return None
        path = context.workdir / f"failure-step-{step.index}.png"
        try:
            written = context.driver.screenshot(path)
        except Exception as error:  # noqa: BLE001 - diagnostics must not mask the failure
            self.log(f"note: no screenshot at failure: {error}")
            return None
        return Path(written)

    # -- actions ----------------------------------------------------------
    def _do_launch(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        if self.scenario.shim_rules:
            # The native driver restarts the simulator and app when its paint
            # gate finds a stalled launch. That discards an app that may already
            # have consumed a one-shot scenario rule (``times: N``), so the rules
            # are re-applied for the fresh app.
            context.driver.on_restart = lambda: self._reinstall_shim_rules(context)
        context.driver.start(
            context.device,
            context.settings,
            mode=self.scenario.mode,
            language=self.scenario.language,
        )
        if step.get("wait_ready", True):
            # Readiness waits for the app's launch sequence and its first poll.
            # The native driver consumes the first-key-after-focus drop with a
            # primer, so the sequence is deterministic on the VM; its paint gate
            # restarts a simulator whose glance-to-app transition did not paint.
            # 300 s matches the driver's own default and the scenario budget.
            context.driver.wait_ready(min(300.0, context.remaining()))
        return PASSED, f"device={context.device.id} mode={self.scenario.mode}", []

    def _reinstall_shim_rules(self, context: "_Context") -> None:
        """Re-apply the scenario's startup rules after a driver restart."""
        installed = context.shim.install_script(self.scenario.shim_script)
        self.log(
            f"driver restart: re-installed {installed} scenario shim rule(s) "
            "(a one-shot rule would otherwise have been consumed by the "
            "discarded app)"
        )

    def _do_stop(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        context.driver.stop()
        return PASSED, "", []

    def _do_wait(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        seconds = min(step.get("ms") / 1000.0, context.remaining())
        time.sleep(seconds)
        return PASSED, f"{seconds:.2f}s", []

    def _do_reset_shim(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        if context.dry_run:
            return SKIPPED, "shim trace not available in a dry run", []
        context.shim.reset_requests()
        return PASSED, "request trace cleared", []

    def _do_install_faults(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        rules = list(step.get("rules") or ())
        names = [str(rule.get("name", "?")) for rule in rules]
        if context.dry_run:
            return SKIPPED, "would install fault(s): " + ", ".join(names), []
        # Replaces any previously installed script, like the pre-launch install.
        installed = context.shim.install_script({"version": 1, "rules": rules})
        self.log(f"installed {installed} shim fault rule(s) mid-run: {', '.join(names)}")
        return PASSED, f"installed {installed} fault rule(s): {', '.join(names)}", []

    def _do_wait_for_request(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        if context.dry_run:
            return SKIPPED, "shim trace not available in a dry run", []
        timeout_s = min(step.get("timeout_ms") / 1000.0, context.remaining())
        minimum = step.get("min_count", 1)
        deadline = time.monotonic() + timeout_s
        while True:
            requests = context.shim.requests()
            matched = assertions.filter_requests(
                requests,
                method=step.get("method"),
                path=step.get("path"),
                path_contains=step.get("path_contains"),
                path_prefix=step.get("path_prefix"),
                matched_rule=step.get("matched_rule"),
                faulted=step.get("faulted"),
            )
            if len(matched) >= minimum:
                return PASSED, f"{len(matched)} matching request(s)", []
            if time.monotonic() >= deadline:
                raise AssertionFailure(
                    f"expected at least {minimum} request(s) matching "
                    f"{self._describe_match(step)} within {timeout_s:.1f}s; "
                    f"recorded:\n{assertions.format_requests(requests)}\n"
                    + self._describe_app_state(context)
                )
            time.sleep(0.25)

    def _describe_app_state(self, context: "_Context") -> str:
        """The app's own state, for a wait that timed out with no requests.

        "No requests recorded" is compatible with a healthy app that is merely
        slow and with an app that crashed before its first poll; without this,
        the second one sends the reader to the fixtures and the network. The
        event counts, the last protocol event (``SITEMAP``/``COMMAND``/``ERROR``)
        and the last view separate them: an app that is polling has ``SITEMAP``
        events even when it sends no command.
        """
        try:
            events = parse_lines(list(context.driver.events()))
        except Exception:  # noqa: BLE001 - diagnostics must not mask the failure
            return "  app state: unavailable"
        if not events:
            return "  app state: the app printed nothing at all (see logs/console.log)"
        last_view = next(
            (event for event in reversed(events) if event.event == "VIEW"), None
        )
        errors = [event for event in events if event.event == "ERRORVIEW"]
        counts: Dict[str, int] = {}
        for event in events:
            counts[event.event] = counts.get(event.event, 0) + 1
        lines = [
            "  app state: last view="
            + (
                f"{last_view.get('category')}/{last_view.get('view')}"
                if last_view is not None
                else "none"
            ),
            "  app state: events: "
            + ", ".join(f"{name} x{count}" for name, count in counts.items()),
        ]
        for name in ("SITEMAP", "COMMAND", "ERROR", "INPUT", "SELECT", "FOCUS"):
            matching = [event for event in events if event.event == name]
            if matching:
                lines.append(f"  app state: last {name} " + matching[-1].describe())
        if errors:
            lines.append(
                "  app state: ERRORVIEW id="
                + str(errors[-1].get("id"))
                + " (the app showed an error view, not a working page)"
            )
        runtime_errors = []
        getter = getattr(context.driver, "runtime_errors", None)
        if callable(getter):
            try:
                runtime_errors = list(getter())
            except Exception:  # noqa: BLE001
                runtime_errors = []
        for error in runtime_errors[:3]:
            label = getattr(error, "label", None) or getattr(error, "kind", "error")
            lines.append(f"  app state: simulator log reports {label}")
        tail = [event for event in events[-6:]]
        lines.append(
            "  console tail:\n"
            + "\n".join(f"    {event.raw}" for event in tail)
        )
        return "\n".join(lines)

    def _wait_for_interactive(
        self, context: "_Context", button: Button
    ) -> Optional[TraceEvent]:
        """Wait until the view on screen has reported focus, so a press can land.

        ``wait_for_view`` returns on the ``E2E:VIEW`` line, and that line means
        "the view was constructed", not that it is painted or takes input. The
        platform reports the latter with ``E2E:FOCUS``; a press issued in between
        is consumed while the menu is still being built (measured at `c6f9fe1`:
        ``press ENTER x1: the app reported no input from 2 presses`` on two
        consecutive attempts, with the FOCUS line arriving after both).

        Both provenances are accepted: ``source=platform`` is the observation,
        and ``source=baseline`` is the app's own documented fallback for a device
        whose ``isFocused()`` is dormant. The harness must never invent one, so a
        view that reports neither within the timeout fails the press instead of
        pressing blind.

        An error view has no menu to focus; a press there is the scenario's own
        probe, so it is allowed and the log says so. The system action menu and
        the system sync view are the same kind of exception: both are shown
        outside the ``ViewStack`` (``WatchUi.showActionMenu`` and the CIQ sync
        screen), so the app never reports ``E2E:FOCUS`` for them, and the
        scenario drives the system view itself. A driver with no console event
        stream (or ``--skip-events``) keeps its previous path unchanged.
        """
        if context.trace is None or getattr(context, "skip_events", False):
            return None
        if not getattr(context.driver, "supports_events", False):
            return None
        trace = context.trace
        budget = (
            context.remaining()
            if callable(getattr(context, "remaining", None))
            else FOCUS_GATE_TIMEOUT_S
        )
        timeout_s = min(FOCUS_GATE_TIMEOUT_S, budget)
        deadline = time.monotonic() + timeout_s
        while True:
            trace.poll()
            view = trace.current_view_event()
            if view is not None:
                if view.get("category") == "error":
                    self.log(
                        f"press {button.value}: the current view is an error view, "
                        "which has no menu to focus; pressing without a focus gate"
                    )
                    return None
                if view.get("view") in SYSTEM_VIEWS:
                    self.log(
                        f"press {button.value}: the current view is the system "
                        f"{view.get('view')}, which is outside the ViewStack and "
                        "reports no FOCUS; pressing without a focus gate"
                    )
                    return None
                focus = trace.current_focus_event(view.get("view"))
                if focus is not None and focus.get("depth") == view.get("depth"):
                    return focus
            if time.monotonic() >= deadline:
                break
            time.sleep(FOCUS_GATE_INTERVAL_S)
        shown = view.describe() if view is not None else "no VIEW event at all"
        raise AssertionFailure(
            f"press {button.value}: the app has not reported E2E:FOCUS for the "
            f"view on screen within {timeout_s:.1f}s, so the menu cannot be shown "
            f"to accept input yet ({shown}).\n"
            "  E2E:VIEW means the view was constructed; only a FOCUS event proves "
            "the menu is interactive, and a press now would be consumed while the "
            "menu is still being built.\n"
            + self._focus_history(
                context, view.get("view") if view is not None else None
            )
        )

    def _do_press(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        button = Button(step.get("button"))
        count = step.get("count", 1)
        expect = step.get("expect")
        if expect is None:
            focus = self._wait_for_interactive(context, button)
            context.driver.press(button, count)
            detail = f"{button.value} x{count}"
            if focus is not None:
                detail += f" after {focus.describe()}"
            return PASSED, detail, []
        if context.dry_run:
            return SKIPPED, f"would require {expect!r} from {button.value} x{count}", []
        measured = getattr(context.driver, "press_measured", None)
        if measured is None:
            # An unmeasured expectation is not proof, so this fails instead of
            # skipping: the scenario states what the press must do.
            raise AssertionFailure(
                f"press {button.value}: the scenario requires expect={expect!r}, but "
                f"the {context.driver.name} driver cannot measure a press. Run the "
                "scenario on the wine driver, or drop the expectation."
            )
        timeout_s = step.get("timeout_ms", 4000) / 1000.0
        focus = self._wait_for_interactive(context, button)
        # A press that must not do anything is not re-issued: a repeat could only
        # add evidence the scenario does not want.
        result = measured(
            button,
            count,
            timeout_s=timeout_s,
            require="input" if expect == "input" else "effect",
            retries=0 if expect == "none" else 1,
        )
        state = self._describe_app_state(context)
        if expect == "input" and not result.strong:
            attempts = len(getattr(result, "attempts", ()) or ()) or int(count)
            noun = "press" if attempts == 1 else "presses"
            mechanism = getattr(result, "mechanism", "unknown")
            raise AssertionFailure(
                f"press {button.value} x{count}: the app reported no input from "
                f"{attempts} {noun} (mechanism={mechanism}): "
                f"{result.describe()}\n"
                "  A changed screen is not delivery: the app's own painting changes "
                "it too, which is how an ENTER sent while the homepage was still "
                "being built looked like a successful press. Only an "
                "INPUT/SELECT/COMMAND/FOCUS event proves the app handled it.\n"
                + state
                + self._system_view_note(context)
                + self._session_degradation_note(context, result)
                + self._input_diagnostics(context)
            )
        if expect == "effect" and not result.effect:
            raise AssertionFailure(
                f"press {button.value} x{count} had no observable effect: "
                f"{result.describe()}\n"
                "  Nothing on screen changed from a settled baseline and the app "
                "reported no event, so the press cannot be shown to have reached "
                "the app.\n" + state
                + self._system_view_note(context)
                + self._session_degradation_note(context, result)
                + self._input_diagnostics(context)
            )
        if expect == "none" and result.effect:
            raise AssertionFailure(
                f"press {button.value} x{count} had an effect, but the scenario "
                f"requires none: {result.describe()}"
            )
        detail = result.describe()
        if focus is not None:
            detail += f" after {focus.describe()}"
        return PASSED, detail, []

    def _input_diagnostics(self, context: "_Context") -> str:
        """What the driver can add when a press reached nothing.

        A press that produced no event has two causes that look identical in the
        trace: something is above the click point, or the app is not taking
        input. The native driver answers the first from the X server (viewable
        windows and focus) through ``input_diagnostics``; a driver without it
        contributes nothing, so this stays optional.
        """
        getter = getattr(context.driver, "input_diagnostics", None)
        if not callable(getter):
            return ""
        try:
            text = getter()
        except Exception:  # noqa: BLE001 - diagnostics must not mask the failure
            return "  input: diagnostics unavailable"
        return f"\n{text}" if text else ""

    def _system_view_note(self, context: "_Context") -> str:
        """Name a system view the press landed on, and what it implies.

        A press that produces no app event has two causes that look identical in
        the trace: the key never arrived, or it was delivered to a screen outside
        the app's ``ViewStack`` (the action menu, or the system sync screen),
        which reports no ``E2E:INPUT`` by design. The app's newest ``E2E:VIEW``
        tells them apart, so it is printed with the consequence.

        Measured at #458: with the simulator menu's ``Return`` as its activation
        key - ``Return`` is also this build's SELECT - the app had already run
        the focused control during the menu action and was showing
        ``sync/SystemSyncView`` when the scenario pressed ENTER. The press was
        delivered and dismissed the screen; the missing ``INPUT`` then sent two
        sessions looking for a lost key that was never lost.

        The answer needs the app's own event stream, so a driver that cannot
        report events contributes nothing.
        """
        try:
            events = parse_lines(list(context.driver.events()))
        except Exception:  # noqa: BLE001 - diagnostics must not mask the failure
            return ""
        last_view = next(
            (event for event in reversed(events) if event.event == "VIEW"), None
        )
        if last_view is None or last_view.get("view") not in SYSTEM_VIEWS:
            return ""
        return (
            f"\n  the newest app VIEW is "
            f"{last_view.get('category')}/{last_view.get('view')}, a system view "
            "outside the app's ViewStack: it reports no E2E:INPUT, so a press "
            "there produces no app event even when the key is delivered. Read "
            "what put the app on that screen before calling this a lost key - "
            "a simulator menu key that also maps to a device button does exactly "
            "this (#458)."
        )

    def _session_degradation_note(self, context: "_Context", result) -> str:  # noqa: ANN001
        """Warn when the failure matches a degraded runner session.

        Measured at #461: after about twenty menu-heavy runs in one four-hour
        session, the first press of four smoke scenarios produced no app event
        and no pixel change while the app sat on a normal sitemap view and the
        simulator window held the X focus - with no menu involved - and a
        container restart restored delivery. That signature is a false failure,
        not an app regression, so it is named in the message.

        It stays a failure: a retry would hide the session state and could
        report a pass on a runner that is still broken. The three conditions are
        the ones measured - no app event, no pixel change, a normal app view -
        plus the driver's own belief that X was routing keys to the simulator.
        """
        if getattr(result, "strong", False) or getattr(result, "screen_delta", None) != 0:
            return ""
        try:
            events = parse_lines(list(context.driver.events()))
        except Exception:  # noqa: BLE001 - diagnostics must not mask the failure
            return ""
        last_view = next(
            (event for event in reversed(events) if event.event == "VIEW"), None
        )
        if last_view is None or last_view.get("view") in SYSTEM_VIEWS:
            return ""
        focused = getattr(context.driver, "window_is_focused", None)
        if not callable(focused):
            return ""
        try:
            if not focused():
                return ""
        except Exception:  # noqa: BLE001 - diagnostics must not mask the failure
            return ""
        return (
            "\n  no app event, screen=0px, a normal app view and the simulator "
            "window focused is also the signature of the runner session's input "
            "degrading over a long run: the X session stops delivering keys with "
            "no menu involved, and a container restart restores it. Restart "
            "openhab-garmin-e2e-runner-1 and re-run this scenario before treating "
            "it as an app defect (#461)."
        )

    def _do_tap(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        count = step.get("count", 1)
        context.driver.tap(step.get("x"), step.get("y"), count)
        return PASSED, f"({step.get('x')},{step.get('y')}) x{count}", []

    # -- focus ------------------------------------------------------------
    def _do_focus(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        """Scroll to the element the app reports as focused.

        Addresses an element by label (or kind/position) instead of by a press
        count, which only holds on one device: after ``BACK`` the same DOWN
        count lands on a different row when the layout scrolls differently, and
        every failure then looks identical.

        Safety rules, in order of importance:

        - Nothing is pressed until the app has reported which row is focused for
          the expected menu, so a press is never placed on an unknown row.
        - Only ``DOWN``/``UP`` are re-issued (the step schema rejects anything
          else): a retry must never select the rows in between, because a select
          can send a command.
        - The number of presses is bounded, and a failure names the element that
          was expected and the rows actually seen.
        """
        expected = self._describe_focus(step)
        if context.dry_run:
            return SKIPPED, f"would focus {expected}", []
        if context.skip_events:
            raise AssertionFailure(
                f"focus {expected}: --skip-events leaves the focused element "
                "unobservable, and this step must know it before it presses "
                "anything. Run without --skip-events."
            )
        if not context.driver.supports_events or context.trace is None:
            raise AssertionFailure(
                f"focus {expected}: the {context.driver.name} driver has no console "
                "event stream, so the focused element cannot be observed. A step "
                "must never press on a row it cannot see."
            )

        match = EventMatch(event="FOCUS", fields=self._focus_match_fields(step))
        button = Button(step.get("button", "DOWN"))
        max_presses = step.get("max_presses", 5)
        timeout_s = min(step.get("timeout_ms", 3000) / 1000.0, context.remaining())
        view = step.get("view")
        trace = context.trace

        trace.poll()
        current = self._current_focus(trace, view)
        if current is None:
            current = self._wait_for_focus(trace, view, timeout_s, 0)
            if current is None:
                scope = f" for view={view}" if view is not None else ""
                raise AssertionFailure(
                    f"focus {expected}: the app reported no focused element{scope} "
                    f"within {timeout_s:.1f}s, so no press was placed\n"
                    + self._focus_history(context, view)
                )

        presses = 0
        silent = 0
        while not match.matches(current):
            if presses >= max_presses:
                raise AssertionFailure(
                    f"could not focus {expected}: {max_presses} {button.value} "
                    f"press(es) ran out"
                    + (
                        f"; {silent} of them produced no FOCUS event, so the press "
                        "may not have been delivered"
                        if silent
                        else ""
                    )
                    + "\n"
                    + self._focus_history(context, view)
                    + self._activation_hint(context)
                )
            mark = len(trace.focus_events(view))
            context.driver.press(button, 1)
            presses += 1
            updated = self._wait_for_focus(
                trace, view, min(timeout_s, context.remaining()), mark
            )
            if updated is None:
                # The scroll key produced no focus change. The guest loses the
                # first click after a view appears, so the next iteration
                # re-issues the same scroll key. The loop is bounded and the
                # history shows every row that was focused, so a skipped row
                # fails here instead of selecting the wrong element later.
                silent += 1
            else:
                current = updated

        return PASSED, f"{current.describe()} after {presses} press(es)", []

    @staticmethod
    def _focus_match_fields(step: Step) -> Dict[str, str]:
        # Canonical steps already carry strings; str() keeps the comparison
        # right for a position written as a number.
        return {
            field: str(step.params[field])
            for field in ("view", "kind", "label", "index")
            if field in step.params
        }

    @staticmethod
    def _describe_focus(step: Step) -> str:
        fields = ScenarioRunner._focus_match_fields(step)
        return " ".join(f"{key}={value}" for key, value in fields.items()) or (
            "<any focused element>"
        )

    @staticmethod
    def _current_focus(trace: TraceLog, view: Optional[str]) -> Optional[TraceEvent]:
        """The newest FOCUS event for the view that is on screen now.

        A page that was just pushed or popped has not painted yet, and a menu
        that is not the newest view cannot describe the current focus, so that
        is reported as "the focus here is not known yet" rather than as a stale
        match.
        """
        return trace.current_focus_event(view)

    @staticmethod
    def _wait_for_focus(
        trace: TraceLog,
        view: Optional[str],
        timeout_s: float,
        mark: int,
    ) -> Optional[TraceEvent]:
        """The newest FOCUS event for ``view`` beyond ``mark``, else None."""
        deadline = time.monotonic() + timeout_s
        while True:
            trace.poll()
            events = trace.focus_events(view)
            if len(events) > mark:
                return events[-1]
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.25)

    def _focus_history(self, context: "_Context", view: Optional[str] = None) -> str:
        """What the app reported as focused, for a failed navigation.

        Distinguishes the three failures that a single "no FOCUS" line would
        collapse: the app reported nothing at all, it reported focus for another
        menu (a push or pop that has not painted yet), and it reported only the
        entry that was already focused (the platform is not reporting movement).
        """
        if context.trace is None:
            return "  focus history: unavailable"
        events = context.trace.of_event("FOCUS")
        if not events:
            return "  focus history: the app emitted no FOCUS event at all"

        per_view: Dict[str, List[TraceEvent]] = {}
        for event in events:
            per_view.setdefault(str(event.get("view")), []).append(event)

        lines: List[str] = []
        if view is not None and view not in per_view:
            lines.append(
                f"  focus history: no FOCUS event for view={view}; the app "
                "reported focus elsewhere"
            )
        else:
            lines.append(
                f"  focus history ({min(len(events), 12)} entries, oldest first):"
            )
        lines.extend(f"    {line}" for line in context.trace.focus_history())
        lines.append(
            "  focus seen per view: "
            + ", ".join(f"{name} x{len(seen)}" for name, seen in per_view.items())
        )

        if view is not None:
            mine = per_view.get(view, [])
            positions = {(event.get("index"), event.get("label")) for event in mine}
            if len(positions) == 1:
                lines.append(
                    f"  focus movement: only {mine[0].describe()} was ever "
                    "reported for this view, so the platform did not report a "
                    "focus change (isFocused() is dormant on some devices); no "
                    "press can be aimed without it"
                )
            others = {
                name: seen for name, seen in per_view.items() if name != view
            }
            for name, seen in others.items():
                lines.append(f"  focus in {name}: {seen[-1].describe()}")

        seen_elements: List[str] = []
        for event in events:
            kind = str(event.get("kind"))
            label = event.get("label")
            text = f"{kind}({label})" if label else kind
            if text not in seen_elements:
                seen_elements.append(text)
        if seen_elements:
            lines.append("  elements seen: " + ", ".join(seen_elements))
        return "\n".join(lines)

    def _do_connection(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        """Change the simulator's connection mode and require the app to prove it.

        The step passes only on a **new** ``E2E:CONNECTION;mode=<target>`` line
        emitted after the menu action. A menu click that returns success is not
        evidence (#421), and the start-up line is not evidence either: the trace
        is marked before the action and only events after that mark are
        considered.
        """
        mode = step.get("mode")
        if mode in CONNECTION_PREPARATION_MODES:
            return self._prepare_connection_state(step, context, mode)
        trace_mode = CONNECTION_TRACE_MODES[mode]
        if context.dry_run:
            return SKIPPED, f"would switch the simulator to {mode}", []
        if not context.driver.supports_connection_switch:
            raise fixtures_module.ScenarioSkipped(
                f"driver {context.driver.name!r} cannot change the connection mode "
                "while the app runs. The simulator's menu is scripted only by the "
                "native driver: under Wine its popups are drawn inside the window, "
                "so there is no X-visible menu to drive. Run this scenario with "
                "`--driver native`."
            )
        if context.trace is None:
            raise AssertionFailure("internal error: trace log was not initialised")

        context.trace.poll()
        mark = len(context.trace.events)
        evidence = context.driver.set_connection_mode(mode)
        timeout_s = min(step.get("timeout_ms", 60_000) / 1000.0, context.remaining())
        match = EventMatch(event="CONNECTION", fields={"mode": trace_mode})
        deadline = time.monotonic() + timeout_s
        while True:
            context.trace.poll()
            fresh = context.trace.events[mark:]
            found = next((event for event in fresh if match.matches(event)), None)
            if found is not None:
                return PASSED, f"{found.describe()} after the menu action ({evidence})", []
            if time.monotonic() >= deadline:
                seen = [event.describe() for event in fresh if event.event == "CONNECTION"]
                raise AssertionFailure(
                    f"the simulated menu action for {mode!r} did not change the app's "
                    f"connection mode: no new E2E:CONNECTION;mode={trace_mode} within "
                    f"{timeout_s:.0f}s.\n"
                    f"  driver: {evidence}\n"
                    "  new CONNECTION events: "
                    + (", ".join(seen) if seen else "<none>")
                    + "\n"
                    "  A menu action that cannot be shown to have taken effect fails "
                    "the step; the start-up CONNECTION line is not evidence.\n"
                    + context.trace.failure_report(match)
                )
            time.sleep(0.25)

    def _prepare_connection_state(
        self, step: Step, context: _Context, mode: str
    ) -> Tuple[str, str, List[str]]:
        """Put the simulator into a state the app must *not* report as a mode.

        ``wifi-unavailable`` removes the Wi-Fi connection but leaves Wi-Fi
        initialized, so ``hasWifiCapability()`` stays true and the app keeps
        returning to WIFI_CONNECTED on its poll tick instead of falling into
        OFFLINE. That is the state a failing command sync is supposed to leave
        by asking for a new Wi-Fi check.

        Because the app is expected to stay put, the assertion is inverted: no
        new ``E2E:CONNECTION`` line may appear during ``quiet_ms``. If one does,
        the transition happened on a poll tick and a later OFFLINE line could not
        be attributed to the command, so the step fails rather than letting the
        scenario claim a cause it did not observe.
        """
        if context.dry_run:
            return SKIPPED, f"would put the simulator into {mode!r}", []
        if not context.driver.supports_connection_switch:
            raise fixtures_module.ScenarioSkipped(
                f"driver {context.driver.name!r} cannot change the connection mode "
                "while the app runs. The simulator's menu is scripted only by the "
                "native driver: under Wine its popups are drawn inside the window, "
                "so there is no X-visible menu to drive. Run this scenario with "
                "`--driver native`."
            )
        if context.trace is None:
            raise AssertionFailure("internal error: trace log was not initialised")

        quiet_s = min(step.get("quiet_ms", 3_000) / 1000.0, context.remaining())
        context.trace.poll()
        mark = len(context.trace.events)
        evidence = context.driver.set_connection_mode(mode)
        deadline = time.monotonic() + quiet_s
        while True:
            context.trace.poll()
            fresh = context.trace.events[mark:]
            changed = [event for event in fresh if event.event == "CONNECTION"]
            if changed:
                raise AssertionFailure(
                    f"the app changed connection mode while {mode!r} was prepared, "
                    "so a later OFFLINE line could not be attributed to the "
                    "command:\n"
                    "  new CONNECTION events: "
                    + ", ".join(event.describe() for event in changed)
                    + f"\n  driver: {evidence}\n"
                    "  The app is expected to stay in WIFI_CONNECTED for at least "
                    f"{quiet_s:.1f}s after this state is applied; a poll tick that "
                    "leaves it first makes the command's effect unobservable."
                )
            if time.monotonic() >= deadline:
                return (
                    PASSED,
                    f"{mode} prepared ({evidence}); no new E2E:CONNECTION within "
                    f"{quiet_s:.1f}s",
                    [],
                )
            time.sleep(0.25)

    def _do_screenshot(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        name = step.get("name")
        path = context.workdir / f"{step.index:02d}-{name}.png"
        if step.get("stable") and not context.dry_run and context.driver.supports_screenshots:
            written = self._stable_screenshot(step, context, path)
            context.screenshots[name] = Path(written)
            return PASSED, f"{name} -> {written} (stable frame)", [str(written)]
        written = context.driver.screenshot(path)
        context.screenshots[name] = Path(written)
        return PASSED, f"{name} -> {written}", [str(written)]

    def _stable_screenshot(self, step: Step, context: _Context, path: Path) -> Path:
        """Capture until two consecutive frames agree.

        ``E2E:VIEW`` is emitted when a view is *constructed*, not when it has
        been painted: a capture taken the instant ``HomepageMenu`` is reported
        still holds the previous screen, which is how the glance became a
        baseline. Waiting for two identical frames proves the paint finished,
        and is deterministic where a fixed sleep is a guess.
        """
        interval = step.get("interval_ms", 1000) / 1000.0
        timeout_s = min(step.get("timeout_ms", 30_000) / 1000.0, context.remaining())
        threshold = step.get("stable_diff_ratio", DEFAULT_STABLE_DIFF_RATIO)
        deadline = time.monotonic() + timeout_s
        # Each capture goes to its own file: writing both to `path` would compare
        # the second capture with itself and call any screen stable.
        previous = context.driver.screenshot(path)
        attempts = 0
        while time.monotonic() < deadline:
            attempts += 1
            probe = path.with_name(f"{path.stem}-probe{attempts}{path.suffix}")
            time.sleep(interval)
            current = context.driver.screenshot(probe)
            differing = assertions.diff_pixels(previous, current)
            if differing is not None:
                try:
                    width, height = assertions.image_size(current)
                except AssertionFailure:
                    width = height = 0
                if width and differing <= threshold * width * height:
                    path.write_bytes(Path(current).read_bytes())
                    try:
                        Path(probe).unlink()
                    except OSError:
                        pass
                    self.log(
                        f"screenshot {path.name}: stable after {attempts} attempt(s) "
                        f"({differing} differing pixels)"
                    )
                    return path
            previous = current
        raise AssertionFailure(
            f"the screen never settled within {timeout_s:.0f}s, so the capture "
            "would be of a repainting screen; the last comparison still differed"
        )

    def _do_command(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        item = step.get("item")
        value = step.get("value")
        if context.dry_run:
            return SKIPPED, f"would send {value} to {item}", []
        if step.get("via") == "shim":
            self._post_through_shim(item, value)
            return PASSED, f"{value} -> {item} (via shim)", []
        context.openhab.send_command(item, value)
        return PASSED, f"{value} -> {item} (direct)", []

    def _failure_head(self, step: Step, summary: str) -> str:
        """Put the step's own description first, where a reader looks."""
        description = step.get("description")
        if not description:
            return summary
        return f"{description}\n  {summary}"

    def _activation_hint(self, context: "_Context") -> str:
        """What the app did with the presses, when a wait timed out.

        ``SELECT;kind=...`` is emitted only when a menu item handles a select,
        and it never says which row is focused. So "the expected view never
        opened" has three causes that look identical in the event stream: a
        press that never arrived, a press that moved the highlight onto another
        row, or a select that pushed something else. The last ``INPUT``,
        ``FOCUS`` and ``SELECT`` lines separate them: ``FOCUS`` names the row
        that was selected from, and naming the row the step expected is the
        scenario author's job (the step description is printed above).
        """
        if context.trace is None:
            return ""
        try:
            context.trace.poll()
        except Exception:  # noqa: BLE001 - diagnostics must not mask the failure
            return ""
        lines: List[str] = []
        view = context.trace.current_view_event()
        lines.append(
            "  app view now: "
            + (view.describe() if view is not None else "no VIEW event yet")
        )
        focus = context.trace.current_focus_event()
        lines.append(
            "  focused row now: "
            + (focus.describe() if focus is not None else "no FOCUS event yet")
        )
        inputs = context.trace.of_event("INPUT")
        selects = context.trace.of_event("SELECT")
        if inputs:
            lines.append("  last input: " + inputs[-1].describe())
        else:
            lines.append(
                "  last input: none; the press never reached the app's input delegate"
            )
        if selects:
            last = selects[-1]
            lines.append("  last selection: " + last.describe())
            lines.append(
                f"  activation: the app handled the last select as kind="
                f"{last.get('kind')} (result={last.get('result')}, "
                f"depth={last.get('depth')}) from the row reported above."
            )
        else:
            lines.append(
                "  activation: no SELECT event at all, so no menu row handled a "
                "press"
            )
        return "\n" + "\n".join(lines)

    def _do_wait_for_event(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        if context.skip_events:
            return SKIPPED, "--skip-events", []
        if not context.driver.supports_events:
            return SKIPPED, f"{context.driver.name} driver has no console event stream", []
        if context.trace is None:
            raise AssertionFailure("internal error: trace log was not initialised")

        match = EventMatch(
            event=step.get("event"),
            fields=step.get("fields") or {},
            contains=step.get("contains"),
        )
        timeout_s = min(step.get("timeout_ms") / 1000.0, context.remaining())
        context.trace.poll()
        found = context.trace.wait_for(match, timeout_s)
        if found is None:
            raise AssertionFailure(
                self._failure_head(
                    step,
                    f"no trace event matching {match.describe()} within {timeout_s:.1f}s",
                )
                + "\n"
                + context.trace.failure_report(match)
                + self._describe_app_state(context)
                + self._activation_hint(context)
            )
        return PASSED, f"{found.describe()} at {found.received_at:.3f}", []

    def _require_view(self, context: "_Context", expect: Mapping[str, str], name: str) -> None:
        """Fail closed when the app is not showing the view the golden claims.

        A golden is only worth committing if it depicts the state the scenario
        asserts. Without this check a capture of the glance — reproducible, and
        therefore passing on every later run — was once committed as the sitemap
        homepage: a reproducible wrong baseline is worse than a flaky one.
        """
        if context.trace is None or not context.driver.supports_events:
            raise AssertionFailure(
                f"golden {name}: the driver has no console event stream, so the "
                f"view cannot be verified against expect={dict(expect)}. A golden "
                "must be verified, not assumed."
            )
        context.trace.poll()
        event = context.trace.current_view_event()
        if event is None:
            raise AssertionFailure(
                f"golden {name}: no E2E:VIEW event has been seen, so the capture "
                f"cannot be verified against expect={dict(expect)}. Wait for the "
                "view with a wait_for_view step before the screenshot."
            )
        mismatches = [
            f"{field}={event.get(field)!r} (expected {value!r})"
            for field, value in expect.items()
            if event.get(field) != value
        ]
        if mismatches:
            raise AssertionFailure(
                f"golden {name}: the app is showing {event.describe()}, which does "
                f"not match expect ({'; '.join(mismatches)}). A capture of the "
                "glance, a loading view or any other state must never become the "
                "baseline; add a wait_for_view step before the screenshot."
            )
        return None

    def _unpainted_capture(
        self, context: "_Context", actual: Path
    ) -> Optional[str]:
        """Why ``actual`` is still the glance rather than a painted app, or ``None``.

        This reuses the paint gate's measurement (``glance_difference`` and its
        threshold on the driver) instead of inventing a second heuristic: the
        gate already restarts a launch whose post-launch screen is within that
        threshold of the pre-launch glance (#446). A capture in the same range
        is the screen the app never painted, and a golden written from it
        compares equal to itself on every later run (#451).

        An error view is exempt for the paint gate's own reason: on a small
        device it can be only ~1132 px from the glance (#446), and it is shown
        directly rather than through the glance-to-app transition the gate
        exists for. A measurement that cannot be taken returns ``None``;
        guessing here would refuse a legitimate capture.
        """
        if context.trace is not None:
            category = context.trace.current_view_category()
            if category == "error":
                return None
        measure = getattr(context.driver, "glance_difference", None)
        threshold = getattr(context.driver, "paint_gate_threshold", None)
        if measure is None or not isinstance(threshold, int) or threshold <= 0:
            return None
        difference = measure(actual)
        if difference is None or difference >= threshold:
            return None
        return (
            "the capture differs from the pre-launch glance by only "
            f"{difference}px, fewer than the {threshold}px the paint gate "
            "requires: the app had not painted when the screenshot was taken"
        )

    def _do_wait_for_view(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        """Wait until the app reports the view the scenario needs on screen."""
        if context.skip_events:
            return SKIPPED, "--skip-events", []
        if not context.driver.supports_events or context.trace is None:
            return SKIPPED, f"{context.driver.name} driver has no console event stream", []
        fields = {
            field: step.params[field]
            for field in ("category", "view", "depth")
            if field in step.params
        }
        match = EventMatch(event="VIEW", fields=fields)
        timeout_s = min(step.get("timeout_ms", 30_000) / 1000.0, context.remaining())
        context.trace.poll()
        found = context.trace.wait_for(match, timeout_s)
        if found is None:
            raise AssertionFailure(
                self._failure_head(
                    step,
                    "the app did not show a view matching "
                    f"{match.describe()} within {timeout_s:.1f}s",
                )
                + "\n"
                + context.trace.failure_report(match)
                + self._describe_app_state(context)
                + self._activation_hint(context)
            )
        return PASSED, found.describe(), []

    def _do_assert(self, step: Step, context: _Context) -> Tuple[str, str, List[str]]:
        notes: List[str] = []
        artifacts: List[str] = []
        evaluated = False

        spec = step.get("shim_requests")
        if spec is not None:
            if context.dry_run:
                notes.append("shim requests: skipped (dry run)")
            else:
                count = assertions.assert_requests(
                    context.requests or context.shim.requests(),
                    spec,
                    description=step.description,
                )
                notes.append(f"shim requests: {count} matched")
                evaluated = True

        golden = step.get("golden")
        if golden is not None:
            name = golden["name"]
            actual = context.screenshots.get(name)
            if actual is None:
                raise AssertionFailure(
                    f"golden assertion for {name!r} but no screenshot with that name was "
                    "captured earlier in the scenario"
                )
            if not context.driver.supports_screenshots:
                notes.append(f"golden {name}: skipped (driver has no real screenshots)")
            elif self.driver_name != "native":
                # Goldens are captured on the native driver only. The Wine window
                # is a different size (409x600 against native's 446x607) and has
                # different chrome, so a Wine run is a behavioural cross-check,
                # never a pixel verdict. The note keeps the waiver visible in the
                # step rather than reading as a pass (tests/docs/visual-truth.md).
                notes.append(
                    f"golden {name}: skipped (goldens are captured on the native "
                    "driver; wine has different window chrome)"
                )
            else:
                golden_path = context.goldens_dir / context.device.id / f"{name}.png"
                self._require_view(context, golden["expect"], name)
                problem = assertions.screen_content_problem(
                    actual, golden["min_ink_components"]
                )
                if problem is not None:
                    raise AssertionFailure(f"golden {name}: {problem}")
                artifacts.append(str(actual))
                unpainted = self._unpainted_capture(context, actual)
                if context.update_goldens:
                    # A golden is written once and trusted indefinitely, so the
                    # same measurement that decides the glance-to-app transition
                    # at readiness decides whether this capture may become one
                    # (#451).
                    if unpainted is not None:
                        raise AssertionFailure(
                            f"golden {name}: {unpainted}. A golden is written "
                            "once and trusted indefinitely, so this capture is "
                            "not written."
                        )
                    # Defence in depth for the write path: --update-goldens is
                    # already refused without a font pack, and a capture written
                    # from a crashed render must never become the baseline.
                    if not context.dry_run:
                        try:
                            require_fonts()
                        except SdkError as error:
                            raise AssertionFailure(str(error)) from error
                    assertions.update_golden(actual, golden_path)
                    notes.append(f"golden {name}: updated {golden_path}")
                else:
                    assertions.assert_golden(
                        actual,
                        golden_path,
                        golden["max_diff_ratio"],
                        unpainted=unpainted,
                    )
                    notes.append(f"golden {name}: matches {golden_path}")
                evaluated = True

        no_error_view = step.get("no_error_view")
        if no_error_view is not None:
            if not context.driver.supports_events or context.trace is None:
                notes.append("no_error_view: skipped (driver has no console event stream)")
            else:
                context.trace.poll()
                category = context.trace.current_view_category()
                showing = context.trace.is_showing_error_view()
                if no_error_view and showing:
                    raise AssertionFailure(
                        "expected the current view not to be the error view, but the "
                        f"app is showing category={category or 'unknown'}; a dismissed "
                        "error view does not fail this check.\n"
                        + context.trace.failure_report()
                    )
                if not no_error_view and not showing:
                    raise AssertionFailure(
                        "expected the current view to be the error view, but the app "
                        f"is showing category={category or 'unknown'}\n"
                        + context.trace.failure_report()
                    )
                notes.append(f"no_error_view: ok (current view: {category or 'unknown'})")
                evaluated = True

        focus_spec = step.get("focus")
        if focus_spec is not None:
            if not context.driver.supports_events or context.trace is None:
                notes.append("focus: skipped (driver has no console event stream)")
            else:
                context.trace.poll()
                expected = " ".join(f"{key}={value}" for key, value in focus_spec.items())
                event = self._current_focus(context.trace, focus_spec.get("view"))
                match = EventMatch(event="FOCUS", fields=focus_spec)
                if event is None:
                    raise AssertionFailure(
                        f"expected the focused element to match {expected}, but the "
                        "app has emitted no FOCUS event, so nothing is known to be "
                        "focused\n"
                        + self._focus_history(context, focus_spec.get("view"))
                    )
                if not match.matches(event):
                    raise AssertionFailure(
                        f"expected the focused element to match {expected}, but the "
                        f"focused element is {event.describe()}\n"
                        + self._focus_history(context, focus_spec.get("view"))
                    )
                notes.append(f"focus: {event.describe()}")
                evaluated = True

        # The historical reading: an error view that appeared at any point,
        # even if it was dismissed later. Separate from `no_error_view`, which
        # only describes the current view.
        if step.get("never_error_view"):
            if not context.driver.supports_events or context.trace is None:
                notes.append("never_error_view: skipped (driver has no console event stream)")
            else:
                context.trace.poll()
                if context.trace.has_error_view():
                    raise AssertionFailure(
                        "expected no error view during the whole run, but an "
                        "ERRORVIEW event was observed\n"
                        + context.trace.failure_report()
                    )
                notes.append("never_error_view: ok")
                evaluated = True

        status = PASSED if evaluated else SKIPPED
        return status, "; ".join(notes), artifacts

    # -- helpers ----------------------------------------------------------
    def _post_through_shim(self, item: str, value: str) -> None:
        url = self.shim.base_url + "/rest/items/" + urllib.parse.quote(item, safe="")
        request = urllib.request.Request(  # noqa: S310 - compose-internal URL
            url, data=str(value).encode("utf-8"), method="POST"
        )
        request.add_header("Content-Type", "text/plain")
        try:
            with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
                if response.status >= 400:
                    raise ShimError(f"POST {url} -> {response.status}")
        except urllib.error.HTTPError as error:
            raise ShimError(f"POST {url} -> {error.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ShimError(f"POST {url} failed: {error}") from None

    @staticmethod
    def _describe_match(step: Step) -> str:
        parts = []
        for key in ("method", "path", "path_prefix"):
            value = step.get(key)
            if value:
                parts.append(f"{key}={value}")
        return " ".join(parts) or "<any request>"


def describe_unexpected(error: BaseException) -> str:
    """A report for an exception the engine did not expect, with its origin.

    A bare ``unexpected NameError`` says nothing about where, and the launch loop
    turns an exception into ``errored`` with no verdict, so this line is often the
    only place the origin of a harness bug survives. It cost two log reads to
    localise an undefined name in the press path; the frame removes that.
    """
    frame = (
        traceback.extract_tb(error.__traceback__)[-1]
        if error.__traceback__
        else None
    )
    if frame is None:
        return f"unexpected {type(error).__name__}: {error}"
    return (
        f"unexpected {type(error).__name__}: {error}\n"
        f"  at {frame.filename}:{frame.lineno} in {frame.name}\n"
        f"  {frame.line or '<source unavailable>'}"
    )


def run_scenario(
    scenario: Scenario,
    device: Device,
    *,
    openhab_url: str,
    shim_url: str,
    artifacts_dir: Path,
    goldens_dir: Optional[Path] = None,
    driver_name: str = "null",
    dry_run: bool = False,
    update_goldens: bool = False,
    skip_events: bool = False,
    sdk_layout: Optional[SdkLayout] = None,
    prg: Optional[Path] = None,
    log: Optional[Log] = None,
) -> ScenarioResult:
    """Convenience wrapper around :class:`ScenarioRunner`."""
    return ScenarioRunner(
        scenario,
        device,
        openhab_url=openhab_url,
        shim_url=shim_url,
        artifacts_dir=artifacts_dir,
        goldens_dir=goldens_dir,
        driver_name=driver_name,
        dry_run=dry_run,
        update_goldens=update_goldens,
        skip_events=skip_events,
        sdk_layout=sdk_layout,
        prg=prg,
        log=log,
    ).run()
