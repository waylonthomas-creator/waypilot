"""Acting while the user talks, several steps in one sentence, corrections, and rereading only what changed."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from evdev import ecodes as e
from PIL import Image

from test_click_target import engine as click_engine  # noqa: F401
from test_click_target import icon, text
from waypilot import action_check, agent_daemon, corrections, hands, listen_ahead, quick_commands, race, steps, timeline
from waypilot.screen_map import ScreenMap, areas_to_read, changed_areas

CHROME = {"cls": "google-chrome", "caption": "Cats - YouTube - Google Chrome", "active": True}
KATE = {"cls": "org.kde.kate", "caption": "notes.txt", "active": True}
KONSOLE = {"cls": "org.kde.konsole", "caption": "~", "active": True}


@pytest.fixture
def engine(click_engine):  # noqa: F811
    for name in ("scroll", "hold_key", "paste_text"):
        getattr(click_engine.op.input, name).return_value = SimpleNamespace(action=name, params={}, dry_run=True)
    return click_engine


@pytest.mark.parametrize("request_,front,want", [
    ("Scroll down.", None, ("scroll", {"clicks": -6})), ("page up a bit", None, ("scroll", {"clicks": 3})),
    ("Search YouTube for lo-fi music.", None, ("open_url", {"url": "https://www.youtube.com/results?search_query=lo-fi+music"})),
    ("search for cats & dogs", CHROME, ("open_url", {"url": "https://www.youtube.com/results?search_query=cats+%26+dogs"})),
    ("search for cats", KATE, None), ("search for taxes in my files", CHROME, None), ("google maps", CHROME, None),
    ("open a new tab", CHROME, ("hold_key", {"key": "ctrl+t"})), ("new tab", KATE, None), ("go back", CHROME, ("hold_key", {"key": "alt+left"})),
    ("press enter", KATE, ("hold_key", {"key": "enter"})), ("press control shift t", CHROME, ("hold_key", {"key": "ctrl+shift+t"})),
    ("press alt f4", KATE, None), ("press control w", CHROME, None), ("press delete", KATE, None), ("press enter", KONSOLE, None),
    ("Type Hello world.", KATE, ("paste_text", {"text": "Hello world", "window": "org.kde.kate"})),
    ('type "my name."', KATE, ("paste_text", {"text": "my name.", "window": "org.kde.kate"})),
    ("type my name", KATE, None), ("type hello in the search box", CHROME, None), ("type rm", KONSOLE, None),
    ("click search", CHROME, None), ("save for later", CHROME, None), ("don't scroll down", CHROME, None), ("press the search button", CHROME, None),
])
def test_exact_actions(request_, front, want):
    assert quick_commands.act_call(request_, front) == want


@pytest.mark.parametrize("request_,want", [
    ("go to youtube.com", "https://youtube.com"), ("Open Gmail.", "https://mail.google.com"), ("open news dot ycombinator dot com", "https://news.ycombinator.com"),
    ("open report.pdf", None), ("open the YouTube tab", None), ("what is youtube.com", None),
])
def test_websites(request_, want):
    assert (quick_commands.parse_visit(request_) or (None,))[0] == want


def known(part):
    parsed = quick_commands.parse_app(part)
    return bool((parsed and parsed[0] in ("chrome", "dolphin")) or quick_commands.parse_visit(part) or quick_commands.act_call(part, CHROME)
                or part.lower().startswith("click "))


@pytest.mark.parametrize("request_,first,rest", [
    ("Open Chrome and go to youtube.com and search for cats and dogs.", ["Open Chrome", "go to youtube.com"], "search for cats and dogs."),
    ("Open Chrome, then scroll down", ["Open Chrome"], "scroll down"), ("Open Chrome. Type hi.", ["Open Chrome"], "Type hi."),
    ("type hello and press enter", ["type hello"], "press enter"), ("open Chrome and tell me a joke", ["open Chrome"], "tell me a joke"),
    ("search for how to cook and open a restaurant", [], None), ("open Chrome and Firefox", [], None), ("click Terms and Conditions", [], None),
    ("click Save and close", [], None), ("open settings and turn on dark mode", [], None), ("Don't open Chrome and scroll down", [], None),
])
def test_sentences_are_split_only_after_complete_commands(request_, first, rest):
    assert steps.leading(request_, known) == (first, rest or request_)


@pytest.mark.parametrize("heard,step", [
    ("Open Dolphin and", ""), ("Open Dolphin and go", "Open Dolphin"), ("Open Dolphin, then", "Open Dolphin"), ("Open Dolphin", ""),
    ("Open Dolphin settings and go", ""), ("Don't open Dolphin and go", ""), ("Open Dolphin and no wait", ""), ("Close Dolphin and go", ""),
    ("Set the volume to 40 and open", ""), ("Click Delete and then", ""),
])
def test_only_a_named_app_starts_early(heard, step):
    assert listen_ahead.first_app(heard, lambda: []) == step


def follow(readings, problem=""):
    left, started = list(readings), []
    listen_ahead.follow(
        lambda: SimpleNamespace(text=left.pop(0), problem=problem), lambda: bool(left), started.append, every_s=0,
    )
    return started


def test_two_readings_must_agree_before_a_step_starts():
    assert follow(["Open Dolphin and go", "Open Dolphin and go to", "x"]) == ["Open Dolphin"]
    assert follow(["Open Dolphin and go", "Open Chrome and go", "Open Firefox and go", "x"]) == []
    assert follow(["Open Dolphin and go"] * 4, problem="unclear") == []


def test_steps_run_in_order_without_the_model(engine):
    res = engine.run_goal("Open Dolphin and go to youtube.com and scroll down", False)
    assert res["final"] == "Dry run: I would open dolphin, then open https://youtube.com, then scroll down."
    assert "without the model" in res["log"]


def test_search_after_opening_a_site_is_one_step(engine):
    res = engine.run_goal("Open YouTube and search for cats", False)
    assert res["final"] == "Dry run: I would search YouTube for \"cats\"."


@pytest.mark.parametrize("request_", ["go to youtube.com", "Open YouTube.", "scroll down", "new tab", "type hello"])
def test_single_commands_need_no_model(engine, request_):
    res = engine.run_goal(request_, False)
    assert res["final"].startswith("Dry run: I would ") and not engine.seen


def test_the_model_gets_only_what_is_left(engine):
    engine.script(("system_info", {}), "It is quiet.")
    res = engine.run_goal("Open Dolphin and tell me how busy the computer is", False)
    asked = engine.seen[0][-1]["content"]
    assert "User request: tell me how busy" in asked and "[Already done] Dry run: I would open dolphin." in asked
    assert res["final"].startswith("Dry run: I would open dolphin. ")


def test_a_question_says_what_is_not_done_yet(engine):
    final = engine.run_goal("click Delete and scroll down", False)["final"]
    assert "I have not done the rest yet" in final and final.endswith("?")
    assert engine.run_goal("the first one", False)["final"] == 'Dry run: I would click "Delete".'


def test_early_step_is_not_repeated(engine):
    assert engine.run_early("Open Dolphin", "u1", False)["ok"]
    calls = []
    real = engine._dispatch
    engine._dispatch = lambda name, args: calls.append(name) or real(name, args)
    res = engine.run_goal("Open Dolphin and scroll down.", False, from_voice=True, utterance="u1")
    assert calls == ["scroll"] and res["final"] == "Dry run: I would open dolphin, then scroll down."


def test_early_step_that_was_misheard_is_told(engine):
    engine.run_early("Open Dolphin", "u1", False)
    final = engine.run_goal("Open Konsole and scroll down.", False, from_voice=True, utterance="u1")["final"]
    assert "konsole" in final and "mishearing" in final


def test_early_step_of_another_sentence_does_not_count(engine):
    engine.run_early("Open Dolphin", "u1", False)
    assert "without the model" in engine.run_goal("Open Dolphin", False, from_voice=True, utterance="u2")["log"]
    assert engine._early == []


@pytest.mark.parametrize("step", ["Click Delete", "Set the volume to 40", "Type hello", "Close Dolphin", "go to youtube.com"])
def test_nothing_else_may_start_early(engine, step):
    assert not engine.run_early(step, "u1", False)["ok"]


@pytest.mark.parametrize("request_,last,want", [
    ("No, I meant Firefox.", "Open Dolphin", "Open Firefox"), ("no, Sign up", "Click Log in.", "Click Sign up"),
    ("I meant YouTube", "go to github.com", "go to YouTube"), ("no, 40", "set the volume to 14", "set volume to 40"),
    ("not Dolphin, Konsole", "open Dolphin", "open Konsole"), ("no, open Kate", "open Dolphin", "open Kate"),
    ("no", "open Dolphin", ""), ("no thanks", "open Dolphin", ""), ("no, never mind", "open Dolphin", ""), ("no it's fine", "click Save", ""),
    ("wait a second", "open Dolphin", ""), ("actually that's fine", "open Dolphin", ""), ("wait, I meant Kate", "open Dolphin", "open Kate"), ("no thanks", "scroll down", ""), ("no, that is not what the page says at all", "click Save", ""),
    ("open Firefox", "open Dolphin", ""), ("no, I meant Firefox", "", ""), ("not now", "open Dolphin", ""),
])
def test_corrections(request_, last, want):
    assert corrections.rewrite(request_, last) == want


def test_correction_and_the_other_one(engine):
    engine.run_goal("Open Dolphin", False)
    assert engine.run_goal("No, I meant Konsole.", False)["final"] == "Dry run: I would open konsole."
    engine.run_goal("click the first Delete button", False)
    assert engine.op.click_element.call_args.args == (7,)
    engine.run_goal("No, the other one.", False)
    assert engine.op.click_element.call_args.args == (9,)


def test_keys_do_not_go_to_a_terminal_or_another_screen(engine):
    engine.windows = [KONSOLE]
    engine.script("Which window?")
    engine.run_goal("press enter", False)
    assert engine.seen


class Mouse:
    name, path = "Mouse", "/dev/input/event9"

    def __init__(self, *batches):
        self.batches = list(batches)

    def read(self):
        if not self.batches:
            raise BlockingIOError
        return [SimpleNamespace(type=t, code=c, value=v) for t, c, v in self.batches.pop(0)]

    def close(self):
        pass


def test_waypilot_waits_while_the_user_has_the_mouse(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(hands.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(hands.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    said = []
    h = hands.Hands(lambda: [Mouse([(e.EV_REL, e.REL_X, 40)], [(e.EV_REL, e.REL_X, 40)])])
    h.watch()
    assert h.wait(lambda: False, lambda: said.append(1)) and said and now[0] >= hands.QUIET_S
    h = hands.Hands(lambda: [Mouse([(e.EV_REL, e.REL_X, 2)])])
    h.watch()
    assert not h.wait(lambda: False, lambda: None)


def test_keys_are_not_pressed_after_the_user_took_the_mouse(engine, set_live):
    set_live("true")
    engine.op.input.dry_run = False
    engine._hands.watch = lambda: None
    engine._hands.wait = lambda _stopped, say: say() or True
    final = engine.run_goal("go back", True)["final"]
    assert "took the mouse" in final
    engine.op.input.hold_key.assert_not_called()


def draw(*labels):
    img = Image.new("RGB", (1200, 900), "white")
    for i, (x, y) in enumerate(labels):
        img.paste((i + 1, 0, 0), (x, y, x + 60, y + 20))
    return img


def make_map():
    read = []

    def read_text(img, box):
        read.append(box)
        a = np.asarray(img)[..., 0]
        found = []
        for value in range(1, 9):
            ys, xs = np.nonzero(a == value)
            if len(xs) and box[0] <= xs[0] and xs[-1] < box[2] and box[1] <= ys[0] and ys[-1] < box[3]:
                found.append(text(0, f"item {value}", int(xs[0]), int(ys[0]), 60))
        return found, 1.0

    return ScreenMap(read_text, lambda _i: ([icon(0, 5, 5)], 1.0), lambda: None, lambda: None), read


def test_only_changes_are_read_again():
    m, read = make_map()
    first = draw((100, 100), (100, 500))
    assert [t.label for t in m.read(first)[1]] == ["item 1", "item 2"] and m.last_how == "full"
    m.read(first)[1][0].label = "changed by the caller"
    assert m.last_how == "same" and len(read) == 1
    texts = m.read(draw((100, 100), (100, 500), (700, 800)))[1]
    assert sorted(t.label for t in texts) == ["item 1", "item 2", "item 3"] and m.last_how == "part"
    assert read[-1][1] > 540
    texts = m.read(draw((100, 100)))[1]
    assert [t.label for t in texts] == ["item 1"]  # what is gone from the screen is gone from the map


def test_one_changed_pixel_is_noticed():
    a = np.zeros((100, 100, 3), np.uint8)
    b = a.copy()
    b[40, 60, 2] = 1
    assert changed_areas(a, a) == [] and changed_areas(a, b) == [(60, 40, 61, 41)]


def test_a_changed_area_never_cuts_a_line_of_text():
    assert areas_to_read([(300, 100, 310, 110)], [(50, 100, 900, 120)], 1000, 800) == [(38, 5, 912, 205)]  # with room around the line


def test_failed_reading_leaves_nothing_old():
    m, _read = make_map()
    m.read(draw((100, 100)))
    good, m._read_text = m._read_text, MagicMock(side_effect=RuntimeError)
    with pytest.raises(RuntimeError):
        m.read(draw((100, 300)))
    m._read_text = good
    m.read(draw((100, 100)))
    assert m.last_how == "full"


def test_timeline_keeps_times_but_no_words(monkeypatch, tmp_path, engine):
    monkeypatch.setattr(timeline, "PATH", tmp_path / "t.jsonl")
    engine.run_goal("Open Dolphin and scroll down", False, utterance="u7")
    assert [r["event"] for r in timeline.read()["u7"]] == ["act", "act", "done"]
    assert "olphin" not in timeline.PATH.read_text()
    assert json.loads(timeline.PATH.read_text().splitlines()[0])["tool"] == "launch_app"


def test_later_steps_wait_for_the_app(engine, set_live, monkeypatch):
    set_live("true")
    engine.op.input.dry_run = False
    engine._hands.watch = lambda: None
    monkeypatch.setattr(agent_daemon, "launch_app", lambda _q: {"ok": True})
    monkeypatch.setattr(agent_daemon, "APP_START_S", 0.2)
    final = engine.run_goal("Open Dolphin and press enter", True)["final"]
    assert "took too long" in final
    engine.op.input.hold_key.assert_not_called()


def test_race_table_and_times(monkeypatch):
    answers = iter([False, False, True])
    assert race.wait_for(lambda: next(answers)) and race.wait_for(lambda: False, limit_s=0) is None
    rows = [{"task": "A", "hand_s": 5.0, "voice_s": 2.0}, {"task": "B", "hand_s": 1.0, "voice_s": 2.0}, {"task": "C", "hand_s": None, "voice_s": 1.0}]
    assert "faster in 1 of 2" in race.table(rows)


def test_race_needs_real_actions(set_live, capsys):
    set_live("false")
    assert race.main() == 1 and "Real actions are off" in capsys.readouterr().out


def test_reset_drops_early_app_and_previous_click(engine):
    engine.run_goal("click the first Delete button", False)
    assert engine._last_click is not None
    assert engine.run_early("Open Dolphin", "u1", False)["ok"]
    engine.reset_memory()
    assert not engine._early and engine._last_click is None
    engine.op.click_element.reset_mock()
    answer = engine.run_goal("no, the other one", False)
    assert "full command" in answer["final"]
    engine.op.click_element.assert_not_called()


def test_the_answer_names_the_search_words():
    url = "https://www.youtube.com/results?search_query=low+by+music"
    assert quick_commands.done_text("open_url", {"url": url}) == 'Searching YouTube for "low by music".'
    assert action_check.would_do("open_url", {"url": url}) == 'search YouTube for "low by music"'
    assert action_check.would_do("open_url", {"url": "https://www.youtube.com"}) == "open https://www.youtube.com"
