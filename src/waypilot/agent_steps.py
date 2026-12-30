"""Zero-LLM exact commands and multi-step sentence orchestration for `WarmAgentEngine`."""
from __future__ import annotations

import json
import re
import sys
from typing import Any

from waypilot import action_check, click_target, corrections, quick_commands, steps, waiting
from waypilot.close_guard import front_window_keys
from waypilot.desktop_ops import APP_ALIASES


def _daemon() -> Any:
    return sys.modules["waypilot.agent_daemon"]


class StepsMixin:
    """Runs exact commands, multi-step sentences, and direct non-LLM answers."""

    def _quick_command(self, goal: str, log_lines: list[str]) -> str | None:
        """Carry out an exact, unambiguous command without the model. The same tools, so the same checks apply."""
        if (wait := waiting.parse(goal)) is not None:
            return self._wait_step(wait, log_lines)
        d = _daemon()
        volume = self._levels.confirmed_volume()
        if volume is not None and action_check.is_bare_yes(goal):
            tool, args = "set_level", {"setting": "volume", "percent": volume}
        elif (level := quick_commands.parse_level(goal)) is not None:
            tool, args = "set_level", level
        elif (screen := quick_commands.parse_screen(goal)) and len(d.get_outputs()) > 1:
            tool, args = "switch_monitor", {"monitor": screen}
        elif (visit := self._visit(goal)) is not None:
            if visit[1] and re.search(rf"\b{re.escape(visit[1])}\b", d.format_memory_context(), re.I):
                return None
            tool, args = "open_url", {"url": visit[0]}
        elif (call := None if self._app(goal) else self._act_call(goal)) is not None:
            tool, args = call
            if tool == "scroll":
                # The wheel turns whatever is under the pointer, so it must be on the user's screen.
                if self._assumed_front is None and self._screens.may_offer() and (problem := self._follow_user(log_lines)):
                    self._failed = True
                    return problem
                if (frame := d.read_stream_frame()) is not None:
                    self.op.input.frame = frame
                    args.update(x=frame.width // 2, y=frame.height // 2)
        elif (parsed := quick_commands.parse_app(goal)) is not None:
            if re.search(rf"\b{re.escape(parsed[0])}\b", d.format_memory_context(), re.I):
                return None  # the user has told Waypilot something about this name
            call = quick_commands.app_call(goal, APP_ALIASES, d._scan_desktop_entries, d.list_windows)
            if call is None:
                return None
            tool, args = call
        else:
            return None

        tc = self._tool_call(tool, args)
        result, _img = self._run_tool_call(tc, log_lines)
        log_lines.append(f"  <- {result[:220]}")
        failures = action_check.Failures()
        failures.add_result(tool, result, self._levels.question if tool == "set_level" else "")
        self._failed = '"error"' in result or '"ok": false' in result
        if '"dry_run": true' in result:
            final = action_check.dry_run_answer([action_check.would_do(tool, args)])
        elif self._level_reports:
            final = " ".join(self._level_reports)
        else:
            done = {
                "switch_monitor": f"Now watching {json.loads(result).get('watching') or 'the other screen'}.",
                "launch_app": "Opening {}.",
                "focus_window": "Switched to {}.",
            }.get(tool, "").format(str(args.get("query", "")).title())
            done = done or quick_commands.done_text(tool, args)
            if '"verified": false' in result:
                done = done.replace("Switched to", "I asked KDE to switch to")
            final = failures.correct(done)
            if final != done and tool not in ("set_level", "switch_monitor") and self._hands_free(result):
                log_lines.append("  left to the model")
                return None
        # The model sees this like a call of its own, so that "a bit more" works afterwards.
        self.messages += [
            {"role": "user", "content": goal},
            {"role": "assistant", "content": "", "tool_calls": [tc]},
            {"role": "tool", "tool_call_id": tc["id"], "content": result},
            {"role": "assistant", "content": final},
        ]
        return final

    @staticmethod
    def _app(text: str) -> tuple[str, bool] | None:
        """Like parse_app(), but only for an app that is known. "Open a new tab" names none."""
        d = _daemon()
        parsed = quick_commands.parse_app(text)
        return parsed if parsed and quick_commands.find_app(parsed[0], APP_ALIASES, d._scan_desktop_entries) else None

    @classmethod
    def _visit(cls, goal: str, searching: bool = False) -> tuple[str, str] | None:
        """The website that the user names, unless an installed app has that name.

        A site that Chrome installed as an app is still a site if the user goes to it, or searches it next.
        """
        d = _daemon()
        visit = quick_commands.parse_visit(goal)
        if visit is None or (app := cls._app(goal)) is None:
            return visit
        ids = quick_commands.find_app(app[0], APP_ALIASES, d._scan_desktop_entries)
        return visit if (searching or not app[1]) and all(d._WEB_APP.match(i) for i in ids) else None

    @staticmethod
    def _hands_free(result: str) -> bool:
        """False if the step was left undone because the user took the mouse. The model must not do it after all."""
        return "had the mouse" not in result and "took the mouse" not in result

    def _act_call(self, goal: str) -> tuple[str, dict[str, Any]] | None:
        """Scrolling, searching, keys and typing. Windows are only looked up if the words can mean one of these."""
        d = _daemon()
        if (call := quick_commands.act_call(goal, None)) is None:
            if quick_commands.act_call(goal, {"cls": "browser", "caption": ""}) is None:
                return None
            windows = [w for w in d.list_windows() if not w.get("minimized")]
            front = self._assumed_front or self._front_window(windows)
            if front is None or not front.get("active", True):  # keys go to the active window, also if that is on the screen that is not watched
                front = next((w for w in windows if w.get("active")), None)
            call = quick_commands.act_call(goal, front) if front else None
        return call

    def _is_step(self, text: str) -> bool:
        """True if this part of a sentence is a complete command that needs no model."""
        if waiting.parse(text) is not None:
            return True
        if quick_commands.parse_level(text) or quick_commands.parse_screen(text) or quick_commands.parse_visit(text):
            return True
        if self._app(text) is not None:
            return True
        if quick_commands.act_call(text, {"cls": "browser", "caption": ""}) is not None:
            return True
        target = click_target.parse(text)
        return target is not None and target.literal and not target.exact and not target.opening

    def _take_steps(self, goal: str, from_voice: bool, log_lines: list[str]) -> str | None:
        """Carry out "open Chrome and go to youtube.com" step by step.

        Returns None if this is a single command, or if the model must do the rest, which is then in self._rest.
        """
        d = _daemon()
        first, rest = steps.leading(waiting.in_order(goal), self._is_step)
        early = [e for e in self._early if e["utterance"] == self._utterance] if self._utterance else []
        self._early = []
        todo = [*first, rest] if rest else first
        if len(todo) < 2 and not early:
            return None
        finals: list[str] = []
        known_site = before = ""
        pretended = False  # in a dry run, a wait for something that an earlier step would have caused
        front_before: Any = None  # the window in front when a wait began
        for i, step in enumerate(todo):
            if self._stopped(not self.op.input.dry_run):
                raise d.Cancelled
            parsed = quick_commands.parse_app(step)
            if early and parsed and parsed[0] == early[0]["app"]:
                finals.append(early.pop(0)["final"])
                log_lines.append(f"  {step!r} was done while the user was speaking")
                self._assume_front(step)
                before = step
                continue
            if early:  # the finished sentence says something else
                finals += [f"{e['final']} That was a mishearing." for e in early]
                early = []
            self._left = " and then ".join(todo[i:])
            following = todo[i + 1] if i + 1 < len(todo) else ""
            searching = quick_commands.searches_here(following)
            visit = self._visit(step, searching)
            if visit and visit[1] and searching and quick_commands.SITES[visit[1]][1]:
                known_site = visit[1]  # the results page is one step instead of two
                continue
            if known_site:
                step, known_site = quick_commands.search_on(step, known_site), ""
            self._new_request(step, from_voice)
            self._level_reports, self._failed = [], False
            wait = waiting.parse(step)
            if wait and before and self.op.input.dry_run:
                finals.append(action_check.dry_run_answer([action_check.would_do("wait_for_text", {"text": wait.name, "gone": wait.gone})]))
                pretended, before = True, step
                continue
            # Words such as "Uploading" may be gone before the screen settles.
            at_once = wait is not None and wait.gone and click_target.parse(before) is not None
            if before and not at_once and not self._ready_for(before):
                finals.append(f"\"{before.strip(' .').capitalize()}\" took too long, so I did not do the rest.")
                self._failed = True
                break
            if front_before is not None and self._other_window(front_before, step):
                finals.append(f'Another window came to the front while I waited, so I have not done the rest: "{" and ".join(todo[i:]).strip(" .")}".')
                self._failed = True
                break
            front_before = (d.get_active_window(), {w.get("id") for w in d.list_windows()}) if wait else None  # the steps after this one may change the window
            if quick_commands.presses_enter(following) and (words := quick_commands.typed_text(step)):
                window = self._front()
                if quick_commands.TERMINAL.search(str(window.get("cls") or "")):
                    if todo[i + 2:]:
                        finals.append(f'I have not done the rest yet: "{" and ".join(todo[i + 2:]).strip(" .")}".')
                    finals.append(self._ask_to_run(words, window))
                    break
            final = self._quick_command(step, log_lines)
            if final is None and (pretended or self._assumed_front is not None) and (target := click_target.parse(step)) is not None and not target.opening:
                final = action_check.dry_run_answer([f"look for what to click: {step.strip(' .')}"])  # it is not on the screen now
            if final is None:
                final = self._click(step, log_lines)
            if final is None:
                self._rest, self._done_before = " and then ".join(todo[i:]), finals
                return None
            self._last_step = step
            if (final.endswith("?") or (wait and self._failed)) and following:
                finals.append(f'I have not done the rest yet: "{" and ".join(todo[i + 1:]).strip(" .")}".')
            finals.append(action_check.after_others(final, step) if finals else final)
            if final.endswith("?") or self._failed:
                break
            self._assume_front(step)
            before = step
        return action_check.join_answers(finals)

    @staticmethod
    def _other_window(front_before: tuple[dict[str, Any], set[Any]], step: str) -> bool:
        """Whether this step would act on a window that came to the front during a wait."""
        d = _daemon()
        before, known = front_before
        now = d.get_active_window()
        if before.get("id") is None or now.get("id") == before["id"]:
            return False
        if quick_commands.act_call(step, {"cls": "browser", "caption": ""}) is not None:
            return True
        # A new window of the same app is most likely the dialog that the user is waiting for.
        same_app = bool(now.get("cls")) and now.get("cls") == before.get("cls") and now.get("id") not in known
        return click_target.parse(step) is not None and not same_app

    def _assume_front(self, step: str) -> None:
        if not self.op.input.dry_run:
            return
        d = _daemon()
        if self._visit(step) is not None:
            self._assumed_front = {"cls": "google-chrome", "caption": ""}
        elif (app := self._app(step)) is not None:
            ids = quick_commands.find_app(app[0], APP_ALIASES, d._scan_desktop_entries)
            self._assumed_front = {"cls": min(ids), "caption": ""}

    def _ready_for(self, before: str) -> bool:
        """Wait until the step before has had its effect. Clicking or typing too soon would hit the old window."""
        if self.op.input.dry_run:
            return True
        d = _daemon()
        parsed = self._app(before)
        call = quick_commands.act_call(before, {"cls": "browser", "caption": ""})
        opens_page = self._visit(before) is not None or (call is not None and call[0] == "open_url")
        if parsed or opens_page:
            ids = quick_commands.find_app(parsed[0], APP_ALIASES, d._scan_desktop_entries) if parsed else set()
            deadline = d.time.monotonic() + d.APP_START_S
            while True:
                active = next((str(w.get("cls", "")).lower() for w in d.list_windows() if w.get("active")), "")
                if active and (active in ids or (opens_page and quick_commands.BROWSER.search(active))):
                    break
                if d.time.monotonic() > deadline or self._stopped(True):
                    return False
                d.time.sleep(0.05)
        elif call is None and click_target.parse(before) is None:
            return True  # a level or another screen changes nothing that the next step depends on
        started = d.time.monotonic()
        while d.time.monotonic() - started < d.SETTLE_LIMIT_S and not self._stopped(True):
            stamp = self.op.capturer.frame_stamp()
            quiet = d.time.time() - stamp if stamp is not None else d.SETTLED_S
            if quiet >= d.SETTLED_S and d.time.monotonic() - started >= (1.0 if opens_page else 0.15):
                break
            d.time.sleep(0.05)
        return True

    @staticmethod
    def _front_window(windows: list[dict[str, Any]]) -> dict[str, Any] | None:
        """The window that the user most likely means on the watched screen."""
        d = _daemon()
        outputs = d.get_outputs()
        frame = d.read_stream_frame() if len(outputs) > 1 else None
        watched = d.find_output(frame, outputs) if frame else None
        here = [w for w in windows if watched is None or w.get("monitor") in ("", None, watched.name)]
        return next((w for w in here if w.get("active")), here[0] if len(here) == 1 else None)

    def _answer_directly(self, goal: str, log_lines: list[str]) -> str | None:
        """Handle the few requests that must not depend on the model. Returns None for all others."""
        before, was_question, own = self._before_question, self._was_question, self._own_question
        history = list(self.messages)
        final = self._run_confirmed(goal, log_lines) or self._take_steps(goal, self._from_voice, log_lines)
        if final is None and self._rest:
            return None
        if final is None:
            final = self._click_other(goal, log_lines) or self._quick_command(goal, log_lines) or self._click(goal, log_lines)
            if final is not None and not (action_check.is_bare_yes(goal) or corrections.other_one(goal)):
                self._last_step = goal
        if final is not None:
            self._was_action = True
            self._was_question = self._own_question = final.endswith("?")
            self._before_question = history if self._was_question else None
            self._prune_history()
            return final
        final = ""
        keys = self._closing.confirmed_keys() or front_window_keys(goal)
        if keys:
            tc = {"function": {"name": "hold_key", "arguments": {"key": keys}}}
            result, _img = self._run_tool_call(tc, log_lines)
            log_lines.append(f"  <- {result[:220]}")
            failures = action_check.Failures()
            failures.add_result("hold_key", result, self._closing.question)
            if '"dry_run": true' in result:
                final = action_check.dry_run_answer([action_check.would_do("hold_key", {"key": keys})])
            else:
                final = failures.correct(f"I pressed {keys} to close it.")
        elif action_check.is_never_mind(goal) or (action_check.is_bare_no(goal) and (own or not was_question)):
            final = action_check.LEFT_ALONE
        elif action_check.is_bare_yes(goal) and not was_question:
            final = action_check.NOT_ASKED
        if not final:
            return None

        self._was_action = bool(keys)
        self._was_question = self._own_question = final.endswith("?")
        self._before_question = history if self._was_question else None
        if self._was_question:
            self.messages += [{"role": "user", "content": goal}, {"role": "assistant", "content": final}]
        elif was_question and before is not None:
            self.messages = list(before)  # the question is settled, so it must not influence the next command
        return final
