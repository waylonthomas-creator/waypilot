"""A model server that crashes and restarts must not lose the request."""
from __future__ import annotations

import time
from unittest.mock import MagicMock

import httpx
import pytest

from waypilot import agent_daemon

OK = {"choices": [{"message": {"role": "assistant", "content": "Hello."}}]}


def reply(status, text="", data=None):
    return MagicMock(status_code=status, text=text, json=lambda: data, raise_for_status=MagicMock(
        side_effect=None if status < 400 else httpx.HTTPStatusError(str(status), request=MagicMock(), response=MagicMock())))


@pytest.fixture
def engine(real_actions, set_live, monkeypatch):
    set_live("false")
    monkeypatch.setattr(agent_daemon, "ThreeSpeedOperator", MagicMock())
    monkeypatch.setattr(agent_daemon, "LocalVoiceTTS", MagicMock())
    monkeypatch.setattr(agent_daemon, "get_window_context_line", lambda: "")
    clock = [1000.0]
    monkeypatch.setattr(agent_daemon.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(agent_daemon.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    eng = agent_daemon.WarmAgentEngine()
    eng.clock, eng.temperatures = clock, []

    def script(*replies):
        left = list(replies)

        def post(temperature, _execute):
            eng.temperatures.append(temperature)
            r = left.pop(0) if len(left) > 1 else left[0]
            if isinstance(r, Exception):
                raise r
            return r

        eng._post_llm = post

    eng.script = script
    return eng


@pytest.mark.parametrize("crash", [httpx.RemoteProtocolError("dropped"), httpx.ConnectError("refused"), reply(500, "DATA_LOSS at gpu.event_wait"), reply(503, "loading")])
def test_request_survives_a_crash(engine, crash):
    engine.script(crash, crash, reply(200, data=OK))
    res = engine.run_goal("what is this?", False)
    assert res["final"] == "Hello." and "not answering" in res["log"]
    assert len(set(engine.temperatures)) == 1  # nothing was wrong with the request itself


def test_gives_up_in_the_end(engine):
    engine.script(httpx.ConnectError("refused"))
    res = engine.run_goal("what is this?", False)
    assert not res["ok"] and "refused" in res["final"] and engine.clock[0] < 1000 + agent_daemon.LLM_RESTART_SECONDS + 1


def test_stop_ends_the_wait(engine, monkeypatch):
    engine.script(httpx.ConnectError("refused"))
    monkeypatch.setattr(engine, "_stopped", lambda _e: engine.clock[0] > 1001)
    assert engine.run_goal("what is this?", False)["final"] == "Interrupted."


def test_malformed_reply_is_still_retried_warmer(engine):
    engine.script(reply(500, "could not parse tool call"), reply(200, data=OK))
    assert engine.run_goal("what is this?", False)["final"] == "Hello."
    assert engine.temperatures[1] > engine.temperatures[0]


def test_a_slow_answer_is_announced_once(real_actions, set_live, monkeypatch):
    set_live("false")
    monkeypatch.setattr(agent_daemon, "ThreeSpeedOperator", MagicMock())
    monkeypatch.setattr(agent_daemon, "LocalVoiceTTS", MagicMock())
    monkeypatch.setattr(agent_daemon, "get_window_context_line", lambda: "")
    monkeypatch.setattr(agent_daemon, "LLM_SLOW_SECONDS", 0.05)
    toast = MagicMock()
    monkeypatch.setattr(agent_daemon, "publish_toast", toast)
    eng = agent_daemon.WarmAgentEngine()
    eng.http = MagicMock()
    eng.http.post.side_effect = lambda *_a, **_k: time.sleep(0.4) or reply(200, data=OK)
    assert eng.run_goal("what is this?", False)["final"] == "Hello."
    assert sum("longer than usual" in str(c) for c in toast.call_args_list) == 1
