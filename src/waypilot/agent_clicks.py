"""Visual & DOM click-by-name orchestration for `WarmAgentEngine`."""
from __future__ import annotations

import json
import re
import sys
from dataclasses import replace
from typing import Any

import numpy as np
from PIL import Image

from waypilot import action_check, click_target, corrections, screen_guard
from waypilot.capture import compute_frame_delta
from waypilot.cross_finder import find_crosses
from waypilot.desktop_ops import app_name
from waypilot.frame_finder import boxes_beside, is_framed
from waypilot.qwen4_agent import OCR_WIDTH, _detect_ocr_region
from waypilot.xdna_vision_client import ScreenElement


def _daemon() -> Any:
    return sys.modules["waypilot.agent_daemon"]


class ClickMixin:
    """Handles visual and Chrome-DOM clicking by name without waking the LLM."""

    _looked_on = "this screen"

    def _chrome_tab(self) -> str | None:
        """The controllable page that a click request is about, if Chrome is what the user is looking at."""
        d = _daemon()
        target = self._clicks.target
        windows = [w for w in d.list_windows() if not w.get("minimized")]
        chrome = [w for w in windows if re.search("chrom(e|ium)", str(w.get("cls", "")), re.I)]
        front = self._front_window(windows)
        window = front if front in chrome else chrome[0] if len(chrome) == 1 and target and target.on_page else None
        return d.tab_in_window(str(window.get("caption", "")), self.cfg.browser.cdp_url) if window else None

    @staticmethod
    def _place(window: dict[str, Any] | None) -> tuple[str, str] | None:
        return (str(window.get("cls", "")), str(window.get("monitor") or "")) if window else None

    def _active_place(self) -> tuple[str, str] | None:
        """(class, monitor) of the window that the user is working in."""
        return self._place(next((w for w in _daemon().list_windows() if w.get("active") and not w.get("minimized")), None))

    def _follow_user(self, log_lines: list[str], browser_only: bool = False) -> str:
        """Watch the screen with the active window before clicking by name, scrolling or waiting for words.

        Returns what went wrong, or ''. The user's own choice of a screen stands until they work in another window.
        """
        d = _daemon()
        outputs = d.get_outputs()
        frame = d.read_stream_frame() if len(outputs) > 1 else None
        if frame is None:
            return ""
        watched = d.find_output(frame, outputs)
        active = next((w for w in d.list_windows() if w.get("active") and not w.get("minimized")), None)
        place = self._place(active)
        if watched is None or active is None or place is None or place == self._chosen_over:
            return ""
        self._chosen_over = None  # they work in another window now, so going back to that one counts again
        if place[1] in ("", watched.name):
            return ""
        if browser_only and not re.search("chrom|firefox|browser|edge", place[0], re.I):
            return ""  # "open settings" is not about this window
        output = next((o for o in outputs if o.name == place[1]), None)
        if output is None:
            return ""
        if not d.is_shared(output.name):  # switching would make KDE ask
            app = app_name(place[0])
            return f"I can't see the screen {f'with {app} on it' if app else 'you are working on'} yet. Say \"switch to the other screen\", and KDE will ask to share it."
        res = d.switch_monitor(output.name)
        log_lines.append(f"  -> switch_monitor({output.name}), where the active window is\n  <- {json.dumps(res)[:220]}")
        if not res.get("ok"):
            failures = action_check.Failures()
            failures.add_result("switch_monitor", json.dumps(res))
            return failures.correct("")
        self._looked_on = "the built-in screen" if d.is_built_in(output) else "the external screen"
        return ""

    def _click(self, goal: str, log_lines: list[str]) -> str | None:
        """Look for what the user wants clicked, and click it if exactly one thing fits.

        Returns None to leave the request to the model, with what was seen in self._look.
        """
        d = _daemon()
        target = self._clicks.target
        if target is None or action_check.is_vague(goal):
            return None
        two_screens = len(d.get_outputs()) > 1
        self._looked_on = "this screen"
        if two_screens and self._screens.may_offer() and (screen := screen_guard.requested_monitor(goal)):
            # Look on the screen that the user named, not on the one that happens to be watched.
            target = click_target.parse(screen_guard.without_screen(goal))
            if target is None or screen_guard.requested_monitor(screen_guard.without_screen(goal)):
                return None
            result, _img = self._run_tool_call(self._tool_call("switch_monitor", {"monitor": screen}), log_lines)
            log_lines.append(f"  <- {result[:220]}")
            if '"ok": true' not in result:
                failures = action_check.Failures()
                failures.add_result("switch_monitor", result)
                self._failed = True  # so that later steps do not go to the wrong place
                return failures.correct("")
            self._clicks.target = target
        elif two_screens and self._screens.may_offer() and self._clicks.said == goal and (problem := self._follow_user(log_lines, target.opening or target.closing)):
            self._failed = True
            return problem  # an answer to a question stays on the screen that the question was about
        if target.spot:
            return self._click_confirmed(target, goal, log_lines)
        if target.opening or target.closing:
            windows = [w for w in d.list_windows() if not w.get("minimized")]
            if target.exact:  # "open settings" mostly means an app
                front = self._front_window(windows)
                windows = [front] if front else []
            if not any(re.search("chrom|firefox|browser|edge", str(w.get("cls", "")), re.I) for w in windows):
                return None

        said = self._clicks.said
        at_the_end = False
        before = None
        if target.scroll:
            tc = self._tool_call("scroll", {"clicks": -8, **self._middle_of_screen()})
            before = self.op.last_image
            if self.op.input.dry_run:
                return self._finish(goal, tc, log_lines, "")
            result, _img = self._run_tool_call(tc, log_lines)
            log_lines.append(f"  <- {result[:220]}")
            d.time.sleep(0.4)  # smooth scrolling
            self.op.capturer.capture()
        found, tool, look = click_target.Found("none"), "", []
        plain = target.button == "left" and not target.double and not any(t.anchor for t in target.tries)
        if plain and (tab := self._chrome_tab()) is not None:
            tc = self._tool_call("browser_get_elements", {"limit": 150, "tab_query": tab})
            result, _img = self._run_tool_call(tc, log_lines)
            log_lines.append(f"  <- {result[:220]}")
            elements = json.loads(result).get("elements") or []
            if target.missing_name and click_target.find(target, click_target.page_items(elements)).kind == "none":
                # The rest of the page. A click there scrolls by itself.
                word = max(click_target.content_words(target.missing_name) or [target.missing_name], key=len)
                tc = self._tool_call("browser_get_elements", {"limit": 150, "tab_query": tab, "filter_text": word})
                result, _img = self._run_tool_call(tc, log_lines)
                log_lines.append(f"  <- {result[:220]}")
                elements = json.loads(result).get("elements") or []
            found, tool = click_target.find(target, click_target.page_items(elements)), "browser_click"
            look = [{"role": "assistant", "content": "", "tool_calls": [tc]}, {"role": "tool", "tool_call_id": tc["id"], "content": click_target.short_page_list(elements)}]
        if found.kind == "none":
            tc = self._tool_call("see_screen", {"region": "full"})
            result, img = self._run_tool_call(tc, log_lines)
            log_lines.append(f"  <- {result[:220]}")
            if img:
                items = click_target.screen_items(self.op.last_elements, said, icons=target.closing)
                if target.closing:
                    items += self._crosses(target, items)
                image = self.op.last_image
                framed = (lambda box: is_framed(image, box)) if isinstance(image, Image.Image) else None
                beside = (lambda box: boxes_beside(image, box)) if isinstance(image, Image.Image) else None
                found, tool = click_target.find(target, items, framed, beside), "click_element"
                look = [
                    {"role": "assistant", "content": "", "tool_calls": [tc]},
                    {"role": "tool", "tool_call_id": tc["id"], "content": click_target.short_screen_list(self.op.last_elements)},
                    self._image_message([img]),
                ]
        # Words within a longer text may be the wrong place, if the item itself was too small to be read.
        # So may a name put together from pieces such as "Ima" and "ges".
        read = {e.id: click_target.key(click_target.visible_text(e)) for e in self.op.last_elements} if tool == "click_element" else {}
        exact = any(read.get(i.id) == click_target.key(target.missing_name) for i in found.items)
        if tool == "click_element" and target.missing_name and not exact:
            found, changed = self._look_closer(target, found, log_lines)
            if changed:
                self._failed = True
                return "The screen changed while I was reading it, so nothing was clicked. Please ask again."
        self._clicks.missed = found.kind == "none"
        log_lines.append(f"  looking for {target.words!r}: {found.kind} {[(i.id, i.label[:40]) for i in found.items[:6]]}")
        if self._stopped(not self.op.input.dry_run):
            raise d.Cancelled
        if target.scroll and isinstance(before, Image.Image) and isinstance(self.op.last_image, Image.Image):
            at_the_end = compute_frame_delta(before, self.op.last_image) < 0.002
        if found.kind in ("many", "close"):
            self._clicks.asked(found)
            self._show_spot(found.spot)
            question = click_target.which_one(found, getattr(self.op.last_image, "size", (1, 1)), target.closing)
            self.messages += [{"role": "user", "content": goal}, {"role": "assistant", "content": question}]
            return question
        if found.kind == "none" and tool == "click_element" and (name := target.missing_name):
            self._failed = True
            answer = f'I can\'t find "{name}" on {self._looked_on}.'
            front = self._front_window([w for w in d.list_windows() if not w.get("minimized")])
            if not at_the_end and front and re.search("chrom|firefox|browser|edge", str(front.get("cls", "")), re.I):
                self._clicks.asked(click_target.Found("scroll", name=name))
                answer += f" {click_target.SCROLL}"
            elif two_screens and self._screens.may_offer():
                self._screens.asked(said)
                answer += f" {screen_guard.OFFER}"
            if answer.endswith("?"):
                self.messages += [{"role": "user", "content": goal}, {"role": "assistant", "content": answer}]
            return answer
        if found.kind == "none" and (keys := self._browser_button(target, log_lines)):
            return self._finish(goal, self._tool_call("hold_key", {"key": keys}), log_lines, f"I pressed {keys} for that.")
        if found.kind != "one":
            if not target.opening or found.kind == "some":
                self._look = look
            return None

        item = found.items[0]
        if target.ticked is not None and item.checked is target.ticked:
            return f'"{item.label[:60]}" is already {"ticked" if item.checked else "not ticked"}.'
        if found.spot:
            x, y = found.spot
            self._clicks.target = click_target.Target((), words=target.words, spot=found.spot)
            return self._finish(goal, self._tool_call("click_xy", {"x": x, "y": y, "label": target.words}), log_lines, f'I clicked the box beside "{item.label[:60]}".')
        args: dict[str, Any] = {"wp_id": item.id} if tool == "browser_click" else {"element_id": item.id}
        if tool == "click_element" and target.button != "left":
            args["button"] = target.button
        if tool == "click_element" and target.double:
            args["double"] = True
        tc = self._tool_call(tool, args)
        # Aim at the words that were found. The label counts too: it was matched in code, by another name of the same symbol perhaps.
        self._clicks.target = click_target.Target((click_target.Try(found.name), click_target.Try(item.label)), words=found.name)
        same = click_target.key(found.name) == click_target.key(item.label)  # the text that was read often lacks spaces
        label = (found.name if same or item.aim(found.name) is not None else item.label)[:60]
        label = label[:1].upper() + label[1:] if same and item.label[:1].isupper() else label
        return self._finish(goal, tc, log_lines, f'I clicked "{label}".', label)

    def _look_closer(self, target: click_target.Target, found: click_target.Found, log_lines: list[str]) -> tuple[click_target.Found, bool]:
        """Read a 4K screen again in two halves, because small text gets lost when the whole picture is made smaller.

        The second value is True if the place that was found looks different by now.
        """
        image = self.op.last_image
        if not isinstance(image, Image.Image) or image.width <= OCR_WIDTH:
            return found, False
        half, overlap = image.width // 2, image.width // 24
        texts: list[ScreenElement] = []
        for box in ((0, 0, half + overlap, image.height), (half - overlap, 0, image.width, image.height)):
            if self._stopped(not self.op.input.dry_run):
                raise _daemon().Cancelled
            texts += _detect_ocr_region(self.op, image, box)[0]
        first = max((e.id for e in self.op.last_elements), default=0) + 1
        texts = [replace(e, id=first + n) for n, e in enumerate(texts)]
        closer = click_target.find(target, click_target.screen_items(texts, self._clicks.said))
        log_lines.append(f"  read again at a larger size: {closer.kind}")
        exact = any(click_target.key(i.label) == click_target.key(target.missing_name) for i in closer.items)
        if closer.kind == "none" or (found.kind != "none" and not exact):
            return found, False
        self.op.last_elements = [*self.op.last_elements, *texts]
        now, _ms = self.op.capturer.capture()
        for item in closer.items:
            x1, y1, x2, y2 = item.bbox or (0, 0, 0, 0)
            before, after = (self._picture_at((x1 + x2) // 2, (y1 + y2) // 2, i) for i in (image, now))
            if before is None or after is None or before.shape != after.shape or np.abs(before - after).mean() > 12:
                return closer, True
        return closer, False

    def _click_other(self, goal: str, log_lines: list[str]) -> str | None:
        """"No, the other one": the next thing with the same name as what was just clicked."""
        if self._last_click is None or self._was_question or not corrections.other_one(goal):
            return None
        target, (x, y) = self._last_click
        result, img = self._run_tool_call(self._tool_call("see_screen", {"region": "full"}), log_lines)
        log_lines.append(f"  <- {result[:220]}")
        if not img:
            return None
        found = click_target.find(target, click_target.screen_items(self.op.last_elements, self._clicks.said))
        others = [i for i in found.items if i.bbox and not (i.bbox[0] <= x <= i.bbox[2] and i.bbox[1] <= y <= i.bbox[3])]
        if not others:
            return f'I don\'t see another "{target.words}" on this screen.'
        after = [i for i in others if i.bbox and (i.bbox[1], i.bbox[0]) > (y, x)]
        item = (after or others)[0]
        self._clicks.target = target
        tc = self._tool_call("click_element", {"element_id": item.id})
        return self._finish(goal, tc, log_lines, f'I clicked the other "{item.label[:60]}".', item.label[:60])

    def _crosses(self, target: click_target.Target, items: list[click_target.Item]) -> list[click_target.Item]:
        """Drawn crosses beside the words of a notice."""
        image = self.op.last_image
        if not isinstance(image, Image.Image):
            return []
        boxes: set[tuple[int, int, int, int]] = set()
        for x1, y1, x2, y2 in click_target.notice_boxes(target, items)[:4]:
            boxes.update(find_crosses(image, (x1, y1 - 80, image.width, y2 + 80)))
        return [click_target.Item("×", 0, ((b[1] + b[3]) // 48, (b[0] + b[2]) // 2), b) for b in sorted(boxes)]

    def _screen_moved_on(self) -> bool:
        """Whether the screen now differs from the last look. If that cannot be told, it counts as changed."""
        try:
            now, _ms = self.op.capturer.capture()
            return compute_frame_delta(self.op.last_image, now) > 0.01
        except Exception:
            return True

    def _middle_of_screen(self) -> dict[str, int]:
        size = getattr(self.op.last_image, "size", None)
        return {"x": size[0] // 2, "y": size[1] // 2} if isinstance(size, tuple) else {}

    def _show_spot(self, spot: tuple[int, int] | None) -> None:
        """Mark the place that Waypilot asks about. The next look hides the mark first."""
        d = _daemon()
        size = getattr(self.op.last_image, "size", None)
        if spot and isinstance(size, tuple):
            x, y = spot
            mark = ScreenElement(1, "object", "this one?", x, y, (x - 32, y - 32, x + 32, y + 32), 1.0)
            d.publish_dev_boxes([mark], size, region="question", duration_s=20.0, force=True)

    def _click_confirmed(self, target: click_target.Target, goal: str, log_lines: list[str]) -> str:
        """Click the place that the user said yes to, if it still looks the same."""
        d = _daemon()
        x, y = target.spot or (0, 0)
        before = self._picture_at(x, y)
        result, img = self._run_tool_call(self._tool_call("see_screen", {"region": "full"}), log_lines)
        log_lines.append(f"  <- {result[:220]}")
        after = self._picture_at(x, y)
        if self._stopped(not self.op.input.dry_run):
            raise d.Cancelled
        if not img or before is None or after is None or before.shape != after.shape or np.abs(before - after).mean() > 12:
            return "The screen has changed since I asked, so nothing was clicked. Please ask again."
        args: dict[str, Any] = {"x": x, "y": y, "label": target.words}
        if target.button != "left":
            args["button"] = target.button
        if target.double:
            args["double"] = True
        return self._finish(goal, self._tool_call("click_xy", args), log_lines, "I clicked it.")

    def _picture_at(self, x: int, y: int, image: Image.Image | None = None) -> np.ndarray | None:
        image = image if image is not None else self.op.last_image
        if not isinstance(image, Image.Image):
            return None
        return np.asarray(image.crop((x - 30, y - 30, x + 30, y + 30)).convert("L"), dtype=np.float32)

    def _browser_button(self, target: click_target.Target, log_lines: list[str]) -> str:
        """The keys for "click the back button", once the keyboard goes to the browser on the watched screen."""
        d = _daemon()
        keys = {"back": "alt+left", "forward": "alt+right", "reload": "f5", "refresh": "f5"}.get(" ".join(click_target.content_words(target.words)), "")
        front = self._front_window([w for w in d.list_windows() if not w.get("minimized")]) if keys else None
        browser = re.search("chrome|chromium|firefox|browser|edge", str(front.get("cls", "")), re.I) if front else None
        if not front or not browser:
            return ""
        if not front.get("active"):
            result, _img = self._run_tool_call(self._tool_call("focus_window", {"query": browser[0].lower()}), log_lines)
            log_lines.append(f"  <- {result[:220]}")
            if '"ok": true' not in result or '"verified": false' in result:
                return ""
        return keys

    def _finish(self, goal: str, tc: dict[str, Any], log_lines: list[str], done: str, label: str = "") -> str:
        """Carry out the one action of a click request and word the answer."""
        tool, args = tc["function"]["name"], json.loads(tc["function"]["arguments"])
        result, _img = self._run_tool_call(tc, log_lines)
        log_lines.append(f"  <- {result[:220]}")
        failures = action_check.Failures()
        failures.add_result(tool, result)
        data = json.loads(result)
        self._failed = bool(data.get("error"))
        if tool in ("click_element", "click_xy") and not self._failed and self._clicks.target is not None:
            spot = (data.get("x", args.get("x")), data.get("y", args.get("y")))
            self._last_click = (self._clicks.target, (int(spot[0]), int(spot[1]))) if None not in spot else None
        if '"dry_run": true' in result:
            final = action_check.dry_run_answer([action_check.would_do(tool, {**args, "label": label or args.get("label")})])
        else:
            final = failures.correct(done)
        self.messages += [
            {"role": "user", "content": goal},
            {"role": "assistant", "content": "", "tool_calls": [tc]},
            {"role": "tool", "tool_call_id": tc["id"], "content": result},
            {"role": "assistant", "content": final},
        ]
        return final
