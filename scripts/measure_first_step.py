"""How much sooner could Waypilot act if it did not wait for the whole reply of the language model?

Asks the running model server a few made-up requests with Waypilot's own prompt and tools, and reads the reply as
it arrives. Nothing is opened, clicked, typed, looked at or recorded: tool calls are answered with made-up results.

    .venv/bin/python scripts/measure_first_step.py [rounds]

For each reply: when the first word came, when the first tool call was complete, and when the reply ended.
"saves" is the time between the last two, so the most that acting early could win. "closing" is the time that the
model needs afterwards only to say that it is done.
"""
from __future__ import annotations

import json
import statistics
import sys
import time

import httpx

from waypilot.agent_daemon import AGENT_SYSTEM_PROMPT, DAEMON_TOOLS_SCHEMA, DRY_RUN_NOTE
from waypilot.config import load_config

LOOK = "Boxes on the screen, as: element_id text @x,y\n" + "\n".join(
    f"{n} {t} @{200 + n * 40 % 900},{60 + n * 24}" for n, t in enumerate(
        ("File Edit View Tools Help Search Inbox Starred Sent Drafts Settings Profile Export Import Share Download "
         "Comments Archive Labels Filter Sort Refresh Compose Reply Forward").split(), start=1))
CONTEXT = "[Desktop Context] Open windows: Google Chrome (active), Dolphin, Konsole, Kate"
REQUESTS = [  # (what is asked, whether the model gets a look at the screen first)
    ("open the file manager and the terminal, side by side", False),
    ("copy the title of this page into my notes in Kate", False),
    ("open three tabs with the news, the weather and my mail", False),
    ("make the text on this page bigger, twice", False),
    ("get me to where I can change my picture", True),
    ("start a new mail and then show me the drafts", True),
    ("find the latest file in my downloads and open its folder", False),
    ("turn the volume down a bit and the brightness up a bit, then open Steam", False),
]


def ask(http: httpx.Client, cfg, messages: list[dict]) -> dict:
    body = {"model": cfg.llm.model, "messages": messages, "tools": DAEMON_TOOLS_SCHEMA, "temperature": cfg.llm.temperature,
            "max_tokens": cfg.llm.max_tokens, "stream": True}
    if not cfg.llm.thinking:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    calls: dict[int, dict[str, str]] = {}
    text, first, complete, pieces = "", None, None, 0
    started = time.perf_counter()
    with http.stream("POST", cfg.llm.api_url, json=body) as resp:
        if resp.status_code != 200:
            resp.read()
            raise SystemExit(f"The model server answered {resp.status_code}: {resp.text[:300]}")
        for line in resp.iter_lines():
            if not line.startswith("data:") or line.endswith("[DONE]"):
                continue
            choices = json.loads(line[5:]).get("choices") or []
            delta = (choices[0].get("delta") or {}) if choices else {}
            if not (delta.get("content") or delta.get("tool_calls")):
                continue
            now = time.perf_counter() - started
            first = first or now
            text += delta.get("content") or ""
            for part in delta.get("tool_calls") or []:
                pieces += 1
                call = calls.setdefault(part.get("index", 0), {"name": "", "arguments": ""})
                call["name"] += (part.get("function") or {}).get("name") or ""
                call["arguments"] += (part.get("function") or {}).get("arguments") or ""
            if complete is None and calls:
                try:  # whole as soon as the arguments are valid JSON
                    if isinstance(json.loads(calls[min(calls)]["arguments"]), dict):
                        complete = now
                except ValueError:
                    pass
    return {"first": first, "complete": complete, "end": time.perf_counter() - started, "calls": [calls[i] for i in sorted(calls)], "text": text, "pieces": pieces}


def main() -> None:
    cfg = load_config()
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 2
    saves, closings, single = [], [], 0
    print("first word | first call complete | reply ends | saves | calls in the reply | closing sentence")
    with httpx.Client(timeout=60.0) as http:
        ask(http, cfg, [{"role": "system", "content": AGENT_SYSTEM_PROMPT}, {"role": "user", "content": "hello"}])  # the prompt is cached in real use too
        for _round in range(rounds):
            for request, look in REQUESTS:
                messages: list[dict] = [{"role": "system", "content": AGENT_SYSTEM_PROMPT}, {"role": "user", "content": f"{CONTEXT}\n{DRY_RUN_NOTE}\nUser request: {request}"}]
                if look:
                    tc = {"id": "look", "type": "function", "function": {"name": "see_screen", "arguments": '{"region": "full"}'}}
                    messages += [{"role": "assistant", "content": "", "tool_calls": [tc]}, {"role": "tool", "tool_call_id": "look", "content": LOOK}]
                r = ask(http, cfg, messages)
                if r["complete"] is None:
                    print(f"{r['first'] or 0:5.2f} | no tool call | {r['end']:5.2f} | | | {request}")
                    continue
                saved = r["end"] - r["complete"]
                saves.append(saved)
                single += len(r["calls"]) == 1
                tcs = [{"id": f"c{i}", "type": "function", "function": c} for i, c in enumerate(r["calls"])]
                messages.append({"role": "assistant", "content": r["text"], "tool_calls": tcs})
                messages += [{"role": "tool", "tool_call_id": t["id"], "content": '{"ok": true, "dry_run": true}'} for t in tcs]
                after = ask(http, cfg, messages)
                closing = f"{after['end']:.2f}" if not after["calls"] else f"(went on with {after['calls'][0]['name']}, {after['end']:.2f})"
                if not after["calls"]:
                    closings.append(after["end"])
                print(f"{r['first']:5.2f} | {r['complete']:5.2f} | {r['end']:5.2f} | {saved:5.2f} | {', '.join(c['name'] for c in r['calls'])} "
                      f"[{r['pieces']} pieces] | {closing} | {request}")
    if saves:
        print(f"\nActing on the first call: saves {statistics.median(saves):.2f} s in the middle, {max(saves):.2f} s at most. "
              f"{single} of {len(saves)} replies had one call only.")
    if closings:
        print(f"Closing sentence: {statistics.median(closings):.2f} s in the middle, {max(closings):.2f} s at most ({len(closings)} replies).")


if __name__ == "__main__":
    main()
