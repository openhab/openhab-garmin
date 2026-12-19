"""Dry-run engine and reporting tests.

These exercise the engine end to end without Docker, openHAB, the shim or the
Connect IQ SDK: the null driver records the interaction, network-dependent
steps are skipped, and the reports are written. This is the coverage that keeps
scenario wiring and reporting honest without needing Wine or a display.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from typing import ClassVar, List, Sequence

import pytest

from e2e import cli
from e2e import engine
from e2e import reporting as reporting_module
from e2e.config import default_device_id, find_device
from e2e.contract import FAIL, PASS, run_contract, summary
from e2e.engine import run_scenario
from e2e.reporting import Report
from e2e.scenarios import find_scenario, parse_steps
from e2e.sim.null import NullDriver, png_bytes


def _run_dry(tmp_path: Path, scenario_name: str = "smoke/launch-and-poll"):
    scenario = find_scenario(scenario_name)
    device = find_device(default_device_id())
    messages = []
    result = run_scenario(
        scenario,
        device,
        openhab_url="http://openhab.invalid:8080",
        shim_url="http://shim.invalid:8080",
        artifacts_dir=tmp_path / "artifacts",
        goldens_dir=tmp_path / "goldens",
        dry_run=True,
        log=messages.append,
    )
    return scenario, result, messages


def test_dry_run_completes_without_network(tmp_path: Path) -> None:
    scenario, result, messages = _run_dry(tmp_path)
    assert result.status == "passed", result.failures
    assert result.dry_run is True
    assert result.requests == 0
    assert result.steps[0].action == "launch"
    assert any("dry-run" in message for message in messages)
    assert result.skipped_steps, "network-dependent steps must be reported as skipped, not passed"


def test_dry_run_records_a_screenshot_artifact(tmp_path: Path) -> None:
    _scenario, result, _messages = _run_dry(tmp_path)
    screenshots = [path for step in result.steps for path in step.artifacts]
    assert screenshots, "the screenshot step must produce an artifact"
    assert Path(screenshots[0]).is_file()


def test_dry_run_does_not_claim_a_golden_match(tmp_path: Path) -> None:
    _scenario, result, _messages = _run_dry(tmp_path)
    golden_steps = [step for step in result.steps if step.action == "assert"]
    assert golden_steps
    assert all(step.status != "failed" for step in golden_steps)
    assert any(step.status == "skipped" for step in golden_steps)


def test_report_writes_json_junit_and_markdown(tmp_path: Path) -> None:
    _scenario, result, _messages = _run_dry(tmp_path)
    report = Report()
    report.add(result)
    written = report.write_artifacts(tmp_path / "artifacts")

    document = json.loads(written["json"].read_text(encoding="utf-8"))
    assert document["counts"]["passed"] == 1
    assert document["results"][0]["scenario"] == "smoke/launch-and-poll"
    assert document["results"][0]["skipped_steps"]

    tree = ET.parse(written["junit"])
    root = tree.getroot()
    assert root.tag == "testsuites"
    assert root.find(".//testcase").get("name") == "launch-and-poll"

    markdown = written["markdown"].read_text(encoding="utf-8")
    assert "smoke/launch-and-poll" in markdown


def test_report_bundle_contains_the_result(tmp_path: Path) -> None:
    _scenario, result, _messages = _run_dry(tmp_path)
    report = Report()
    report.add(result)
    written = report.write_artifacts(tmp_path / "artifacts")
    bundle = written["bundle:smoke/launch-and-poll"]
    assert bundle.is_file()
    import zipfile

    with zipfile.ZipFile(bundle) as archive:
        assert "result.json" in archive.namelist()


def test_dry_run_passes_the_scenario_language_to_the_driver(
    tmp_path: Path, monkeypatch
) -> None:
    seen = {}

    class RecordingDriver(NullDriver):
        def start(self, device, settings, mode="ble", language="eng") -> None:
            seen["language"] = language
            super().start(device, settings, mode=mode, language=language)

    monkeypatch.setattr(engine, "create_driver", lambda *args, **kwargs: RecordingDriver())
    scenario = find_scenario("extended/localisation-sitemap-deu")
    result = run_scenario(
        scenario,
        find_device(default_device_id()),
        openhab_url="http://openhab.invalid:8080",
        shim_url="http://shim.invalid:8080",
        artifacts_dir=tmp_path / "artifacts",
        dry_run=True,
    )
    assert result.status == "passed", result.failures
    assert seen["language"] == "deu"


def test_a_driver_that_provisions_the_language_runs_it(
    tmp_path: Path, monkeypatch
) -> None:
    """Provisioning is per language: a measured index runs, an unmeasured one skips."""
    seen = {}

    class IndexDriver(NullDriver):
        name = "wine"

        def can_provision_language(self, language: str) -> bool:
            return language in ("eng", "deu")

        def start(self, device, settings, mode="ble", language="eng") -> None:
            seen["language"] = language
            super().start(device, settings, mode=mode, language=language)

    monkeypatch.setattr(engine, "create_driver", lambda *args, **kwargs: IndexDriver())
    scenario = find_scenario("extended/localisation-sitemap-deu")
    result = run_scenario(
        scenario,
        find_device(default_device_id()),
        openhab_url="http://openhab.invalid:8080",
        shim_url="http://shim.invalid:8080",
        artifacts_dir=tmp_path / "artifacts",
        dry_run=True,
    )
    assert result.status == "passed", result.failures
    assert seen["language"] == "deu"

    blocked = run_scenario(
        find_scenario("extended/localisation-sitemap-pol"),
        find_device(default_device_id()),
        openhab_url="http://openhab.invalid:8080",
        shim_url="http://shim.invalid:8080",
        artifacts_dir=tmp_path / "artifacts",
        dry_run=True,
    )
    assert blocked.status == "skipped"
    assert "language-scan" in blocked.skip_reason


def _result(scenario: str, status: str, profile: str):
    """A minimal ScenarioResult for report aggregation tests."""
    return reporting_module.ScenarioResult(
        scenario_id=scenario,
        name=scenario.split("/")[-1],
        suite=scenario.split("/")[0],
        tier="ui",
        device="fenix7",
        mode="ble",
        fixture="default",
        profile=profile,
        language="eng",
        source=scenario,
        status=status,
    )


class _QuietClient:
    """An openHAB/shim client that answers readiness without a network."""

    base_url = "http://shim.invalid:8080"

    def wait_ready(self, *args, **kwargs) -> None:
        return None

    def items(self):
        return []

    def sitemaps(self):
        return []

    def requests(self):
        return []

    def reset(self) -> None:
        return None

    def install_script(self, script) -> int:
        return 0

    def seed(self, items):
        return {}


class _Report:
    def __init__(self, profile: str) -> None:
        self.profile = profile

    def summary(self) -> str:
        return f"profile {self.profile}"


def test_a_scenario_for_another_profile_is_skipped_with_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Profiles are exclusive; a `dev` scenario on a `stable` stack is not a failure."""
    monkeypatch.setattr(engine, "OpenHabClient", lambda url: _QuietClient())
    monkeypatch.setattr(engine, "ShimClient", lambda url: _QuietClient())
    monkeypatch.setattr(engine, "create_driver", lambda *a, **k: NullDriver())
    monkeypatch.setattr(
        engine.fixtures_module,
        "detect_profile",
        lambda openhab, **kwargs: (
            "stable",
            {"stable": (0, 0), "dev": (0, 1)},
        ),
    )
    scenario = find_scenario("regression/dev-profile-command-confirmation")
    result = run_scenario(
        scenario,
        find_device(default_device_id()),
        openhab_url="http://openhab.invalid:8080",
        shim_url="http://shim.invalid:8080",
        artifacts_dir=tmp_path / "artifacts",
        driver_name="null",
    )

    assert result.status == "skipped"
    assert "needs the 'dev' openHAB profile" in result.skip_reason
    assert "serves 'stable'" in result.skip_reason
    assert "COMPOSE_PROFILES=dev" in result.skip_reason
    assert "one run per profile" in result.skip_reason
    assert result.steps == [], "a skipped scenario runs no steps"
    assert result.profile == "dev"


def test_a_scenario_for_the_running_profile_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine, "OpenHabClient", lambda url: _QuietClient())
    monkeypatch.setattr(engine, "ShimClient", lambda url: _QuietClient())
    monkeypatch.setattr(engine, "create_driver", lambda *a, **k: NullDriver())
    monkeypatch.setattr(
        engine.fixtures_module,
        "detect_profile",
        lambda openhab, **kwargs: ("stable", {"stable": (0, 0)}),
    )
    monkeypatch.setattr(
        engine.fixtures_module,
        "verify",
        lambda openhab, profile, **kwargs: _Report(profile),
    )
    scenario = find_scenario("smoke/launch-and-poll")
    result = run_scenario(
        scenario,
        find_device(default_device_id()),
        openhab_url="http://openhab.invalid:8080",
        shim_url="http://shim.invalid:8080",
        artifacts_dir=tmp_path / "artifacts",
        driver_name="null",
    )

    assert result.status != "skipped"
    assert result.skip_reason == ""
    assert result.steps, "the scenario's steps ran"


def test_a_scope_entry_covered_only_by_a_skipped_scenario_is_named_not_counted() -> None:
    """A dev-only scenario that was skipped must not look like coverage."""
    report = Report()
    report.add(_result("smoke/launch-and-poll", "passed", "stable"))
    report.add(_result("regression/dev-profile-command-confirmation", "skipped", "dev"))

    unverified = report.unverified_scope()
    assert unverified, "the dev-only entries are named"
    # `commands.confirmation` (or whatever the dev scenario covers) must be there
    # and must not be claimed by the passing scenario.
    assert any("command" in entry or "confirm" in entry for entry in unverified)
    assert "not exercised by this run" in report.unverified_summary()
    assert "none" not in report.unverified_summary()


def test_the_report_states_which_profiles_a_run_covered() -> None:
    report = Report()
    report.add(_result("smoke/launch-and-poll", "passed", "stable"))
    report.add(_result("regression/dev-profile-command-confirmation", "skipped", "dev"))

    assert report.profiles() == {"covered": ["stable"], "skipped": ["dev"]}
    assert "profiles covered: stable" in report.profiles_summary()
    assert "one run per profile" in report.profiles_summary()
    document = report.to_document() if hasattr(report, "to_document") else None
    assert document is None or document["profiles"]["skipped"] == ["dev"]


def test_language_that_cannot_be_provisioned_is_reported_as_skipped(
    tmp_path: Path, monkeypatch
) -> None:
    class NoLanguageDriver(NullDriver):
        name = "wine"
        provisions_language = False

    monkeypatch.setattr(engine, "create_driver", lambda *args, **kwargs: NoLanguageDriver())
    scenario = find_scenario("extended/localisation-sitemap-deu")
    messages = []
    result = run_scenario(
        scenario,
        find_device(default_device_id()),
        openhab_url="http://openhab.invalid:8080",
        shim_url="http://shim.invalid:8080",
        artifacts_dir=tmp_path / "artifacts",
        dry_run=True,
        log=messages.append,
    )
    assert result.status == "skipped"
    assert "cannot be provisioned" in result.skip_reason
    assert any("SKIPPED" in message for message in messages)
    assert result.steps == [], "a blocked run must not pretend to have executed steps"


def test_runtime_errors_from_the_simulator_log_reach_the_report(
    tmp_path: Path, monkeypatch
) -> None:
    class Entry:
        def __init__(self, kind: str, label: str) -> None:
            self.kind = kind
            self.label = label

        def to_document(self) -> dict:
            return {"kind": self.kind, "label": self.label, "message": ""}

    class RuntimeErrorDriver(NullDriver):
        name = "wine"

        def runtime_errors(self):
            return (Entry("symbol-not-found", "build/device mismatch"),)

    monkeypatch.setattr(engine, "create_driver", lambda *args, **kwargs: RuntimeErrorDriver())
    scenario = find_scenario("smoke/launch-and-poll")
    result = run_scenario(
        scenario,
        find_device(default_device_id()),
        openhab_url="http://openhab.invalid:8080",
        shim_url="http://shim.invalid:8080",
        artifacts_dir=tmp_path / "artifacts",
        dry_run=True,
    )
    assert result.status == "passed"
    assert result.runtime_errors == [
        {"kind": "symbol-not-found", "label": "build/device mismatch", "message": ""}
    ]

    report = Report()
    report.add(result)
    written = report.write_artifacts(tmp_path / "report")
    markdown = written["markdown"].read_text(encoding="utf-8")
    assert "simulator log: symbol-not-found" in markdown
    junit = written["junit"].read_text(encoding="utf-8")
    assert "symbol-not-found" in junit
    document = json.loads(written["json"].read_text(encoding="utf-8"))
    assert document["results"][0]["runtime_errors"][0]["kind"] == "symbol-not-found"


def test_null_driver_contract_passes(tmp_path: Path) -> None:
    cases = run_contract(NullDriver(), tmp_path / "contract")
    counts = summary(cases)
    assert counts[FAIL] == 0
    assert counts[PASS] >= 10


class _ScriptedEventsDriver(NullDriver):
    """Null driver with a fixed console stream, for assertion-plumbing tests."""

    supports_events: ClassVar[bool] = True

    def __init__(self, lines: Sequence[str], **kwargs: object) -> None:
        super().__init__(**kwargs)
        self._lines: List[str] = list(lines)

    def events(self) -> Sequence[str]:
        return list(self._lines)


#: A critical error was raised and presented, then dismissed by the recovery.
DISMISSED_ERROR_VIEW = (
    "E2E:LANGUAGE;code=eng",
    "E2E:VIEW;category=sitemap;view=LoadingView;depth=1",
    "E2E:ERROR;kind=critical;id=communication.sitemap;code=404;source=sitemap",
    "E2E:ERRORVIEW;id=S:-104;code=-",
    "E2E:VIEW;category=error;view=ErrorView;depth=1",
    "E2E:VIEW;category=sitemap;view=HomepageMenu;depth=1",
)

#: The error view is still on screen; polling continues behind it.
UNDISMISSED_ERROR_VIEW = (
    "E2E:VIEW;category=sitemap;view=LoadingView;depth=1",
    "E2E:ERRORVIEW;id=S:-104;code=-",
    "E2E:VIEW;category=error;view=ErrorView;depth=1",
)

#: A healthy run: no error view at all.
CLEAN_TRACE = ("E2E:VIEW;category=sitemap;view=HomepageMenu;depth=1",)


def _run_assert(tmp_path: Path, monkeypatch, lines: Sequence[str], **params: object):
    """Run a launch plus one assert step against a scripted trace."""
    scenario = find_scenario("smoke/launch-and-poll")
    steps = parse_steps(
        [{"action": "launch"}, {"action": "assert", **params}],
        "test",
    )
    monkeypatch.setattr(
        engine, "create_driver", lambda *args, **kwargs: _ScriptedEventsDriver(lines)
    )
    return run_scenario(
        replace(scenario, steps=steps),
        find_device(default_device_id()),
        openhab_url="http://openhab.invalid:8080",
        shim_url="http://shim.invalid:8080",
        artifacts_dir=tmp_path / "artifacts",
        dry_run=True,
    )


def test_recovery_assertion_passes_when_the_error_view_was_dismissed(
    tmp_path: Path, monkeypatch
) -> None:
    result = _run_assert(tmp_path, monkeypatch, DISMISSED_ERROR_VIEW, no_error_view=True)
    assert result.status == "passed", result.failures
    assert result.steps[-1].status == "passed"
    assert "current view: sitemap" in result.steps[-1].message


def test_recovery_assertion_fails_when_the_error_view_is_still_shown(
    tmp_path: Path, monkeypatch
) -> None:
    result = _run_assert(tmp_path, monkeypatch, UNDISMISSED_ERROR_VIEW, no_error_view=True)
    assert result.status == "failed"
    assert any("category=error" in failure for failure in result.failures)


def test_current_error_view_assertion_passes_while_it_is_shown(
    tmp_path: Path, monkeypatch
) -> None:
    result = _run_assert(tmp_path, monkeypatch, UNDISMISSED_ERROR_VIEW, no_error_view=False)
    assert result.status == "passed", result.failures


def test_current_error_view_assertion_fails_when_it_never_appeared(
    tmp_path: Path, monkeypatch
) -> None:
    result = _run_assert(tmp_path, monkeypatch, CLEAN_TRACE, no_error_view=False)
    assert result.status == "failed"
    assert any(
        "expected the current view to be the error view" in failure
        for failure in result.failures
    )


def test_history_assertion_fails_for_a_dismissed_error_view(
    tmp_path: Path, monkeypatch
) -> None:
    result = _run_assert(tmp_path, monkeypatch, DISMISSED_ERROR_VIEW, never_error_view=True)
    assert result.status == "failed"
    assert any("ERRORVIEW" in failure for failure in result.failures)


def test_history_assertion_passes_without_an_error_view(tmp_path: Path, monkeypatch) -> None:
    result = _run_assert(tmp_path, monkeypatch, CLEAN_TRACE, never_error_view=True)
    assert result.status == "passed", result.failures


def test_png_helper_produces_a_valid_header() -> None:
    data = png_bytes(2, 2)
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert int.from_bytes(data[16:20], "big") == 2
    assert int.from_bytes(data[20:24], "big") == 2


def test_failure_is_reported_for_an_unknown_settings_fixture(tmp_path: Path) -> None:
    scenario = find_scenario("smoke/launch-and-poll")
    # A scenario object is frozen; rebuild it with a broken fixture reference to
    # assert the engine reports the problem instead of crashing.
    broken = replace(scenario, fixture="does-not-exist")
    result = run_scenario(
        broken,
        find_device(default_device_id()),
        openhab_url="http://openhab.invalid:8080",
        shim_url="http://shim.invalid:8080",
        artifacts_dir=tmp_path / "artifacts",
        dry_run=True,
    )
    assert result.status == "failed"
    assert any("unknown settings fixture" in failure for failure in result.failures)


# ---------------------------------------------------------------------------
# golden capture capability (decided by the font pack, not the driver name)
# ---------------------------------------------------------------------------

def _font_pack(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "FNT_TEST_0.cft").write_text("face", encoding="utf-8")
    (path / "FNT_TEST_0.md5").write_text("hash", encoding="utf-8")
    return path


def test_update_goldens_is_refused_without_device_fonts(tmp_path, monkeypatch, capsys) -> None:
    """A capture from a crashed render must never become the baseline."""
    absent = tmp_path / "absent"
    monkeypatch.setenv("GARMIN_FONTS_DIR", str(absent))

    code = cli.main(["run", "smoke/launch-and-poll", "--update-goldens"])

    captured = capsys.readouterr()
    assert code == cli.EXIT_CONFIG
    assert "no Connect IQ device fonts" in captured.err
    assert str(absent) in captured.err
    assert "Invalid Font Specified" in captured.err


def test_update_goldens_passes_the_font_gate_with_a_pack(tmp_path, monkeypatch, capsys) -> None:
    """With a pack in place the capability is available to every driver."""
    pack = _font_pack(tmp_path / "fonts")
    monkeypatch.setenv("GARMIN_FONTS_DIR", str(pack))
    calls: List[str] = []

    def stub_layout():
        calls.append("layout")
        raise cli.SdkError("sdk stub for the test")

    monkeypatch.setattr(cli, "load_layout", stub_layout)

    code = cli.main(["run", "smoke/launch-and-poll", "--update-goldens"])

    captured = capsys.readouterr()
    assert calls == ["layout"], "the run must reach the SDK stage, so the font gate passed"
    assert "no Connect IQ device fonts" not in captured.err
    assert "sdk stub for the test" in captured.err
    assert code == cli.EXIT_CONFIG


# ---------------------------------------------------------------------------
# golden guards: the wrong state must never become a baseline
# ---------------------------------------------------------------------------

def _runner_with_view(tmp_path: Path, *lines: str):
    """A ScenarioRunner whose trace reports the given console lines."""
    from e2e.trace import TraceLog

    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.log = lambda message: None
    trace = TraceLog(lambda: list(lines))
    trace.poll()

    class _Ctx:
        pass

    context = _Ctx()
    context.trace = trace
    context.driver = _NullWithEvents()
    context.skip_events = False
    context.dry_run = False
    context.remaining = lambda: 1.0
    return runner, context


class _NullWithEvents(NullDriver):
    """The dry-run driver, but claiming an event stream so the guard runs."""

    supports_events = True


GLANCE = "E2E:VIEW;category=glance;view=GlanceSitemapView;depth=1"
MENU = "E2E:VIEW;category=sitemap;view=HomepageMenu;depth=1"
LOADING = "E2E:VIEW;category=sitemap;view=LoadingView;depth=1"
ERROR = "E2E:VIEW;category=error;view=ErrorView;depth=1"


def test_golden_guard_rejects_the_glance(tmp_path: Path) -> None:
    runner, context = _runner_with_view(tmp_path, GLANCE)
    expect = {"category": "sitemap", "view": "HomepageMenu"}
    with pytest.raises(engine.AssertionFailure) as error:
        runner._require_view(context, expect, "homepage")
    message = str(error.value)
    assert "GlanceSitemapView" in message
    assert "must never become the baseline" in message


def test_golden_guard_rejects_a_loading_view(tmp_path: Path) -> None:
    runner, context = _runner_with_view(tmp_path, LOADING)
    with pytest.raises(engine.AssertionFailure) as error:
        runner._require_view(context, {"category": "sitemap", "view": "HomepageMenu"},
                             "homepage")
    assert "LoadingView" in str(error.value)


def test_golden_guard_accepts_the_expected_view(tmp_path: Path) -> None:
    runner, context = _runner_with_view(tmp_path, GLANCE, MENU)
    runner._require_view(context, {"category": "sitemap", "view": "HomepageMenu"},
                         "homepage")


def test_golden_guard_refuses_without_any_view(tmp_path: Path) -> None:
    runner, context = _runner_with_view(tmp_path, "E2E:LANGUAGE;code=eng")
    with pytest.raises(engine.AssertionFailure) as error:
        runner._require_view(context, {"category": "sitemap"}, "homepage")
    assert "no E2E:VIEW event" in str(error.value)


def test_golden_guard_matches_a_category_only_expectation(tmp_path: Path) -> None:
    runner, context = _runner_with_view(tmp_path, LOADING)
    runner._require_view(context, {"category": "sitemap"}, "homepage")


# ---------------------------------------------------------------------------
# paint guard: a capture of the glance must never become a baseline (#451)
# ---------------------------------------------------------------------------

class _GlanceMeasuredDriver(_NullWithEvents):
    """The dry-run driver, claiming screenshots and a scripted glance delta."""

    supports_screenshots = True

    def __init__(self, difference) -> None:
        super().__init__()
        self.difference = difference
        self.paint_gate_threshold = 2000

    def glance_difference(self, capture: Path):
        return self.difference


def _golden_step(expect_category: str = "sitemap"):
    from e2e.scenarios import Step

    expect = {"category": expect_category}
    if expect_category != "error":
        expect["view"] = "HomepageMenu"
    return Step(
        index=1,
        action="assert",
        params={
            "golden": {
                "name": "homepage",
                "expect": expect,
                "min_ink_components": 10,
                "max_diff_ratio": 0.002,
            }
        },
    )


def _golden_context(tmp_path: Path, difference, *, lines=(GLANCE, MENU)):
    """A runner and context whose capture is ``difference`` px from the glance."""
    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.log = lambda message: None
    runner.driver_name = "native"
    driver = _GlanceMeasuredDriver(difference)
    from e2e.trace import TraceLog

    trace = TraceLog(lambda: list(lines))
    trace.poll()
    actual = tmp_path / "actual.png"
    actual.write_bytes(b"capture")

    class _Ctx:
        pass

    context = _Ctx()
    context.screenshots = {"homepage": actual}
    context.goldens_dir = tmp_path / "goldens"
    context.device = type("Device", (), {"id": "fenix7"})()
    context.driver = driver
    context.trace = trace
    context.skip_events = False
    context.dry_run = False
    context.update_goldens = True
    context.remaining = lambda: 1.0
    context.workdir = tmp_path
    return runner, context, actual


def _stub_golden_pixels(monkeypatch: pytest.MonkeyPatch, differing: int = 0) -> None:
    """Replace the ImageMagick calls a golden comparison would make."""
    monkeypatch.setattr(engine, "require_fonts", lambda: None)
    monkeypatch.setattr(
        engine.assertions, "screen_content_problem", lambda *a, **k: None
    )
    monkeypatch.setattr(engine.assertions, "image_size", lambda path: (446, 607))
    monkeypatch.setattr(
        engine.assertions, "diff_pixels", lambda actual, golden: differing
    )


def test_update_goldens_refuses_a_capture_of_the_glance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, context, _actual = _golden_context(tmp_path, 749)
    _stub_golden_pixels(monkeypatch)

    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_assert(_golden_step(), context)

    message = str(error.value)
    assert "749" in message, "the capture-vs-glance pixels must be named"
    assert "2000" in message, "the paint gate's threshold must be named"
    assert "app had not painted" in message
    golden = context.goldens_dir / "fenix7" / "homepage.png"
    assert not golden.exists(), "an unpainted capture must not be written"


def test_update_goldens_writes_a_capture_past_the_painted_margin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, context, actual = _golden_context(tmp_path, 4244)
    _stub_golden_pixels(monkeypatch)

    status, message, _artifacts = runner._do_assert(_golden_step(), context)

    assert status == "passed"
    golden = context.goldens_dir / "fenix7" / "homepage.png"
    assert golden.is_file(), "a painted capture is written"
    assert golden.read_bytes() == actual.read_bytes()
    assert "updated" in message


def test_update_goldens_allows_a_directly_shown_error_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A small device's error view sits ~1132 px from the glance (#446)."""
    runner, context, _actual = _golden_context(
        tmp_path, 1132, lines=(GLANCE, ERROR)
    )
    _stub_golden_pixels(monkeypatch)

    status, _message, _artifacts = runner._do_assert(
        _golden_step("error"), context
    )

    assert status == "passed"
    assert (context.goldens_dir / "fenix7" / "homepage.png").is_file()


def test_a_failed_golden_assertion_says_the_app_never_painted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, context, _actual = _golden_context(tmp_path, 749)
    context.update_goldens = False
    golden = context.goldens_dir / "fenix7" / "homepage.png"
    golden.parent.mkdir(parents=True)
    golden.write_bytes(b"golden")
    _stub_golden_pixels(monkeypatch, differing=1162)

    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_assert(_golden_step(), context)

    message = str(error.value)
    assert "749" in message
    assert "2000" in message
    assert "app had not painted" in message
    assert "re-capture" not in message, "an unpainted screen is not re-captured"


def test_a_painted_capture_that_matches_is_not_called_unpainted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, context, _actual = _golden_context(tmp_path, 4244)
    context.update_goldens = False
    golden = context.goldens_dir / "fenix7" / "homepage.png"
    golden.parent.mkdir(parents=True)
    golden.write_bytes(b"golden")
    _stub_golden_pixels(monkeypatch, differing=0)

    status, message, _artifacts = runner._do_assert(_golden_step(), context)

    assert status == "passed"
    assert "matches" in message


def test_a_wine_golden_step_is_skipped_with_a_visible_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Wine run is behavioural only: the golden is waived, never silently passed."""
    runner, context, actual = _golden_context(tmp_path, 4244)
    runner.driver_name = "wine"
    context.driver.supports_screenshots = True
    _stub_golden_pixels(monkeypatch)

    status, message, artifacts = runner._do_assert(_golden_step(), context)

    assert status == "skipped"
    assert "skipped (goldens are captured on the native driver" in message
    assert "wine has different window chrome" in message
    assert artifacts == [], "a waived golden produces no pixel artifact"
    golden = context.goldens_dir / "fenix7" / "homepage.png"
    assert not golden.exists(), "a Wine capture must never be written as a golden"

# ---------------------------------------------------------------------------
# content guard: an unpainted window must never become a baseline
# ---------------------------------------------------------------------------

def _pgm_bytes(width: int, height: int, blobs) -> bytes:
    pixels = bytearray([255] * (width * height))
    for x0, y0, w, h in blobs:
        for y in range(y0, y0 + h):
            for x in range(x0, x0 + w):
                pixels[y * width + x] = 0
    return b"P5\n%d %d\n255\n" % (width, height) + bytes(pixels)


def test_parse_pgm_reads_a_binary_image() -> None:
    from e2e.assertions import parse_pgm

    assert parse_pgm(b"P5\n3 2\n255\n" + bytes(range(6))) == (3, 2, bytes(range(6)))
    assert parse_pgm(b"P2\n3 2\n255\n0 0 0") is None


def test_ink_components_counts_blobs_not_pixels() -> None:
    from e2e.assertions import ink_components

    data = _pgm_bytes(40, 40, [(2, 2, 3, 3), (10, 10, 3, 3), (20, 20, 4, 4)])
    width, height, pixels = 40, 40, data.split(b"\n", 3)[3]
    assert ink_components(width, height, pixels) == 3


def test_ink_components_ignores_specks() -> None:
    from e2e.assertions import ink_components

    data = _pgm_bytes(40, 40, [(2, 2, 1, 1), (10, 10, 1, 2)])
    width, height, pixels = 40, 40, data.split(b"\n", 3)[3]
    assert ink_components(width, height, pixels) == 0


def test_a_blank_window_fails_the_content_guard(monkeypatch) -> None:
    from e2e.assertions import screen_content_problem

    # The guard shells out to ImageMagick, which CI does not install; patch the
    # lookup so the injected runner is used (see the "absent" test below).
    monkeypatch.setattr("e2e.assertions.shutil.which", lambda name: f"/usr/bin/{name}")
    blank = _pgm_bytes(60, 60, [])
    problem = screen_content_problem(
        Path("blank.png"), 40, runner=lambda command: blank
    )
    assert problem is not None
    assert "must never become a baseline" in problem


def test_a_rendered_window_passes_the_content_guard(monkeypatch) -> None:
    from e2e.assertions import screen_content_problem

    monkeypatch.setattr("e2e.assertions.shutil.which", lambda name: f"/usr/bin/{name}")
    blobs = [(4 * i, 20, 3, 6) for i in range(12)]
    rendered = _pgm_bytes(60, 60, blobs)
    assert (
        screen_content_problem(Path("menu.png"), 10, runner=lambda command: rendered)
        is None
    )


def test_the_content_guard_is_absent_without_imagemagick(monkeypatch) -> None:
    from e2e.assertions import screen_content_problem

    monkeypatch.setattr("e2e.assertions.shutil.which", lambda name: None)
    assert screen_content_problem(Path("x.png"), 40) is None

# ---------------------------------------------------------------------------
# wait_for_view dispatch
# ---------------------------------------------------------------------------

def test_wait_for_view_returns_when_the_menu_appears(tmp_path: Path) -> None:
    from e2e.scenarios import Step

    runner, context = _runner_with_view(tmp_path, GLANCE, MENU)
    context.skip_events = False
    context.remaining = lambda: 5.0
    step = Step(index=1, action="wait_for_view",
                params={"category": "sitemap", "view": "HomepageMenu"})
    status, message, _artifacts = runner._do_wait_for_view(step, context)
    assert status == "passed"
    assert "HomepageMenu" in message


def test_wait_for_view_fails_when_the_menu_never_appears(tmp_path: Path) -> None:
    from e2e.scenarios import Step

    runner, context = _runner_with_view(tmp_path, GLANCE)
    context.skip_events = False
    context.remaining = lambda: 0.0
    step = Step(index=1, action="wait_for_view",
                params={"category": "sitemap", "view": "HomepageMenu"})
    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_wait_for_view(step, context)
    assert "did not show a view" in str(error.value)


def test_wait_for_view_is_skipped_without_an_event_stream(tmp_path: Path) -> None:
    from e2e.scenarios import Step
    from e2e.sim.null import NullDriver

    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)

    class _Ctx:
        trace = None
        driver = NullDriver()
        skip_events = False

    step = Step(index=1, action="wait_for_view", params={"category": "sitemap"})
    status, message, _artifacts = runner._do_wait_for_view(step, _Ctx())
    assert status == "skipped"
    assert "no console event stream" in message


# ---------------------------------------------------------------------------
# focus: address a row by label instead of by a press count
# ---------------------------------------------------------------------------

def _focus_line(label, index=0, kind="Frame", view="HomepageMenu", depth=1,
                source="platform") -> str:
    return (
        f"E2E:FOCUS;view={view};depth={depth};index={index};kind={kind}"
        f";label={label};source={source}"
    )


class _ScriptedFocusDriver(NullDriver):
    """A null driver that answers each scroll press with scripted trace lines."""

    name = "scripted-focus"
    supports_events = True

    def __init__(self, lines, after_press=()) -> None:
        super().__init__()
        self.lines = list(lines)
        self._after_press = [list(batch) for batch in after_press]
        self.presses: List[tuple] = []

    def events(self):
        return list(self.lines)

    def press(self, button, count=1):
        self.presses.append((button.value, count))
        if self._after_press:
            self.lines.extend(self._after_press.pop(0))


def _focus_context(tmp_path: Path, lines, after_press=(), **overrides):
    """A runner and a context whose driver answers presses with FOCUS lines."""
    from e2e.trace import TraceLog

    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.log = lambda message: None
    driver = _ScriptedFocusDriver(lines, after_press)
    trace = TraceLog(driver.events)
    trace.poll()

    class _Ctx:
        pass

    context = _Ctx()
    context.trace = trace
    context.driver = driver
    context.skip_events = False
    context.dry_run = False
    context.remaining = lambda: 1.0
    for key, value in overrides.items():
        setattr(context, key, value)
    return runner, context


def _focus_step(**params):
    from e2e.scenarios import Step

    return Step(index=1, action="focus", params=params)


def test_focus_does_not_press_when_the_row_is_already_focused(tmp_path: Path) -> None:
    runner, context = _focus_context(tmp_path, [_focus_line("Player", index=1)])
    status, message, _artifacts = runner._do_focus(
        _focus_step(view="HomepageMenu", label="Player"), context
    )
    assert status == "passed"
    assert "label=Player" in message
    assert context.driver.presses == []


def test_focus_scrolls_until_the_label_matches(tmp_path: Path) -> None:
    runner, context = _focus_context(
        tmp_path,
        [_focus_line("Switches", index=0)],
        after_press=[
            [_focus_line("Player", index=1)],
        ],
    )
    status, message, _artifacts = runner._do_focus(
        _focus_step(view="HomepageMenu", label="Player"), context
    )
    assert status == "passed"
    assert "label=Player" in message
    assert "after 1 press" in message
    # Only a scroll key is ever re-issued, and only one press was needed.
    assert context.driver.presses == [("DOWN", 1)]


def test_focus_can_scroll_up(tmp_path: Path) -> None:
    runner, context = _focus_context(
        tmp_path,
        [_focus_line("Empty", index=3)],
        after_press=[[_focus_line("Player", index=1)]],
    )
    status, _message, _artifacts = runner._do_focus(
        _focus_step(view="HomepageMenu", label="Player", button="UP"), context
    )
    assert status == "passed"
    assert context.driver.presses == [("UP", 1)]


def test_focus_matches_by_kind_and_position_too(tmp_path: Path) -> None:
    runner, context = _focus_context(
        tmp_path, [_focus_line("Switches", index=3, kind="Switch")]
    )
    status, _message, _artifacts = runner._do_focus(
        _focus_step(view="HomepageMenu", kind="Switch", index=3), context
    )
    assert status == "passed"
    assert context.driver.presses == []


def test_focus_fails_with_the_rows_it_actually_saw(tmp_path: Path) -> None:
    runner, context = _focus_context(
        tmp_path,
        [_focus_line("Switches", index=0)],
        after_press=[
            [_focus_line("Player", index=1)],
            [_focus_line("Nested", index=2)],
        ],
    )
    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_focus(
            _focus_step(
                view="HomepageMenu", label="Empty", max_presses=2, timeout_ms=100
            ),
            context,
        )
    message = str(error.value)
    # The expectation, and every row that was walked past, are named.
    assert "could not focus view=HomepageMenu label=Empty" in message
    assert "2 DOWN press(es) ran out" in message
    assert "label=Switches" in message
    assert "label=Player" in message
    assert "label=Nested" in message
    assert "elements seen: Frame(Switches), Frame(Player), Frame(Nested)" in message


def test_focus_fails_when_the_app_never_reports_a_row(tmp_path: Path) -> None:
    runner, context = _focus_context(
        tmp_path, ["E2E:VIEW;category=sitemap;view=HomepageMenu;depth=1"]
    )
    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_focus(
            _focus_step(view="HomepageMenu", label="Player", timeout_ms=100), context
        )
    message = str(error.value)
    assert "reported no focused element for view=HomepageMenu" in message
    assert "no press was placed" in message
    assert context.driver.presses == []


def test_focus_does_not_use_a_stale_row_from_a_previous_page(tmp_path: Path) -> None:
    # The Player page was shown earlier and its rows are still in the log, but
    # the homepage is on screen now: a step that wants a PageMenu row must wait
    # for the page to be pushed again, never press on the old row.
    runner, context = _focus_context(
        tmp_path,
        [
            "E2E:VIEW;category=sitemap;view=PageMenu;depth=2",
            _focus_line("Toggle Switch", index=0, kind="Switch", view="PageMenu", depth=2),
            "E2E:VIEW;category=sitemap;view=HomepageMenu;depth=1",
            _focus_line("Player", index=1),
        ],
    )
    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_focus(
            _focus_step(view="PageMenu", label="Audio", timeout_ms=100), context
        )
    assert "no focused element for view=PageMenu" in str(error.value)
    assert context.driver.presses == []


def test_focus_ignores_the_earlier_appearance_of_the_same_view(tmp_path: Path) -> None:
    # The homepage is shown again after a pop and reports Switches. The Player
    # row it reported before the page was pushed must not satisfy the step.
    runner, context = _focus_context(
        tmp_path,
        [
            "E2E:VIEW;category=sitemap;view=HomepageMenu;depth=1",
            _focus_line("Player", index=1),
            "E2E:VIEW;category=sitemap;view=PageMenu;depth=2",
            _focus_line("Audio", index=0, kind="Switch", view="PageMenu", depth=2),
            "E2E:VIEW;category=sitemap;view=HomepageMenu;depth=1",
            _focus_line("Switches", index=0),
        ],
        after_press=[[_focus_line("Player", index=1)]],
    )
    status, message, _artifacts = runner._do_focus(
        _focus_step(view="HomepageMenu", label="Player"), context
    )
    assert status == "passed"
    assert "after 1 press" in message
    assert context.driver.presses == [("DOWN", 1)]


def test_focus_does_not_treat_another_menus_focus_as_current(tmp_path: Path) -> None:
    # The newest FOCUS belongs to a page that was just pushed; the homepage has
    # not painted yet, so nothing may be pressed on the strength of it.
    runner, context = _focus_context(
        tmp_path,
        [_focus_line("Audio", index=0, kind="Switch", view="PageMenu", depth=2)],
    )
    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_focus(
            _focus_step(view="HomepageMenu", label="Player", timeout_ms=100), context
        )
    assert "for view=HomepageMenu" in str(error.value)
    assert context.driver.presses == []


def test_focus_reports_a_press_that_produced_no_focus_event(tmp_path: Path) -> None:
    runner, context = _focus_context(tmp_path, [_focus_line("Switches", index=0)])
    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_focus(
            _focus_step(view="HomepageMenu", label="Empty", max_presses=1, timeout_ms=100),
            context,
        )
    message = str(error.value)
    assert "1 of them produced no FOCUS event" in message
    assert "may not have been delivered" in message
    # The scroll key was re-issued, bounded by max_presses, and never ENTER.
    assert context.driver.presses == [("DOWN", 1)]


def test_focus_names_focus_seen_for_another_menu(tmp_path: Path) -> None:
    # The app is reporting focus, just not for the menu this step expects: that
    # is a push/pop timing problem, not a dormant focus API.
    runner, context = _focus_context(
        tmp_path,
        [_focus_line("Audio", index=0, kind="Switch", view="PageMenu", depth=2)],
    )
    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_focus(
            _focus_step(view="HomepageMenu", label="Player", timeout_ms=100), context
        )
    message = str(error.value)
    assert "no FOCUS event for view=HomepageMenu" in message
    assert "reported focus elsewhere" in message
    assert "focus seen per view: PageMenu x1" in message
    assert "focus in PageMenu: E2E:FOCUS;view=PageMenu" in message


def test_focus_says_when_only_the_baseline_was_never_left(tmp_path: Path) -> None:
    # Only index 0 was ever reported: the platform is not reporting movement, so
    # no press could be aimed. That is a different defect from "no focus at all".
    runner, context = _focus_context(
        tmp_path,
        [_focus_line("Switches", index=0)],
    )
    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_focus(
            _focus_step(view="HomepageMenu", label="Empty", max_presses=1, timeout_ms=100),
            context,
        )
    message = str(error.value)
    assert "focus movement: only E2E:FOCUS;view=HomepageMenu;depth=1;index=0" in message
    assert "isFocused() is dormant on some devices" in message


def test_focus_is_skipped_in_a_dry_run(tmp_path: Path) -> None:
    runner, context = _focus_context(tmp_path, [], dry_run=True)
    status, message, _artifacts = runner._do_focus(
        _focus_step(view="HomepageMenu", label="Player"), context
    )
    assert status == "skipped"
    assert "would focus" in message
    assert context.driver.presses == []


def test_focus_refuses_to_navigate_blind_with_skip_events(tmp_path: Path) -> None:
    runner, context = _focus_context(tmp_path, [], skip_events=True)
    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_focus(_focus_step(label="Player"), context)
    assert "--skip-events" in str(error.value)
    assert context.driver.presses == []


def test_focus_refuses_a_driver_without_an_event_stream(tmp_path: Path) -> None:
    runner, context = _focus_context(tmp_path, [], trace=None)
    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_focus(_focus_step(label="Player"), context)
    assert "no console event stream" in str(error.value)
    assert "never press on a row it cannot see" in str(error.value)
    assert context.driver.presses == []


def test_preflight_rejects_focus_on_a_touch_only_device() -> None:
    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.device = find_device("venu3")
    steps = parse_steps(
        [{"action": "launch"}, {"action": "focus", "label": "Player"}], "test"
    )
    runner.scenario = replace(
        find_scenario("extended/localisation-glyphs-eng"), steps=steps
    )
    with pytest.raises(engine.ConfigError) as error:
        runner._preflight()
    assert "scrolls the highlight" in str(error.value)


def test_assert_focus_passes_for_the_focused_row(tmp_path: Path, monkeypatch) -> None:
    result = _run_assert(
        tmp_path,
        monkeypatch,
        [_focus_line("Player", index=1)],
        focus={"view": "HomepageMenu", "label": "Player"},
    )
    assert result.steps[-1].status == "passed"
    assert "label=Player" in result.steps[-1].message


def test_assert_focus_names_the_expected_and_the_focused_row(
    tmp_path: Path, monkeypatch
) -> None:
    result = _run_assert(
        tmp_path,
        monkeypatch,
        [_focus_line("Nested", index=2)],
        focus={"view": "HomepageMenu", "label": "Player"},
    )
    assert result.steps[-1].status == "failed"
    message = result.steps[-1].message
    assert "expected the focused element to match view=HomepageMenu label=Player" in message
    assert "the focused element is E2E:FOCUS;view=HomepageMenu;depth=1;index=2" in message
    assert "label=Nested" in message


def test_assert_focus_fails_when_no_row_was_ever_reported(
    tmp_path: Path, monkeypatch
) -> None:
    result = _run_assert(
        tmp_path,
        monkeypatch,
        ["E2E:VIEW;category=sitemap;view=HomepageMenu;depth=1"],
        focus={"label": "Player"},
    )
    assert result.steps[-1].status == "failed"
    assert "no FOCUS event" in result.steps[-1].message

# ---------------------------------------------------------------------------
# stable capture: VIEW is constructed, not painted
# ---------------------------------------------------------------------------

def test_stable_screenshot_waits_until_two_frames_agree(tmp_path, monkeypatch) -> None:
    from e2e.scenarios import Step

    runner, context = _runner_with_view(tmp_path, MENU)
    context.skip_events = False
    context.dry_run = False
    context.workdir = tmp_path
    context.remaining = lambda: 30.0

    frames = [b"frame-1", b"frame-2", b"frame-2"]
    seen: List[int] = []

    class _Driver(_NullWithEvents):
        supports_screenshots = True

        def screenshot(self, path):
            index = len(seen)
            seen.append(index)
            Path(path).write_bytes(frames[min(index, len(frames) - 1)])
            return Path(path)

    context.driver = _Driver()
    context.screenshots = {}
    monkeypatch.setattr("e2e.sim.wine.time.sleep", lambda seconds: None)
    monkeypatch.setattr(engine.time, "sleep", lambda seconds: None)

    diffs = {(b"frame-1", b"frame-2"): 5000, (b"frame-2", b"frame-2"): 0}
    monkeypatch.setattr(
        "e2e.assertions.diff_pixels",
        lambda a, b: diffs[(Path(a).read_bytes(), Path(b).read_bytes())],
    )
    monkeypatch.setattr("e2e.assertions.image_size", lambda path: (409, 600))

    step = Step(index=2, action="screenshot", params={"name": "homepage", "stable": True})
    status, message, artifacts = runner._do_screenshot(step, context)
    assert status == "passed"
    assert "stable frame" in message
    assert seen == [0, 1, 2], "two consecutive equal frames are required"
    assert Path(artifacts[0]).read_bytes() == b"frame-2"


def test_stable_screenshot_fails_when_the_screen_never_settles(tmp_path, monkeypatch) -> None:
    from e2e.scenarios import Step

    runner, context = _runner_with_view(tmp_path, MENU)
    context.dry_run = False
    context.workdir = tmp_path
    context.remaining = lambda: 0.0

    class _Driver(_NullWithEvents):
        supports_screenshots = True

        def screenshot(self, path):
            Path(path).write_bytes(b"jitter")
            return Path(path)

    context.driver = _Driver()
    monkeypatch.setattr(engine.time, "sleep", lambda seconds: None)
    monkeypatch.setattr("e2e.assertions.diff_pixels", lambda a, b: 999)

    step = Step(index=2, action="screenshot", params={"name": "homepage", "stable": True})
    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_screenshot(step, context)
    assert "never settled" in str(error.value)

def test_a_wait_for_view_failure_shows_the_app_state(tmp_path: Path) -> None:
    """Kept from `b9a11cb`: it named the cause of two failures in one run.

    Without the block, "the app did not show category=error" cannot be told apart from
    "the app crashed" and a wrong event kind stays invisible.
    """
    from e2e.scenarios import Step

    runner, context = _runner_with_view(tmp_path, LOADING)
    context.driver.events = lambda: (LOADING,)
    step = Step(index=1, action="wait_for_view", params={"category": "error", "timeout_ms": 50})

    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_wait_for_view(step, context)

    message = str(error.value)
    assert "app state: last view=sitemap/LoadingView" in message
    assert "app state: events: VIEW x1" in message


def test_a_press_with_no_app_input_names_how_many_presses_were_ignored() -> None:
    """Kept from `b9a11cb`: one line could not tell "one Return lost" from "two ignored".

    `press ... expect: input` re-issues once, so the failure has to say how many
    presses were issued and keep the per-attempt lines.
    """
    from e2e.sim.wine import PressResult

    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.log = lambda message: None

    class _Driver:
        name = "native"
        supports_events = True

        def press_measured(self, button, count, *, timeout_s, require, retries):
            assert retries == 1, "a press that must be handled is re-issued once"
            return PressResult(
                button=button.value,
                mechanism="keyboard",
                detail="keysym Return",
                attempts=(
                    "attempt 1: keyboard (keysym Return); effect=none; no app event",
                    "attempt 2: keyboard (keysym Return); effect=none; no app event",
                ),
            )

        def events(self):
            return ()

    class _Ctx:
        pass

    context = _Ctx()
    context.driver = _Driver()
    context.dry_run = False
    context.trace = None

    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_press(_focus_step(button="ENTER", expect="input"), context)

    message = str(error.value)
    assert "no input from 2 presses" in message
    assert "attempt 2" in message
    assert "keyboard" in message


def test_a_press_that_landed_on_a_system_view_says_so() -> None:
    """Measured at #458: the missing INPUT was a system screen, not a lost key.

    The scenario pressed ENTER after the simulator's connection menu; the app had
    already been driven onto its system sync screen by the menu's ``Return`` (which
    is also SELECT), so the press was delivered to a screen outside the ViewStack
    that reports no ``E2E:INPUT``. Two sessions read that as a key that never
    arrived. The failure must name the view, because only the newest ``VIEW``
    tells the two apart.
    """
    from e2e.sim.wine import PressResult

    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.log = lambda message: None
    sync_view = "E2E:VIEW;category=sync;view=SystemSyncView;depth=1"

    class _Driver:
        name = "native"
        supports_events = True

        def press_measured(self, button, count, *, timeout_s, require, retries):
            return PressResult(
                button=button.value,
                mechanism="keyboard",
                detail="keysym Return",
                attempts=("attempt 1: keyboard (keysym Return); effect=none",),
            )

        def events(self):
            return (LOADING, MENU, sync_view)

    class _Ctx:
        pass

    context = _Ctx()
    context.driver = _Driver()
    context.dry_run = False
    context.trace = None

    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_press(_focus_step(button="ENTER", expect="input"), context)

    message = str(error.value)
    assert "sync/SystemSyncView" in message
    assert "reports no E2E:INPUT" in message
    assert "a simulator menu key that also maps to a device button" in message


def test_a_press_failure_on_a_sitemap_view_does_not_blame_a_system_screen() -> None:
    """The note is only for system views; a homepage press failure keeps its text."""
    from e2e.sim.wine import PressResult

    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.log = lambda message: None

    class _Driver:
        name = "native"
        supports_events = True

        def press_measured(self, button, count, *, timeout_s, require, retries):
            return PressResult(
                button=button.value,
                mechanism="keyboard",
                detail="keysym Return",
                attempts=("attempt 1: keyboard (keysym Return); effect=none",),
            )

        def events(self):
            return (LOADING, MENU)

    class _Ctx:
        pass

    context = _Ctx()
    context.driver = _Driver()
    context.dry_run = False
    context.trace = None

    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_press(_focus_step(button="ENTER", expect="input"), context)

    assert "system view" not in str(error.value)


def test_a_press_failure_that_matches_a_degraded_session_says_so() -> None:
    """Measured at #461: no event, 0px, a normal view, focus on the simulator.

    Four smoke scenarios failed that way after ~20 runs in one long session and
    passed 4/4 after a container restart. The message must send the reader to the
    session before the app, and it must stay a failure.
    """
    from e2e.sim.wine import PressResult

    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.log = lambda message: None

    class _Driver:
        name = "native"
        supports_events = True

        def press_measured(self, button, count, *, timeout_s, require, retries):
            return PressResult(
                button=button.value,
                mechanism="keyboard",
                detail="keysym Return",
                screen_delta=0,
                attempts=("attempt 1: keyboard (keysym Return); effect=none",),
            )

        def events(self):
            return (LOADING, MENU)

        def window_is_focused(self):
            return True

    class _Ctx:
        pass

    context = _Ctx()
    context.driver = _Driver()
    context.dry_run = False
    context.trace = None

    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_press(_focus_step(button="ENTER", expect="input"), context)

    message = str(error.value)
    assert "degrading over a long run" in message
    assert "Restart openhab-garmin-e2e-runner-1" in message
    assert "#461" in message
    assert "no input from" in message, "it must still fail, not retry or pass"


def test_a_press_failure_with_the_window_not_focused_does_not_blame_the_session() -> None:
    """Only the measured signature gets the warning; an unfocused window is another cause."""
    from e2e.sim.wine import PressResult

    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.log = lambda message: None

    class _Driver:
        name = "native"
        supports_events = True

        def press_measured(self, button, count, *, timeout_s, require, retries):
            return PressResult(
                button=button.value,
                mechanism="keyboard",
                detail="keysym Return",
                screen_delta=0,
                attempts=("attempt 1: keyboard (keysym Return); effect=none",),
            )

        def events(self):
            return (LOADING, MENU)

        def window_is_focused(self):
            return False

    class _Ctx:
        pass

    context = _Ctx()
    context.driver = _Driver()
    context.dry_run = False
    context.trace = None

    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_press(_focus_step(button="ENTER", expect="input"), context)

    assert "#461" not in str(error.value)


# ---------------------------------------------------------------------------
# a press waits for the view to take input, not just to exist
# ---------------------------------------------------------------------------

FOCUS_HOMEPAGE = (
    "E2E:FOCUS;view=HomepageMenu;depth=1;index=0;kind=Frame;label=Widgets;"
    "source=platform"
)
ERROR_VIEW = "E2E:VIEW;category=error;view=ErrorView;depth=1"


def _press_context(driver, *, remaining=2.0):
    from e2e.trace import TraceLog

    class _Ctx:
        pass

    context = _Ctx()
    context.driver = driver
    context.dry_run = False
    context.skip_events = False
    context.remaining = lambda: remaining
    context.trace = TraceLog(driver.events)
    return context


def _input_press_result(button):
    from e2e.sim.wine import PressResult

    return PressResult(
        button=button.value,
        mechanism="keyboard",
        detail="keysym Return",
        effect="view",
        strong=True,
        settled=True,
    )


def test_a_press_waits_for_focus_before_it_is_issued() -> None:
    """Measured at `c6f9fe1`: VIEW arrives before the platform's FOCUS.

    A press issued in that window is consumed while the menu is still being
    built, and both attempts report "no input". The step must wait for the
    FOCUS instead of pressing.
    """
    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.log = lambda message: None
    state = {"polls": 0}
    presses: List[tuple] = []

    class _Driver:
        name = "native"
        supports_events = True

        def events(self):
            state["polls"] += 1
            lines = [MENU]
            if state["polls"] >= 3:
                lines.append(FOCUS_HOMEPAGE)
            return lines

        def press_measured(self, button, count, *, timeout_s, require, retries):
            assert state["polls"] >= 3, "the press must not be issued before FOCUS"
            presses.append((button.value, count, retries))
            return _input_press_result(button)

    status, message, _artifacts = runner._do_press(
        _focus_step(button="ENTER", expect="input"), _press_context(_Driver())
    )

    assert status == "passed"
    assert presses == [("ENTER", 1, 1)], "one press, re-issued once if unacknowledged"
    assert "FOCUS" in message and "Widgets" in message


def test_a_press_after_focus_adds_no_extra_keystroke() -> None:
    """With the FOCUS already reported, the gate polls once and presses once."""
    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.log = lambda message: None
    state = {"polls": 0}
    presses: List[tuple] = []

    class _Driver:
        name = "native"
        supports_events = True

        def events(self):
            state["polls"] += 1
            return [MENU, FOCUS_HOMEPAGE]

        def press_measured(self, button, count, *, timeout_s, require, retries):
            presses.append((button.value, count, retries))
            return _input_press_result(button)

    runner._do_press(
        _focus_step(button="ENTER", expect="input"), _press_context(_Driver())
    )

    assert presses == [("ENTER", 1, 1)], presses
    assert state["polls"] < 5, "the gate must not keep polling once focus is known"


def test_a_press_without_focus_fails_before_pressing() -> None:
    """No FOCUS means the menu is not interactive; pressing would be blind."""
    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    runner.log = lambda message: None
    presses: List[tuple] = []

    class _Driver:
        name = "native"
        supports_events = True

        def events(self):
            return [MENU]

        def press_measured(self, button, count, *, timeout_s, require, retries):
            presses.append((button.value, count, retries))
            return _input_press_result(button)

    with pytest.raises(engine.AssertionFailure) as error:
        runner._do_press(
            _focus_step(button="ENTER", expect="input"),
            _press_context(_Driver(), remaining=0.05),
        )

    message = str(error.value)
    assert presses == [], "no press may be issued without a FOCUS event"
    assert "E2E:FOCUS" in message
    assert "constructed" in message
    assert "HomepageMenu" in message


def test_an_error_view_is_pressed_without_a_focus_gate() -> None:
    """An error view has no menu; offline scenarios still probe it."""
    runner = engine.ScenarioRunner.__new__(engine.ScenarioRunner)
    messages: List[str] = []
    runner.log = messages.append
    presses: List[tuple] = []

    class _Driver:
        name = "native"
        supports_events = True

        def events(self):
            return [ERROR_VIEW]

        def press(self, button, count):
            presses.append((button.value, count))

    status, _message, _artifacts = runner._do_press(
        _focus_step(button="ENTER"), _press_context(_Driver())
    )

    assert status == "passed"
    assert presses == [("ENTER", 1)]
    assert any("no menu to focus" in message for message in messages)
