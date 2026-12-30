"""Clicks follow a look in the same request, aim at the named words, and are asked about when unclear."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import numpy as np
import pytest
from PIL import Image, ImageDraw

from waypilot import action_check, agent_clicks, agent_daemon, browser_cdp, click_target, ocr_lines, qwen4_agent
from waypilot.click_target import find, page_items, parse, screen_items
from waypilot.cross_finder import find_crosses
from waypilot.frame_finder import boxes_beside, icon_middle, is_framed
from waypilot.reflex_engine import changed_around
from waypilot.screen_layout import Frame, Output
from waypilot.xdna_vision_client import ScreenElement


def text(id_, label, x, y, w=None):
    w = w or 10 * len(label)
    letters = tuple(round(x + (i + 0.5) * w / len(label)) for i in range(len(label)))
    return ScreenElement(id_, "text", label, x + w // 2, y + 10, (x, y, x + w, y + 20), 0.9, letters=letters)


def icon(id_, x, y, label="ui_icon"):
    return ScreenElement(id_, "object", label, x + 15, y + 15, (x, y, x + 30, y + 30), 0.9)


SCREEN = [
    text(1, "Donate", 100, 10), text(2, "Create account", 200, 10), text(3, "Log in", 400, 10), icon(4, 500, 5),
    text(5, "Cats live with human beings and other animals", 100, 60),
    text(6, "Alpha report", 100, 100), text(7, "Delete", 300, 100), text(8, "Beta report", 100, 140), text(9, "Delete", 300, 140),
    text(10, "Pullrequests", 100, 200), text(11, "Erase all files", 100, 240), text(12, "Doc", 100, 280), icon(13, 100, 320, "ui_icon:Settings"),
]


@pytest.mark.parametrize("request_,name,extra", [
    ("Click Log in.", "log in", {}), ("Please click on the Donate button", "donate button", {}),
    ("Double-click Modules", "modules", {"double": True}), ("right click the Doc folder", "doc folder", {"button": "right"}),
    ("press the Search button", "search button", {}), ("Open the Doc folder", "doc folder", {"opening": True}),
    ("click Log in on this page", "log in", {"on_page": True}), ("okay, now tap Save", "save", {}),
])
def test_parse(request_, name, extra):
    t = parse(request_)
    assert t.tries[0].name.lower() == name
    assert {k: getattr(t, k) for k in ("double", "opening", "on_page")} == {"double": False, "opening": False, "on_page": False} | {k: v for k, v in extra.items() if k != "button"}
    assert t.button == extra.get("button", "left")


@pytest.mark.parametrize("request_", [
    "press enter", "open the Downloads folder", "open a new tab", "how do I click Save?", "scroll down",
    "select all", "open downloads", "open my mail", "press control s", "don't click Save", "what did you click?",
])
def test_not_a_click(request_):
    assert parse(request_) is None


@pytest.mark.parametrize("request_,kind,at", [
    ("click login", "one", (430, 20)), ("click human beings", "one", (310, 70)), ("open the doc folder", "one", (115, 290)),
    ("click the pull requests tab", "one", (160, 210)), ("click settings", "one", (115, 335)), ("click the create acount link", "one", (270, 20)),
    ("click Delete", "many", None), ("click the second Delete button", "one", (330, 150)), ("click the last delete", "one", (330, 150)),
    ("click Delete next to Alpha report", "one", (330, 110)), ("click Delete for beta report", "one", (330, 150)),
    ("click the third Delete button", "many", None), ("click report", "some", None), ("click erase", "close", None),
    ("click the checkout button", "none", None), ("click it", "none", None), ("click the button", "none", None),
])
def test_find_on_the_screen(request_, kind, at):
    found = find(parse(request_), screen_items(SCREEN, request_))
    assert found.kind == kind
    if at:
        el = next(e for e in SCREEN if e.id == found.items[0].id)
        assert (found.items[0].aim(found.name) or (el.cx, el.cy)) == at


def test_waypilots_own_words_on_the_screen_are_not_a_target():
    shown = [text(1, 'Dry run: I would click "Search".', 10, 10), text(2, "Click Search", 10, 40)]
    assert screen_items(shown, "click Search") == []


def test_find_on_a_page():
    page = page_items([
        {"id": 1, "text": "Issues", "href": "/issues"}, {"id": 2, "text": "Issues", "href": "/issues"},
        {"id": 3, "text": "Edit"}, {"id": 4, "text": "Edit", "below": True}, {"id": 5, "text": "Reply"}, {"id": 6, "text": "Reply"},
    ])
    assert [find(parse(f"click {n}"), page).kind for n in ("Issues", "Edit", "Reply", "the last Reply")] == ["one", "one", "many", "one"]


@pytest.fixture
def engine(real_actions, set_live, monkeypatch):
    set_live("false")
    op = MagicMock()
    op.return_value.input.dry_run = True
    monkeypatch.setattr(agent_daemon, "ThreeSpeedOperator", op)
    monkeypatch.setattr(agent_daemon, "LocalVoiceTTS", MagicMock())
    monkeypatch.setattr(agent_daemon, "get_window_context_line", lambda: "")
    monkeypatch.setattr(agent_daemon, "get_outputs", lambda: ["eDP-1"])
    eng = agent_daemon.WarmAgentEngine()
    eng.windows = [{"cls": "google-chrome", "caption": "Example - Google Chrome", "active": True}]
    monkeypatch.setattr(agent_daemon, "list_windows", lambda: eng.windows)
    monkeypatch.setattr(agent_daemon, "tab_in_window", lambda *_a: None)
    eng.looks = 0

    def look(op_, _region, **_k):
        eng.looks += 1
        op_.last_elements = SCREEN
        return "Annotated full image", "aW1n"

    monkeypatch.setattr(agent_daemon, "_render_som_image", look)

    def click(element_id, button="left", double=False, words=""):
        el = next(e for e in SCREEN if e.id == element_id)
        x, y = click_target.Item(el.label, el.id, (0, 0), el.bbox, el.letters).aim(words) or (el.cx, el.cy)
        return {"clicked": el.label, "x": x, "y": y, "dry_run": True}

    eng.op.click_element = MagicMock(side_effect=click)
    eng.op.verify_visual_change.return_value = {}
    eng.seen = []

    def script(*replies):
        left = eng.left = list(replies)

        def ask(*_a):
            eng.seen.append(json.loads(json.dumps(eng.messages)))
            r = left.pop(0)
            if isinstance(r, tuple):
                return {"role": "assistant", "tool_calls": [{"id": str(len(eng.seen)), "function": {"name": r[0], "arguments": json.dumps(r[1])}}]}
            return {"role": "assistant", "content": r}

        eng._ask_llm = ask

    eng.script = script
    script()
    return eng


def test_clear_match_is_clicked_without_the_model(engine):
    assert engine.run_goal("Click Log in.", False)["final"] == 'Dry run: I would click "Log in".'
    assert engine.op.click_element.call_args.args == (3,) and engine.looks == 1
    res = engine.run_goal("click human beings", False)
    assert '"x": 310' in res["log"] and res["final"] == 'Dry run: I would click "human beings".'


def test_equal_matches_are_asked_about_and_the_answer_is_used(engine):
    assert engine.run_goal("click Delete", False)["final"] == 'I see 2 items called "Delete". Which one do you mean, counting from the top?'
    engine.op.click_element.assert_not_called()
    assert engine.run_goal("the second one", False)["final"] == 'Dry run: I would click "Delete".'
    assert engine.op.click_element.call_args.args == (9,) and engine.looks == 2
    engine.run_goal("click Delete", False)
    engine.run_goal("the one next to Alpha report", False)
    assert engine.op.click_element.call_args.args == (7,)


def test_no_and_a_new_command_drop_the_question(engine):
    engine.run_goal("click Delete", False)
    assert engine.run_goal("no", False)["final"] == "Okay, nothing was done."
    engine.op.click_element.assert_not_called()
    assert [m["role"] for m in engine.messages] == ["system"]


def test_risky_near_match_needs_a_yes(engine):
    assert engine.run_goal("click erase", False)["final"] == 'The closest I can find is "Erase all files". Shall I click that?'
    engine.op.click_element.assert_not_called()
    engine.run_goal("yes", False)
    assert engine.op.click_element.call_args.args == (11,)


def test_unclear_target_goes_to_the_model_with_a_fresh_look(engine):
    engine.op.last_image = Image.new("RGB", (900, 600))
    engine.script(("click_element", {"element_id": 4}), "not reached")
    want = 'I can\'t read a name on it, but "heart icon" may be the item at the top middle of the screen. Shall I click it?'
    assert engine.run_goal("click the heart icon", False)["final"].replace("at the top of", "at the top middle of") == want
    engine.op.click_element.assert_not_called()
    assert [m["role"] for m in engine.seen[0]] == ["system", "user", "assistant", "tool", "user"] and engine.looks == 1


def test_click_without_a_look_is_refused(engine):
    engine.run_goal("Click Log in.", False)
    engine.op.click_element.reset_mock()
    engine.script(("click_element", {"element_id": 3}), ("click_xy", {"x": 430, "y": 20}), ("browser_click", {"wp_id": 3}), "Done.")
    assert engine.run_goal("start the login for me", False)["final"].startswith("That did not work. Not done:")
    engine.op.click_element.assert_not_called()
    engine.op.input.click_abs.assert_not_called()


def test_an_action_makes_the_look_out_of_date(engine):
    engine.script(("see_screen", {}), ("click_element", {"element_id": 1}), ("click_element", {"element_id": 3}), "Done.")
    engine.run_goal("sort out the donation for me", False)
    engine.op.click_element.assert_called_once()


def test_other_text_than_the_user_named_is_refused(engine):
    engine.script(("click_element", {"element_id": 1}), ("click_xy", {"x": 430, "y": 20}), "I can't find a cart button here.")
    assert engine.run_goal("click the cart button", False)["final"] == "I can't find a cart button here."
    engine.op.click_element.assert_not_called()
    engine.op.input.click_abs.assert_not_called()


def test_confirmed_icon_is_clicked_only_if_the_place_looks_the_same(engine, monkeypatch):
    engine.op.last_image = Image.new("RGB", (900, 600))
    engine.op.input.click_abs.return_value = MagicMock(action="click", params={}, dry_run=True)

    def ask():
        engine.script(("click_element", {"element_id": 4}))
        engine.run_goal("click the heart icon", False)

    ask()
    assert engine.run_goal("yes", False)["final"] == 'Dry run: I would click "heart icon" at 515, 20.'
    assert engine.op.input.click_abs.call_args.args == (515, 20)
    engine.op.input.click_abs.reset_mock()
    ask()
    assert engine.run_goal("no", False)["final"] == "Okay, nothing was done."
    ask()
    look = agent_daemon._render_som_image

    def changed(op, region, **k):
        op.last_image = Image.new("RGB", (900, 600), "white")
        return look(op, region, **k)

    monkeypatch.setattr(agent_daemon, "_render_som_image", changed)
    assert engine.run_goal("yes", False)["final"].startswith("The screen has changed")
    engine.op.input.click_abs.assert_not_called()


@pytest.mark.parametrize("name,label,want", [
    ("play video button", "[video]", "partly"), ("live chat button", "Alex", "no"), ("module index", "modules", "partly"),
    ("shopping cart", "Basket", "yes"), ("login button", "Log in", "yes"), ("second result", "How cats sleep", "yes"),
    ("video about cats", "Why cats purr", "partly"), ("Log in and type hello", "Log in", "yes"), ("large", "Medium", "no"),
])
def test_fit(name, label, want):
    assert click_target.fit(name, label) == want


COOKIES = [text(1, "We use cookies", 100, 10), text(2, "Accept all", 300, 10), text(3, "Reject all", 450, 10)]


def test_closing_a_notice_never_accepts(engine, monkeypatch):
    shown = list(COOKIES)

    def look(op, _region, **_k):
        op.last_elements = shown
        return "Annotated", "aW1n"

    monkeypatch.setattr(agent_daemon, "_render_som_image", look)
    assert engine.run_goal("Close the cookie notice", False)["final"] == 'The closest I can find is "Reject all". Shall I click that?'
    shown.pop()
    engine.script(("click_element", {"element_id": 2}))
    assert engine.run_goal("Close the cookie notice", False)["final"] == click_target.NO_WAY_TO_CLOSE
    assert engine.run_goal("yes", False)["final"] == action_check.NOT_ASKED
    engine.op.click_element.assert_not_called()
    shown.append(text(4, "Close", 450, 10))
    engine.op.click_element.side_effect = lambda *_a, **_k: {"clicked": "Close", "x": 475, "y": 20, "dry_run": True}
    assert engine.run_goal("Close the cookie notice", False)["final"] == 'Dry run: I would click "Close".'


def test_a_cross_closes_only_the_notice_it_stands_beside():
    notice = text(1, "We use cookies", 100, 500)
    far, beside, tab = text(2, "X", 900, 900, 12), text(3, "×", 700, 490, 12), text(4, "x", 300, 5, 12)
    request = "close the cookie notice"
    assert find(parse(request), screen_items([notice, far, tab])).kind == "none"
    found = find(parse(request), screen_items([notice, far, tab, beside]))
    assert (found.kind, found.spot) == ("close", (706, 500))
    cross_icon = icon(5, 700, 485)
    found = find(parse(request), screen_items([notice, far, tab, cross_icon, icon(6, 20, 485)], request, icons=True))
    assert (found.kind, found.spot) == ("close", (715, 500))
    assert "may close the" in click_target.which_one(found, (1000, 1000), True)
    assert find(parse(request), page_items([{"id": 1, "text": "X", "href": "https://x.com"}])).kind == "none"
    guard = click_target.ClickGuard()
    guard.new_request(request, lambda _r: False)
    guard.saw_screen()
    assert guard.refusal("click_element", {"element_id": 4}, [notice, tab], (1000, 1000)) and guard.question.endswith("Shall I click it?")


NEWS = [text(1, "comments", 300, 5), text(2, "42 comments", 100, 80), text(3, "7 comments", 100, 140), text(4, "Code", 500, 200), text(5, "Sort by: Newest", 600, 200),
        text(6, "The os.path module works on any system", 100, 300)]


@pytest.mark.parametrize("request_,kind,ids", [
    ("open the comments for the first story", "some", [1]), ("click the comments for the first story", "some", [1]),
    ("click the green Code button", "one", [4]), ("open the sort by dropdown", "one", [5]), ("take me to code", "one", [4]),
    ("click the os.path link", "one", [6]),
])
def test_requests_that_went_wrong_on_the_machine(request_, kind, ids):
    found = find(parse(request_), screen_items(NEWS))
    assert (found.kind, [i.id for i in found.items]) == (kind, ids)


def test_model_click_in_a_sentence_aims_at_the_words():
    guard = click_target.ClickGuard()
    guard.new_request("click the os.path link", lambda _r: False)
    assert guard.words_for(NEWS[5]) == "os.path"


def test_counted_items_are_confirmed_by_sight(engine):
    engine.script(("click_element", {"element_id": 5}), "Done.")
    assert engine.run_goal("click the second result", False)["final"] == 'Dry run: I would click "Cats live with human beings and other animals".'
    engine.script(("click_element", {"element_id": 2}))
    assert engine.run_goal("click the second result", False)["final"] == 'The closest I can find is "Create account". Shall I click that?'


def test_the_model_gets_a_short_list(engine):
    engine.script("There is no such icon here.")
    engine.run_goal("click the heart icon", False)
    listed = engine.seen[0][3]["content"]
    assert "3 Log in @430,20" in listed and "4 (icon) @515,20" in listed
    assert len(listed) < 0.5 * sum(len(e.to_compact_line()) + 1 for e in SCREEN)
    assert click_target.short_page_list([{"id": 7, "tag": "a", "text": "Doc", "href": "/doc"}]).endswith("7 a: Doc")


@pytest.mark.parametrize("reply,want", [
    ("I can't see it.", True), ("There's no play button on this page.", True), ("The bell isn't visible.", True),
    ("I didn't click it yet.", False), ("I clicked it.", False), ("Clicking it now, no problem.", False),
])
def test_says_it_is_not_there(reply, want):
    assert action_check.says_it_is_not_there(reply) is want


def cross_at(image, x, y, r=8, fill="black"):
    draw = ImageDraw.Draw(image)
    draw.line([(x - r, y - r), (x + r, y + r)], fill=fill, width=2)
    draw.line([(x + r, y - r), (x - r, y + r)], fill=fill, width=2)


@pytest.mark.parametrize("back,ink", [("white", "black"), ("#222222", "#eeeeee"), ("#00aa55", "white")])
def test_drawn_cross_is_found(back, ink):
    pytest.importorskip("cv2")
    image = Image.new("RGB", (900, 200), back)
    cross_at(image, 700, 60, fill=ink)
    draw = ImageDraw.Draw(image)
    draw.line([(100, 60), (116, 60)], fill=ink, width=2)  # a plus sign
    draw.line([(108, 52), (108, 68)], fill=ink, width=2)
    draw.rectangle([200, 50, 216, 66], outline=ink)
    draw.ellipse([300, 50, 316, 66], outline=ink)
    (box,) = find_crosses(image, (0, 0, 900, 200))
    assert abs((box[0] + box[2]) / 2 - 700) <= 1 and abs((box[1] + box[3]) / 2 - 60) <= 1


def test_notice_with_a_drawn_cross(engine, monkeypatch):
    pytest.importorskip("cv2")
    picture = Image.new("RGB", (900, 600), "white")
    cross_at(picture, 700, 20)
    cross_at(picture, 700, 400)  # belongs to something else

    def look(op, _region, **_k):
        op.last_elements, op.last_image = COOKIES[:2], picture
        return "Annotated", "aW1n"

    monkeypatch.setattr(agent_daemon, "_render_som_image", look)
    engine.op.input.click_abs.return_value = MagicMock(action="click", params={}, dry_run=True)
    assert engine.run_goal("close the cookie notice", False)["final"].endswith('may close the "cookie notice". Shall I click it?')
    engine.run_goal("yes", False)
    x, y = engine.op.input.click_abs.call_args.args
    assert abs(x - 700) <= 1 and abs(y - 20) <= 1


def test_workflows_are_only_saved_on_request(engine, monkeypatch):
    save = MagicMock(return_value={"ok": True})
    monkeypatch.setattr(agent_daemon, "save_workflow", save)
    call = ("save_workflow", {"name": "x", "steps": []})
    engine.script(call, "Saved.")
    assert "did not ask" in engine.run_goal("please save for later", False)["final"]
    engine.script(call, "Saved.")
    assert engine.run_goal("save these steps as a workflow", False)["final"] == "Dry run: I would save the workflow x."
    save.assert_not_called()


def test_hit_and_press_name_buttons_but_not_keys():
    page = page_items([{"id": 1, "text": "Save for later"}, {"id": 2, "text": "S"}])
    assert find(parse("Hit save for later"), page).kind == "one"
    for keys in ("press s", "hit enter", "press control s", "press the down arrow", "press F5", "press alt f4"):
        assert parse(keys) is None


def test_counted_comments_are_offered_without_the_model():
    rows = [text(1, "comments", 300, 5), *(text(n, f"{n * 7} comments", 100, 60 * n) for n in (2, 3, 4))]
    found = find(parse("open the comments for the second story"), screen_items(rows))
    assert (found.kind, found.items[0].id) == ("close", 3)


def test_title_is_clicked_and_the_text_below_it_is_not(engine):
    title = ScreenElement(1, "text", "How cats learned to purr", 200, 112, (100, 100, 300, 124), 0.9)
    below = ScreenElement(2, "text", "Some words about this result", 200, 138, (100, 130, 300, 146), 0.9)
    guard = click_target.ClickGuard()
    for element, refused in ((1, False), (2, True), (3, True)):
        guard.new_request("open the second result link", lambda _r: False)
        guard.saw_screen()
        assert bool(guard.refusal("click_element", {"element_id": element}, [title, below, icon(3, 5, 5)], (900, 600))) is refused


@pytest.mark.parametrize("words,want", [("sort by dropdown", 2), ("sort by", 1), ("email field", 4), ("country dropdown", 5)])
def test_label_beside_a_box(words, want):
    form = [text(1, "Sort by", 100, 10), text(2, "Newest", 190, 10), text(3, "Email", 100, 100), text(4, "you@example.com", 100, 130), text(5, "Country: Spain", 400, 100)]
    boxes = {form[1].bbox, form[3].bbox, form[4].bbox}
    assert [i.id for i in find(parse(f"click the {words}"), screen_items(form), boxes.__contains__).items] == [want]


@pytest.mark.parametrize("words,label", [("email field", "Email"), ("sort by dropdown", "Sort by")])
@pytest.mark.parametrize("beside", ["Subscribe", "Send", "Delete", "Go", "Later"])
@pytest.mark.parametrize("inside", [True, False])
def test_button_beside_a_box_is_never_taken_for_it(words, label, beside, inside):
    row = [text(1, label, 100, 10), text(2, beside, 190, 10)]
    if not inside and beside == "Later":
        return  # words without a box beside a boxed text: that is a label and its choice
    boxes = {row[1].bbox} | ({row[0].bbox} if inside else set())
    assert [i.id for i in find(parse(f"click the {words}"), screen_items(row), boxes.__contains__).items] == [1]
    assert [i.id for i in find(parse(f"click the {words}"), screen_items(row)).items] == [1]  # no picture to check


def test_words_in_a_drawn_box():
    pytest.importorskip("cv2")
    image = Image.new("RGB", (600, 200), "white")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle([50, 50, 250, 90], 6, outline="#bbbbbb")
    draw.rectangle([300, 50, 400, 90], fill="#0066cc")
    for x, y in ((62, 63), (320, 63), (62, 140)):
        draw.text((x, y), "Email", fill="black" if x < 300 else "white")
    assert [is_framed(image, (x, y, x + 32, y + 14)) for x, y in ((62, 63), (320, 63), (62, 140))] == [True, True, False]


def test_choices_and_names_without_a_kind():
    sizes = [text(1, "Small", 10, 10), text(2, "Medium", 100, 10), text(3, "Large", 200, 10), text(4, "Index of Dolphin species", 10, 90)]
    assert [i.id for i in find(parse("choose large"), screen_items(sizes)).items] == [3]
    assert find(parse("open Dolphin"), screen_items(sizes)).kind == "none"  # only an exact name counts


def test_browser_back_button_uses_the_keyboard(engine, monkeypatch):
    engine.op.input.hold_key.return_value = MagicMock(action="hold_key", params={}, dry_run=True)
    assert engine.run_goal("click the back button", False)["final"] == "Dry run: I would press alt+left."
    assert "focus_window" not in str(engine.messages[1:])
    engine.windows[0]["active"] = False  # the user is working on the other monitor
    log = engine.run_goal("click the back button", False)["log"]
    assert log.index("would_focus") < log.index("hold_key") and engine.op.input.hold_key.call_count == 2
    engine.windows = [{"cls": "org.kde.konsole", "caption": "~", "active": True}]
    engine.script("I can't see one.")
    engine.run_goal("click the back button", False)
    assert engine.op.input.hold_key.call_count == 2


def test_missing_name_on_a_page_offers_to_scroll(engine, monkeypatch):
    engine.op.input.scroll.return_value = MagicMock(action="scroll", params={}, dry_run=True)
    offer = 'I can\'t find "gift card" on this screen. Shall I scroll down and look again?'
    assert engine.run_goal("click the gift card button", False)["final"] == offer
    assert engine.run_goal("yes", False)["final"] == "Dry run: I would scroll down."
    engine.run_goal("click the gift card button", False)
    assert engine.run_goal("no", False)["final"] == "Okay, nothing was done."


def test_scrolling_goes_on_to_the_end_of_the_page(engine, set_live, monkeypatch):
    set_live("true")
    monkeypatch.setattr(agent_daemon.time, "sleep", lambda _s: None)
    monkeypatch.setattr(agent_daemon, "get_outputs", lambda: ["HDMI-A-1", "eDP-1"])
    monkeypatch.setattr(agent_daemon, "read_stream_frame", lambda: None)
    engine.op.input.scroll.return_value = MagicMock(action="scroll", params={}, dry_run=False)
    pictures = [Image.new("RGB", (900, 600), c) for c in ("white", "gray", "gray", "white")]

    def look(op, _region, **_k):
        op.last_elements, op.last_image = SCREEN, pictures.pop(0)
        return "Annotated", "aW1n"

    monkeypatch.setattr(agent_daemon, "_render_som_image", look)
    first = engine.run_goal("click the gift card button", True)["final"]
    assert first.endswith(click_target.SCROLL) and engine.run_goal("yes", True)["final"] == first
    assert engine.run_goal("yes", True)["final"].endswith("Shall I look on the other one?")  # the end was reached
    switch = MagicMock(return_value={"ok": True, "watching": "eDP-1"})
    monkeypatch.setattr(agent_daemon, "switch_monitor", switch)
    assert engine.run_goal("yes", True)["final"].startswith('I can\'t find "gift card"')  # the first request, not "yes"
    switch.assert_called_once_with("other")


def test_missing_name_is_told_without_the_model(engine):
    engine.windows = [{"cls": "org.kde.kate", "caption": "x", "active": True}]
    assert engine.run_goal("click the gift card button", False)["final"] == 'I can\'t find "gift card" on this screen.'
    assert [m["role"] for m in engine.messages] == ["system"]
    for descriptive in ("click the search button", "click the second result", "click the video about cats"):
        engine.script("I can't see it.")  # not asked a second time
        assert engine.run_goal(descriptive, False)["final"] == "I can't see it."


@pytest.fixture
def two_screens(engine, monkeypatch):
    engine.windows = [{"cls": "org.kde.kate", "caption": "x", "active": True}]
    monkeypatch.setattr(agent_daemon, "get_outputs", lambda: ["HDMI-A-1", "eDP-1"])
    monkeypatch.setattr(agent_daemon, "read_stream_frame", lambda: None)
    monkeypatch.setattr(agent_daemon, "switch_monitor", MagicMock(return_value={"ok": True, "watching": "eDP-1"}))
    return engine


def test_missing_name_offers_the_other_screen_once(two_screens):
    offer = 'I can\'t find "gift card" on this screen. Shall I look on the other one?'
    assert two_screens.run_goal("click the gift card button", False)["final"] == offer
    assert two_screens.run_goal("no", False)["final"] == "Okay, nothing was done."
    agent_daemon.switch_monitor.assert_not_called()
    two_screens.run_goal("click the gift card button", False)
    assert two_screens.run_goal("yes", False)["final"] == 'I can\'t find "gift card" on this screen.'
    agent_daemon.switch_monitor.assert_called_once_with("other")
    assert [m["role"] for m in two_screens.messages] == ["system"]


def test_named_screen_is_looked_at_first(two_screens):
    assert two_screens.run_goal("click Donate on the TV", False)["final"] == 'Dry run: I would click "Donate".'
    agent_daemon.switch_monitor.assert_called_once_with("external")
    agent_daemon.switch_monitor.return_value = {"ok": False, "error": "eDP-1 is not shared."}
    two_screens.op.click_element.reset_mock()
    assert two_screens.run_goal("click Donate on the other monitor", False)["final"] == "That did not work. eDP-1 is not shared."
    two_screens.op.click_element.assert_not_called()


def test_position_given_by_the_user_needs_no_look():
    guard = click_target.ClickGuard()
    guard.new_request("click at 500, 300", lambda _r: False)
    assert guard.refusal("click_xy", {"x": 500, "y": 300}, []) is None
    assert guard.refusal("click_xy", {"x": 501, "y": 300}, []) is not None


def test_open_folder_on_a_page_is_a_click(engine):
    assert engine.run_goal("Open the Doc folder", False)["final"] == 'Dry run: I would click "Doc".'
    engine.windows = [{"cls": "org.kde.konsole", "caption": "~", "active": True}]
    engine.script(("launch_app", {"query": "dolphin"}), "ok")
    assert engine.run_goal("Open the Doc folder", False)["final"] == "Dry run: I would open dolphin."


def test_chrome_tools_are_used_when_its_page_is_in_front(engine, monkeypatch):
    monkeypatch.setattr(agent_daemon, "tab_in_window", lambda *_a: "tab1")
    asked = MagicMock(return_value={"ok": True, "elements": [{"id": 1, "text": "Donate"}, {"id": 2, "text": "Log in"}]})
    monkeypatch.setattr(agent_daemon, "browser_get_elements", asked)
    res = engine.run_goal("Click Log in", False)
    assert res["final"] == 'Dry run: I would click "Log in" in Chrome.' and engine.looks == 0
    assert '"would_browser_click": 2' in res["log"] and asked.call_args.kwargs["tab_query"] == "tab1"
    engine.run_goal("click Create account", False)  # not on the page, but on the screen
    assert engine.looks == 1 and engine.op.click_element.call_args.args == (2,)


def test_window_is_matched_to_its_page(monkeypatch):
    pages = [{"id": "a", "title": "Issues"}, {"id": "b", "title": "Issues · python/cpython"}, {"id": "c", "title": "Same"}, {"id": "d", "title": "Same"}]
    monkeypatch.setattr(browser_cdp, "_fetch_raw_pages", lambda _b: pages)
    got = [browser_cdp.tab_in_window(c) for c in ("Issues - Google Chrome", "Issues · python/cpython - Google Chrome", "Same - Google Chrome", "Mail - Google Chrome")]
    assert got == ["a", "b", None, None]


# --- reading ------------------------------------------------------------------


def ocr_line(chars, start, step=10, y=(0, 20)):
    """An OCR result whose letters stand at the given places."""
    boxes = [[[x, y[0]], [x + step - 2, y[0]], [x + step - 2, y[1]], [x, y[1]]] for x in start]
    x2 = start[-1] + step
    return [[[start[0], y[0]], [x2, y[0]], [x2, y[1]], [start[0], y[1]]], chars, 0.9, boxes, list(chars), [0.9] * len(chars)]


def test_line_is_split_at_separators():
    image = np.full((20, 200, 3), 255, np.uint8)
    line = ocr_line("next|index", [10 * i for i in range(10)])
    image[5:15, :100] = 0
    items = ocr_lines.split_line(image, line)
    assert [i.text for i in items] == ["next", "index"] and items[1].bbox[0] == 50


def test_line_is_split_at_wide_gaps_only():
    image = np.full((20, 200, 3), 255, np.uint8)
    start = [0, 10, 24, 34, 60, 70]  # "ab cd", then a gap, then "ef"
    for x in start:
        image[5:15, x:x + 8] = 0
    items = ocr_lines.split_line(image, ocr_line("abcdef", start))
    assert [i.text for i in items] == ["abcd", "ef"]
    assert items[1].bbox[0] >= 58 and items[1].letters == (64, 74)
    assert [i.text for i in ocr_lines.split_line(image, ocr_line("abcdef", start)[:3])] == ["abcdef"]  # no letter positions


def test_neighbouring_links_are_separate_targets():
    rapid = pytest.importorskip("rapidocr_onnxruntime")
    if isinstance(rapid, MagicMock):
        pytest.skip("OCR is not installed")
    from PIL import ImageFont

    image = Image.new("RGB", (900, 200), "white")
    draw, font, x = ImageDraw.Draw(image), ImageFont.load_default(22), 40
    places = {}
    for word in ("Donate", "Create account", "Log in"):
        w = int(draw.textlength(word, font=font))
        draw.text((x, 80), word, fill="black", font=font)
        places[word] = (x, x + w)
        x += w + 18
    op = MagicMock()
    op.parser.ocr = rapid.RapidOCR(use_cls=False)
    elements, _ms = qwen4_agent._detect_ocr_region(op, image, (0, 0, 900, 200))
    for word, (x1, x2) in places.items():
        found = find(parse(f"click {word}"), screen_items(qwen4_agent._merge_npu_and_ocr([], elements)))
        assert found.kind == "one" and x1 < found.items[0].order[1] < x2


def test_name_that_was_split_is_still_found():
    parts = [text(1, "Log", 100, 10), text(2, "in", 137, 12), text(3, "Log", 100, 90), text(4, "out", 400, 90)]
    found = find(parse("click Log in"), screen_items(parts))
    assert (found.kind, [i.id for i in found.items]) == ("one", [1])


def test_texts_in_one_box_stay_separate():
    group = ScreenElement(0, "object", "ui_icon", 250, 20, (90, 0, 480, 40), 0.9)
    merged = qwen4_agent._merge_npu_and_ocr([group, icon(0, 500, 100)], [*SCREEN[:3], text(0, "OK", 505, 105)])
    assert sorted(e.label for e in merged) == ["Create account", "Donate", "Log in", "ui_icon", "ui_icon:OK"]


@pytest.mark.parametrize("color,clicked", [("white", False), ("black", True)])
def test_slow_answer_needs_the_same_screen(engine, monkeypatch, color, clicked):
    monkeypatch.setattr(agent_daemon, "LOOK_EXPIRES_SECONDS", -1.0)
    engine.op.last_image = Image.new("RGB", (900, 600))
    engine.op.capturer.capture.return_value = (Image.new("RGB", (900, 600), color), 1.0)
    engine.script(("see_screen", {}), ("click_element", {"element_id": 3}), "Done.")
    engine.run_goal("start the login for me", False)
    assert engine.op.click_element.called is clicked


def test_spot_moves_to_the_middle_of_the_icon():
    pytest.importorskip("cv2")
    image = Image.new("RGB", (600, 300), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle([150, 100, 330, 160], outline="gray")  # the button
    draw.regular_polygon((240, 130, 12), 5, outline="black")
    x, y = icon_middle(image, (216, 130))
    assert abs(x - 240) <= 2 and abs(y - 130) <= 3
    assert icon_middle(image, (500, 250)) == (500, 250)


def test_tick_and_untick(engine, monkeypatch):
    monkeypatch.setattr(agent_daemon, "tab_in_window", lambda *_a: "tab1")
    box = {"id": 1, "tag": "input", "text": "Send me news", "type": "checkbox", "checked": True}
    monkeypatch.setattr(agent_daemon, "browser_get_elements", lambda **_k: {"ok": True, "elements": [box]})
    assert engine.run_goal("tick send me news", False)["final"] == '"Send me news" is already ticked.'
    assert engine.run_goal("untick send me news", False)["final"] == 'Dry run: I would click "Send me news" in Chrome.'
    assert find(parse("check the weather"), page_items([box])).kind == "none"


def test_box_is_seen_although_the_words_were_read_too_tall():
    pytest.importorskip("cv2")
    image = Image.new("RGB", (600, 200), "white")
    ImageDraw.Draw(image).rectangle([200, 60, 400, 124], outline="gray")
    assert is_framed(image, (215, 60, 300, 126)) and not is_framed(image, (60, 60, 150, 126))


def test_small_changes_after_a_click():
    before = Image.new("RGB", (900, 600), "white")
    pointer, opened = before.copy(), before.copy()
    ImageDraw.Draw(pointer).polygon([(300, 300), (300, 330), (320, 322)], fill="black")
    ImageDraw.Draw(opened).rectangle([280, 380, 400, 460], outline="black")
    assert not changed_around(before, pointer, (300, 300))
    assert changed_around(before, opened, (300, 300))


def test_answer_uses_the_users_words_and_no_false_alarm(engine):
    engine.op.verify_visual_change.return_value = {"screen_changed": "unclear"}
    engine.op.click_element.side_effect = lambda *_a, **_k: {"clicked": "Pullrequests", "x": 1, "y": 1, "dry_run": False}
    assert engine.run_goal("click pull requests", False)["final"] == 'I clicked "Pull requests".'


def test_a_dropdown_is_clicked_and_not_its_label():
    pytest.importorskip("cv2")
    image = Image.new("RGB", (900, 400), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle([132, 36, 260, 64], outline="gray")  # read together with its label
    draw.rectangle([120, 136, 320, 164], outline="gray")  # empty
    items = screen_items([text(1, "Sort by Featured", 60, 40), text(2, "Email", 60, 140), text(3, "Notes Delete", 60, 300)])
    framed, beside = (lambda box: is_framed(image, box)), (lambda box: boxes_beside(image, box))
    found = find(parse("click the sort by dropdown"), items, framed, beside)
    assert found.kind == "one" and 185 <= found.spot[0] <= 205 and 45 <= found.spot[1] <= 55
    found = find(parse("click the email field"), items, framed, beside)
    assert found.items == [items[1]] and 215 <= found.spot[0] <= 225 and 145 <= found.spot[1] <= 155
    assert find(parse("click email"), items, framed, beside).spot is None
    assert find(parse("click the notes field"), items, framed, beside).name.lower() == "notes"


@pytest.fixture
def tv(two_screens, monkeypatch):
    """Chrome is active on the TV while Waypilot watches the built-in screen."""
    outputs = [Output("eDP-1", 0, 0, 1463, 914, 1.75), Output("HDMI-A-1", 1463, 0, 3072, 1728, 1.25)]
    watched = {"name": "eDP-1"}

    def switch(query="other"):
        other = next(o.name for o in outputs if o.name != watched["name"])
        watched["name"] = {"external": "HDMI-A-1", "built-in": "eDP-1", "other": other}.get(query, query)
        return {"ok": True, "watching": watched["name"]}

    monkeypatch.setattr(agent_daemon, "get_outputs", lambda: outputs)
    monkeypatch.setattr(agent_daemon, "read_stream_frame", lambda: Frame(1, 1, monitor=watched["name"]))
    monkeypatch.setattr(agent_daemon, "find_output", lambda _frame, outs: next(o for o in outs if o.name == watched["name"]))
    monkeypatch.setattr(agent_daemon, "is_shared", lambda _name: True)
    monkeypatch.setattr(agent_daemon, "switch_monitor", MagicMock(side_effect=switch))
    two_screens.windows = [
        {"cls": "org.kde.kate", "caption": "x", "active": False, "monitor": "eDP-1"},
        {"cls": "google-chrome", "caption": "Example - Google Chrome", "active": True, "monitor": "HDMI-A-1"},
    ]
    two_screens.watched = watched
    return two_screens


def test_click_follows_the_active_window_to_the_other_screen(tv):
    assert tv.run_goal("click Donate", False)["final"] == 'Dry run: I would click "Donate".'
    agent_daemon.switch_monitor.assert_called_once_with("HDMI-A-1")
    tv.run_goal("click Donate", False)
    agent_daemon.switch_monitor.assert_called_once()  # it is there already


def test_scrolling_happens_on_the_users_screen(tv):
    tv.op.input.scroll.return_value = MagicMock(action="scroll", params={}, dry_run=True)
    assert tv.run_goal("scroll down", False)["final"] == "Dry run: I would scroll down."
    assert tv.watched["name"] == "HDMI-A-1" and tv.op.input.frame.monitor == "HDMI-A-1"
    tv.run_goal("switch to the built-in screen", False)
    tv.run_goal("scroll down", False)
    assert tv.op.input.frame.monitor == "eDP-1"


def test_the_users_own_choice_of_a_screen_stands(tv):
    tv.windows[0]["active"], tv.windows[1]["active"] = True, False
    tv.run_goal("switch to the TV", False)
    tv.cancel()  # forgets the conversation, but not the screen
    tv.run_goal("click Donate", False)
    assert tv.watched["name"] == "HDMI-A-1"
    tv.windows[0]["cls"] = "org.kde.konsole"  # now they work in another window
    tv.run_goal("click Donate", False)
    assert tv.watched["name"] == "eDP-1"


def test_other_screen_after_following(tv):
    tv.windows[1]["cls"] = "org.kde.konsole"
    offer = 'I can\'t find "gift card" on the external screen. Shall I look on the other one?'
    assert tv.run_goal("click the gift card button", False)["final"] == offer
    assert tv.run_goal("yes", False)["final"] == 'I can\'t find "gift card" on this screen.'
    assert tv.watched["name"] == "eDP-1"


def test_opening_a_folder_does_not_follow_another_app(tv):
    tv.windows[1]["cls"] = "org.kde.dolphin"
    tv.script("I can't.", "I can't.")
    tv.run_goal("open the doc folder", False)
    agent_daemon.switch_monitor.assert_not_called()


@pytest.mark.parametrize("request_", ["click Donate", "scroll down", "click Donate and press escape", "click Donate and type hello"])
def test_a_screen_that_is_not_shared_stops_everything(tv, monkeypatch, request_):
    monkeypatch.setattr(agent_daemon, "is_shared", lambda _name: False)  # KDE would ask
    assert "I can't see the screen with" in tv.run_goal(request_, False)["final"]
    agent_daemon.switch_monitor.assert_not_called()
    for act in (tv.op.click_element, tv.op.input.scroll, tv.op.input.hold_key, tv.op.input.paste_text):
        act.assert_not_called()


@pytest.mark.parametrize("request_", ["click Donate", "click Donate and press escape", "click Donate and type hello"])
def test_failed_follow_does_nothing_more(tv, request_):
    agent_daemon.switch_monitor.side_effect = lambda _q: {"ok": False, "error": "The capture service did not switch."}
    assert "The capture service did not switch." in tv.run_goal(request_, False)["final"]
    for act in (tv.op.click_element, tv.op.input.hold_key, tv.op.input.paste_text):
        act.assert_not_called()


def test_going_back_to_a_window_ends_the_choice(tv):
    tv.windows[0]["active"], tv.windows[1]["active"] = False, True
    tv.run_goal("switch to the built-in screen", False)
    tv.run_goal("click Donate", False)
    assert tv.watched["name"] == "eDP-1"
    tv.windows[0]["active"], tv.windows[1]["active"] = True, False
    tv.run_goal("click Donate", False)
    tv.windows[0]["active"], tv.windows[1]["active"] = False, True
    tv.run_goal("click Donate", False)
    assert tv.watched["name"] == "HDMI-A-1"


@pytest.mark.parametrize("request_", ["In the email it says Donate.", "On the website it says Donate.", "On top of that, it says Donate.", "Over the weekend it says Donate.", "In the middle of the article it says Donate."])
def test_an_ordinary_sentence_after_a_miss_is_no_click(engine, request_):
    engine.windows = [{"cls": "org.kde.kate", "caption": "x", "active": True}]
    engine.run_goal("click the gift card button", False)
    engine.script("Okay.", "Okay.", "Okay.")
    engine.run_goal(request_, False)
    engine.op.click_element.assert_not_called()


def test_shopping_is_a_name_and_not_an_icon():
    assert [parse(f"click {n}").missing_name for n in ("shopping", "the shopping tab", "the shopping cart", "the shopping icon")] == ["shopping", "shopping", "", ""]
    assert parse("click the one just below the search bar, it says Shopping").words == "Shopping"


def test_a_description_after_a_miss_is_a_new_try(engine):
    engine.windows = [{"cls": "org.kde.kate", "caption": "x", "active": True}]
    engine.run_goal("click the gift card button", False)
    assert engine.run_goal("Just below the search bar, it says Donate.", False)["final"] == 'Dry run: I would click "Donate".'
    engine.script("Nothing to do.", "Nothing to do.", "Nothing to do.")
    engine.run_goal("Just below the search bar, it says Donate.", False)
    assert engine.op.click_element.call_count == 1  # nothing was missed this time


@pytest.mark.parametrize("first", ["Ima", "Ima ges", "Free images of cats and dogs"])
@pytest.mark.parametrize("later,final", [("white", 'Dry run: I would click "Images".'), ("black", "The screen changed while I was reading it, so nothing was clicked. Please ask again.")])
def test_small_text_on_a_4k_screen_is_read_again(engine, monkeypatch, first, later, final):
    seen = []

    def look(op, _region, **_k):
        op.last_elements, op.last_image = [text(1, first, 2000, 700)] if first != "Ima ges" else [text(1, "Ima", 2000, 700), text(2, "ges", 2032, 700)], Image.new("RGB", (3840, 2160), "white")
        return "Annotated", "aW1n"

    def read(_op, _img, box):
        seen.append(box)
        return [text(0, "Images", 2000, 300)], 1.0  # both halves see it, because they overlap

    def click(element_id, **_k):
        return {"clicked": next(e.label for e in engine.op.last_elements if e.id == element_id), "x": 1, "y": 1, "dry_run": True}

    monkeypatch.setattr(agent_daemon, "_render_som_image", look)
    monkeypatch.setattr(agent_clicks, "_detect_ocr_region", read)
    engine.op.click_element = MagicMock(side_effect=click)
    engine.op.capturer.capture.return_value = (Image.new("RGB", (3840, 2160), later), 1.0)
    assert engine.run_goal("click Images", False)["final"] == final
    assert seen == [(0, 0, 2080, 2160), (1760, 0, 3840, 2160)]


@pytest.mark.parametrize("place", ["Just below the search bar,", "At the top of the page", "On the left,", "In the top right corner", "It's in the middle of the screen,", "Next to Images"])
def test_a_place_after_a_miss_is_a_new_try(engine, place):
    engine.windows = [{"cls": "org.kde.kate", "caption": "x", "active": True}]
    engine.run_goal("click the gift card button", False)
    assert engine.run_goal(f"{place} it says Donate.", False)["final"] == 'Dry run: I would click "Donate".'
