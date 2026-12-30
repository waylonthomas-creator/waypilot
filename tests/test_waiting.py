"""Waiting until words appear on the screen or are gone."""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from PIL import Image

from test_click_target import engine as click_engine  # noqa: F401
from test_click_target import text
from waypilot import action_check, agent_daemon, steps, waiting
from waypilot.click_target import Item
from waypilot.screen_map import ScreenMap, areas_to_read


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    for name, value in {"PAUSE_S": 0.01, "POLL_S": 0.005, "GONE_S": 0.05, "NEVER_S": 0.15, "LIMIT_S": 0.4}.items():
        monkeypatch.setattr(waiting, name, value)


@pytest.mark.parametrize("request_,name,gone", [
    ("Wait until Uploading is gone.", "Uploading", True), ("wait until Save appears", "Save", False), ("wait till the Save button shows up", "Save", False),
    ("wait for the Publish button to appear", "Publish", False), ("wait for Uploading to disappear", "Uploading", True), ("please wait for Download complete", "Download complete", False),
    ("wait until it says Complete", "Complete", False), ("wait until you see the word Done", "Done", False), ("wait until the message Processing goes away", "Processing", True),
    ("wait until Loading is no longer there", "Loading", True), ("wait until 100 percent appears on the screen", "100%", False), ("wait until the Settings window closes", "Settings", True),
    ("wait until Terms and Conditions appears", "Terms and Conditions", False),
])
def test_what_is_waited_for(request_, name, gone):
    assert waiting.parse(request_) == waiting.Wait(name, gone)


@pytest.mark.parametrize("request_", [
    "wait", "wait for 5 seconds", "wait a moment", "wait for a bit", "wait for me", "wait until it appears", "wait for the page to load", "wait until the download is finished",
    "wait until the page is gone", "wait until Save appears on the other screen", "click Save", "wait for the button", "what happens when Save appears", "wait until Save is not greyed out",
    "wait for two minutes", "don't wait for Save", "wait until terms",
])
def test_no_wait_without_words_to_look_for(request_):
    assert waiting.parse(request_) is None


@pytest.mark.parametrize("request_,want", [
    ("When the Save button appears, click it", "wait until the Save button appears and click Save"),
    ("Click Next once it shows up.", "wait until Next shows up and Click Next"),
    ("click Publish when Uploading is gone", "wait until Uploading is gone and click Publish"),
    ("as soon as Uploading disappears click Publish and scroll down", "wait until Uploading disappears and click Publish and scroll down"),
    ("wait until Save appears and then click it and scroll down", "wait until Save appears and click Save and scroll down"),
    ("type hello when Save appears", None), ("search for what to do when smoke appears", None), ("When Save appears, what should I do", None),
    ("when Uploading is gone, click it", None), ("click it when it appears", None), ("open Chrome and scroll down", None),
])
def test_other_orders_of_words(request_, want):
    assert waiting.in_order(request_) == (want or request_)


def test_sentences_are_split_around_a_wait():
    def known(part):
        return waiting.parse(part) is not None or part.lower().startswith("click ")

    assert steps.leading("click Upload and wait until Uploading is gone and click Publish", known) == (["click Upload", "wait until Uploading is gone"], "click Publish")
    assert steps.leading("wait for Save and close", known) == ([], "wait for Save and close")


@pytest.mark.parametrize("label,there", [("Jploading 25%", True), ("ploading", True), ("Uploaded", False), ("Upload complete", False), ("Loading", False)])
def test_a_misread_letter_does_not_mean_gone(label, there):
    assert waiting.lingers("Uploading", [item(label)]) is there and not waiting.shows("Uploading", [item(label)])


def test_reading_a_line_again_leaves_room_around_it():
    area = areas_to_read([(1310, 305, 1354, 327)], [(1202, 305, 1309, 327), (1311, 305, 1354, 327)], 1920, 1200)[0]
    assert area[0] <= 1190 and area[1] <= 301


def item(label, n=1, x=100):
    return Item(label, n, (10, x), (x, 240, x + 10 * len(label), 260))


@pytest.mark.parametrize("name,label,there", [
    ("Uploading", "Uploading 3 files...", True), ("Connected", "Disconnected", False), ("Connected", "Not connected", False), ("complete", "Incomplete", False),
    ("Download complete", "Downloadcomplete", True), ("Downloaded", "Downloading", False), ("100%", "100%", True), ("100%", "100", False), ("save", "SAVE", True),
    ("Connected", "Isn't connected", False), ("Connected", "Never connected", False), ("Connected", "Not yet connected", False), ("Connected", "Notyet connected", False),
    ("Connected", "Your phone isn’t currently connected", False), ("Connected", "No device connected", False), ("Connected", "No longer connected", False),
    ("Connected", "No errors. Connected", True), ("Connected", "Not connected before, now connected", True), ("Not connected", "Not connected", True),
    ("Connected", "Nodevice connected", False), ("Connected", "Now connected", True), ("Connected", "Notebook connected", True), ("Connected", "Node connected", True),
    ("Log in", "You are not log in", False), ("Save", "Not now Save", True),
])
def test_words_must_really_be_there(name, label, there):
    assert waiting.shows(name, [item("File"), item(label)]) is there


def test_a_no_in_the_box_before_counts():
    assert not waiting.shows("Connected", [item("Not yet", 1, 100), item("connected", 2, 175)])
    assert not waiting.shows("Connected", [item("Not yet", 1, 100), item("connected", 2, 210)])  # a wider gap
    assert waiting.shows("Connected", [item("Not yet", 1, 100), item("connected", 2, 260)])
    assert waiting.shows("Connected", [item("Status", 1, 100), item("Connected", 2, 175)])
    assert not waiting.lingers("Connected", [item("Not connected")]) and waiting.lingers("Connected", [item("Connectcd")])


def test_a_no_at_the_end_of_the_line_above_counts():
    def line(label, n, y, x=100):
        return Item(label, n, (y // 24, x), (x, y, x + 10 * len(label), y + 20))

    below = line("connected to the network", 2, 126)
    assert not waiting.shows("Connected", [line("Your device is not yet", 1, 100), below])
    assert waiting.shows("Connected", [line("Your device is now", 1, 100), below])
    assert waiting.shows("Connected", [line("Your device is not yet", 1, 40), below])  # too far above
    assert waiting.shows("Connected", [line("Your device is not yet", 1, 100, 900), below])  # another column
    split = [line("Your device", 1, 100), line("is not yet", 3, 100, 218), below]
    assert not waiting.shows("Connected", split)
    assert waiting.shows("Connected", [*split[:1], line("is now", 3, 100, 218), below])
    assert waiting.shows("Connected", [line("No errors. Connected", 1, 100)])


def test_words_in_two_boxes():
    assert waiting.shows("Log in", [item("Log", 1, 100), item("in", 2, 135)])


def watched(readings, gone, limit=0.4, sure=lambda: True, stopped=lambda: False):
    left = list(readings)
    return waiting.watch(lambda: left.pop(0) if len(left) > 1 else left[0], gone, limit, stopped, sure)


def test_how_a_wait_ends():
    assert watched([False, False, True], gone=False) == "yes"
    assert watched([False], gone=False) == "late"
    assert watched([True, True, False], gone=True) == "yes"
    assert watched([True], gone=True) == "late"
    assert watched([False], gone=True) == "never"
    assert watched([None], gone=False) == "blind"
    assert watched([True, None, False], gone=True) == "yes"
    assert watched([True, False], gone=True, sure=lambda: False) == "late"
    assert watched([False], gone=False, stopped=lambda: True) == "stopped"


def test_a_page_that_redraws_itself_is_not_gone(monkeypatch):
    monkeypatch.setattr(waiting, "GONE_S", 0.2)
    assert watched([True, False, True, False, True], gone=True) == "late"


def test_the_map_reads_the_screen_now():
    pixels = [np.zeros((300, 400, 3), np.uint8)]
    read = MagicMock(return_value=([text(1, "Save", 50, 50)], 1.0))
    screen = ScreenMap(read, lambda _i: ([], 0.0), lambda: Image.fromarray(pixels[0]) if pixels else None, lambda: 1.0)
    assert [t.label for t in screen.texts()] == ["Save"] and screen.texts() and read.call_count == 1
    pixels.clear()
    assert screen.texts() is None


@pytest.fixture
def engine(click_engine, monkeypatch):  # noqa: F811
    """A screen whose texts change: engine.screens holds one list of labels for each look, and the last one stays."""
    eng = click_engine
    eng.screens, eng.front = [["File"]], {"id": "w1", "cls": "google-chrome", "caption": "Example - Google Chrome", "active": True}
    eng.windows = [eng.front]

    def texts():
        labels = eng.screens.pop(0) if len(eng.screens) > 1 else eng.screens[0]
        return [text(n, label, 100, 100 * n) for n, label in enumerate(labels, start=1)]

    eng.op.screen_map = SimpleNamespace(texts=texts, stamp=lambda: None, stop=lambda: None, watch=lambda _s: None)
    for name in ("scroll", "hold_key", "paste_text"):
        getattr(eng.op.input, name).return_value = SimpleNamespace(action=name, params={}, dry_run=True)
    monkeypatch.setattr(agent_daemon, "get_active_window", lambda: eng.front)
    return eng


def test_wait_then_click_without_the_model(engine):
    engine.screens = [["Uploading"], ["Uploading 80%"], ["Log in"]]
    res = engine.run_goal("Click Log in when Uploading is gone", False)
    assert res["final"] == '"Uploading" is gone. Dry run: I would click "Log in".' and not engine.seen


def test_a_single_wait_and_one_that_ends_too_late(engine):
    engine.screens = [["File"], ["Save"]]
    assert engine.run_goal("Wait until Save appears.", False)["final"] == '"Save" is there.'
    engine.screens = [["File"]]
    final = engine.run_goal("wait until Save appears and click Log in", False)["final"]
    assert "I stopped waiting" in final and 'not done the rest yet: "click Log in"' in final and not engine.op.click_element.called


def test_words_that_were_never_there_stop_the_rest(engine):
    final = engine.run_goal("wait until Uploading is gone and click Log in", False)["final"]
    assert "I never saw" in final and not engine.op.click_element.called


def test_dry_run_does_not_wait_for_what_it_did_not_cause(engine):
    res = engine.run_goal("scroll down and wait until Published appears and click View post", False)
    assert res["final"].startswith("Dry run: I would scroll down, then wait until \"Published\" appears, then ")
    assert not engine.seen and engine.looks == 0


def test_the_words_of_the_request_itself_do_not_count(engine):
    engine.screens = [["You said: wait until Save appears"]]
    assert "has not appeared" in engine.run_goal("wait until Save appears", False)["final"]


def test_words_covered_by_another_window_are_not_gone(engine):
    other = {"id": "w2", "cls": "org.kde.kate", "caption": "notes", "active": True}
    looks = []

    def texts():
        looks.append(1)
        if len(looks) > 2:
            engine.front = other
            engine.windows = [{**engine.windows[0], "active": False}, other]
        return [text(1, "Uploading", 100, 100)] if len(looks) <= 2 else [text(1, "notes", 100, 100)]

    engine.op.screen_map.texts = texts
    assert "I stopped waiting" in engine.run_goal("wait until Uploading is gone", False)["final"]


def test_keys_do_not_go_to_a_window_that_came_later(engine):
    def texts():
        engine.front = {"id": "w2", "cls": "org.kde.kate", "caption": "notes", "active": True}
        return [text(1, "Save", 100, 100)]

    engine.op.screen_map.texts = texts
    final = engine.run_goal("wait until Save appears and press enter", False)["final"]
    assert "Another window came to the front" in final and not engine.op.input.hold_key.called


@pytest.mark.parametrize("cls,goes_on", [("org.kde.kate", False), ("google-chrome", True)])
def test_a_click_does_not_go_to_a_window_that_came_later(engine, cls, goes_on):
    def texts():
        engine.front = {"id": "w2", "cls": cls, "caption": "Save", "active": True}  # a new window of the same app is its dialog
        return [text(1, "Log in", 100, 100)]

    engine.op.screen_map.texts = texts
    final = engine.run_goal("when Log in appears, click it", False)["final"]
    assert engine.op.click_element.called is goes_on and ("Another window came to the front" in final) is not goes_on


def test_the_bar_says_why_a_covered_wait_goes_on(engine, monkeypatch):
    said = []
    monkeypatch.setattr(agent_daemon, "publish_toast", lambda message, **_k: said.append(message))
    first, other = engine.front, {"id": "w2", "cls": "org.kde.kate", "caption": "notes", "active": True}
    engine.windows, looks = [first, other], []

    def texts():
        looks.append(1)
        engine.front = other if 2 < len(looks) < 6 else first
        return [text(1, "Uploading" if len(looks) < 3 else "notes", 100, 100)]

    engine.op.screen_map.texts = texts
    assert engine.run_goal("wait until Uploading is gone", False)["final"] == '"Uploading" is gone.'
    covered = [n for n, m in enumerate(said) if "Another window is in front" in m]
    assert len(covered) == 1 and said[covered[0] + 1] == 'Waiting until "Uploading" is gone'


def test_the_model_learns_that_the_words_were_there_all_along(engine):
    engine.screens = [["movie.iso"]]
    engine.script(("wait_for_text", {"text": "movie.iso"}), "It is there.")
    engine.run_goal("tell me when the download is done", False)
    assert "before the wait began" in [m["content"] for m in engine.seen[-1] if m.get("role") == "tool"][0]


def test_nothing_is_promised_that_nobody_does(engine):
    engine.screens = [["5 min left"], ["5 min left"], ["movie.iso"]]
    engine.script("I'll keep watching.", ("wait_for_text", {"text": "min left", "gone": True}), "The download is done.")
    assert engine.run_goal("tell me when the download is done", False)["final"] == "The download is done."
    engine.script("I'll keep watching.", "I will let you know when it is done.")
    assert engine.run_goal("tell me when the download is done", False)["final"] == action_check.CANNOT_WATCH


@pytest.mark.parametrize("reply,promises", [
    ("I'll keep watching.", True), ("I’ll let you know when it finishes.", True), ("I am done.", False), ("The download is done.", False), ("I'll open it.", False), ("I'm monitoring the download.", True),
])
def test_promises_to_watch(reply, promises):
    assert action_check.promises_to_watch(reply) is promises


@pytest.fixture
def tv(engine, monkeypatch):
    """The active window is on the TV, and Waypilot watches the built-in screen."""
    outputs = [SimpleNamespace(name="eDP-1"), SimpleNamespace(name="HDMI-A-1")]
    engine.watched = "eDP-1"

    def switch(name):
        engine.watched = name
        engine.screens = [["Save"]]
        return {"ok": True, "watching": name}

    monkeypatch.setattr(agent_daemon, "get_outputs", lambda: outputs)
    monkeypatch.setattr(agent_daemon, "read_stream_frame", lambda: SimpleNamespace(width=100, height=100))
    monkeypatch.setattr(agent_daemon, "find_output", lambda *_a: next(o for o in outputs if o.name == engine.watched))
    monkeypatch.setattr(agent_daemon, "is_shared", lambda _name: True)
    monkeypatch.setattr(agent_daemon, "switch_monitor", MagicMock(side_effect=switch))
    engine.front["monitor"] = "HDMI-A-1"
    return engine


def test_waiting_follows_the_active_window(tv):
    tv.screens = [["File"]]
    assert tv.run_goal("wait until Save appears", False)["final"] == '"Save" is there.'
    agent_daemon.switch_monitor.assert_called_once_with("HDMI-A-1")


def test_the_wait_and_the_step_after_it_use_the_same_screen(tv):
    tv.screens = [["Save"]]  # on the built-in screen, but the user works on the TV
    tv.run_goal("wait until Save appears", False)
    assert tv.watched == "HDMI-A-1"


def test_a_chosen_screen_is_waited_on(tv):
    tv.run_goal("switch to the TV", False)
    tv.watched, tv.screens = "eDP-1", [["Save"]]
    agent_daemon.switch_monitor.reset_mock()
    assert tv.run_goal("wait until Save appears", False)["final"] == '"Save" is there.'
    agent_daemon.switch_monitor.assert_not_called()


def test_no_wait_if_that_screen_cannot_be_seen(tv, monkeypatch):
    monkeypatch.setattr(agent_daemon, "is_shared", lambda _name: False)
    tv.screens = [["File"]]
    started = time.monotonic()
    assert "I can't see the screen" in tv.run_goal("wait until Save appears", False)["final"]
    assert time.monotonic() - started < 0.35


def test_a_new_request_ends_the_wait(engine, monkeypatch):
    monkeypatch.setattr(waiting, "LIMIT_S", 20.0)
    done = []
    thread = threading.Thread(target=lambda: done.append(engine.run_goal("wait until Save appears and click Log in", False)))
    thread.start()
    time.sleep(0.1)
    assert engine.run_goal("scroll down", False)["ok"]
    thread.join(3)
    assert done and done[0]["final"] == "Interrupted." and not engine.op.click_element.called


def test_a_long_wait_leaves_time_for_the_rest(engine, monkeypatch):
    engine.cfg.llm.max_seconds = 1.0
    monkeypatch.setattr(waiting, "LIMIT_S", 5.0)
    engine.screens = [["File"]] * 130 + [["Save"]]
    engine.script(("system_info", {}), "It is quiet.")
    res = engine.run_goal("wait until Save appears and tell me how busy the computer is", False)
    assert "It is quiet." in res["final"]


def test_the_model_can_wait_but_must_look_again_before_a_click(engine):
    engine.screens = [["File"], ["Complete"]]
    engine.script(("see_screen", {}), ("wait_for_text", {"text": "Complete"}), ("click_element", {"element_id": 3}), "It is done.")
    engine.run_goal("wait until the download is finished and tell me", False)
    results = [m["content"] for m in engine.seen[-1] if m.get("role") == "tool"]
    assert json.loads(results[1])["ok"] and json.loads(results[2])["ok"] is False and not engine.op.click_element.called


def test_the_bar_says_what_it_waits_for():
    assert action_check.step_text("wait_for_text", {"text": "Uploading", "gone": True}) == 'Waiting until "Uploading" is gone'
