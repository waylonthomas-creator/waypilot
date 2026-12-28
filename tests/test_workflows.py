"""Workflow replay tests. No display, /dev/uinput, NPU or browser is needed."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from waypilot import workflows


class FakeInput:
    """Records input calls instead of writing to /dev/uinput."""

    def __init__(self) -> None:
        self.dry_run = True
        self.dry_run_requested = True
        self.calls: list[tuple] = []
        self.error: Exception | None = None

    def _record(self, action: str, *args) -> SimpleNamespace:
        if self.error is not None:
            raise self.error
        self.calls.append((action, *args))
        return SimpleNamespace(action=action, dry_run=self.dry_run)

    def type_text(self, text):
        return self._record("type_text", text)

    def hold_key(self, key, hold_ms=60):
        return self._record("hold_key", key)

    def click_abs(self, x, y, **_kwargs):
        return self._record("click_abs", x, y)


@pytest.fixture
def env(tmp_path, monkeypatch):
    state = SimpleNamespace(op=SimpleNamespace(input=FakeInput()), toasts=[], stopped=False)
    monkeypatch.setattr(workflows, "WORKFLOWS_PATH", tmp_path / "workflows.json")
    monkeypatch.setattr(workflows, "publish_toast", lambda msg, level="info", **_: state.toasts.append((level, msg)))
    monkeypatch.setattr(workflows, "is_emergency_stopped", lambda: state.stopped)
    monkeypatch.setattr(workflows, "launch_app", lambda q: {"ok": True, "launched": q})
    return state


def run(env, steps, **kwargs):
    assert workflows.save_workflow("demo", "", steps)["ok"]
    return workflows.run_workflow("demo", env.op, **kwargs)


def test_passing_workflow_runs_every_step(env):
    res = run(env, [
        {"op": "launch_app", "query": "firefox"},
        {"op": "type_text", "text": "hi"},
        {"op": "hold_key", "key": "enter"},
    ])

    assert res["ok"] is True
    assert res["steps_run"] == 3
    assert "error" not in res
    assert env.op.input.calls == [("type_text", "hi"), ("hold_key", "enter")]
    assert env.toasts[-1][0] == "ok"


def test_app_not_found_stops_workflow_and_reports_step(env, monkeypatch):
    monkeypatch.setattr(
        workflows, "launch_app", lambda q: {"ok": False, "error": f"No matching app found for {q!r}"}
    )

    res = run(env, [
        {"op": "wait_ms", "ms": 0},
        {"op": "launch_app", "query": "nope"},
        {"op": "type_text", "text": "must not be typed"},
    ])

    assert res["ok"] is False
    assert res["failed_step"] == 2
    assert res["failed_op"] == "launch_app"
    assert res["error"] == "Step 2 (launch_app) failed: No matching app found for 'nope'"
    assert (res["completed_steps"], res["total_steps"]) == (1, 3)
    assert [r["step"] for r in res["results"]] == [1, 2]
    assert env.op.input.calls == []
    level, message = env.toasts[-1]
    assert level == "danger"
    assert res["error"] in message
    assert not any(lvl == "ok" for lvl, _ in env.toasts)


def test_failure_detail_is_used_when_there_is_no_error_text(env, monkeypatch):
    monkeypatch.setattr(workflows, "focus_window", lambda q: {"ok": False, "query": q, "detail": "qdbus6 not found"})

    res = run(env, [{"op": "focus_window", "query": "konsole"}])

    assert res["error"] == "Step 1 (focus_window) failed: qdbus6 not found"


def test_exception_in_step_is_reported_and_dry_run_restored(env):
    env.op.input.error = PermissionError("/dev/uinput is not writable")

    res = run(env, [{"op": "type_text", "text": "a"}, {"op": "hold_key", "key": "enter"}])

    assert res["ok"] is False
    assert res["error"] == "Step 1 (type_text) failed: /dev/uinput is not writable"
    assert len(res["results"]) == 1
    assert env.op.input.dry_run is True


def test_missing_step_field_is_reported(env):
    res = run(env, [{"op": "click_xy", "x": 5}])

    assert res["error"] == "Step 1 (click_xy) failed: Missing required field 'y'"


def test_emergency_stop_during_step_is_interrupted_not_failed(env, monkeypatch):
    def stop_then_fail(_q):
        env.stopped = True
        raise RuntimeError("Emergency stop is active")

    monkeypatch.setattr(workflows, "launch_app", stop_then_fail)

    res = run(env, [{"op": "wait_ms", "ms": 0}, {"op": "launch_app", "query": "firefox"}])

    assert res["ok"] is False
    assert res["interrupted"] is True
    assert res["completed_steps"] == 1
    assert "failed_step" not in res
    assert not any(level == "danger" for level, _ in env.toasts)


def test_dry_run_does_not_call_the_desktop(env, monkeypatch):
    monkeypatch.setattr(workflows, "launch_app", lambda _q: pytest.fail("launched during dry run"))

    res = run(env, [{"op": "launch_app", "query": "firefox"}], dry_run=True)

    assert res["ok"] is True
    assert res["dry_run"] is True
