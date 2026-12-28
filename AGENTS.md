# Waypilot: guide for coding agents

## Shared handoff for Claude and Codex

Both agents may work on Waypilot. Before starting, read this file on the latest shared branch, check the owner's current request, and inspect `git status -sb`, `git worktree list`, open PRs and recent commits. If this file is missing on an older checkout, read it from the PR 7 head with `git show origin/claude/project-thread-hj6xng:AGENTS.md` after fetching. Once integrated, use the current shared branch.

- **Coordinate before editing.** Use separate worktrees for concurrent work. Check for overlapping edits and agree on ownership before changing the same code. Keep the checkout running the desktop services stable. Preserve the other agent's changes and any uncommitted work.
- **Finish every task with a handoff.** Update the current entry below in the same change as the work. Include UTC date, agent, branch or PR, starting revision, scope, checks and gaps, unresolved issues, and next decision. Distinguish shipped, tested and proposed work. Keep the entry short. Git history preserves prior entries.
- **Make authorship visible.** Use your own agent identity for your commits and sign off with `git commit -s`. Inspect the author and trailer with `git log -1 --format=full`. Never sign for the owner or another agent. Use `git log --oneline -- AGENTS.md` to find earlier handoffs.
- **Publish carefully.** Before an authorized push, fetch and recheck the remote head. If it moved, review the intervening work and reconcile the handoff before proceeding. Never overwrite another agent's push. Verify the remote commit after publishing. If work stays local, tell the owner which branch has it.

### Current handoff · 2026-12-28 UTC · Codex · `codex/continuous-listening` · based on PR 7 at `d7605cd`

- **Published** — The owner approved the privacy and reset changes for PR 7. Pushed `d7605cd` and verified the PR head. Same-title tabs remain ambiguous. Past logs and replay exports were left intact.
- **Developed separately** — Continuous listening preview, off at launch. The default shortcut remains hold-to-talk. With `[voice] shortcut_mode = "toggle"`, Ctrl+Win+V starts or ends a local preview. Preview has no agent dispatch, model-server request, speech playback, early action or screen-lookup path. Do not forward ambient speech to the normal agent just to make this live. Dry run alone still permits side effects.
- **Design** — `continuous_voice.py` uses a PipeWire PCM stream, bounded utterances and one pending clip. `overlay_hud.py` acknowledges a mapped mute button only after checking KDE's lock state. `control_bus.py` scopes mute and heartbeat by session. Only known apps and levels appear as previews, with short relative level follow-ups. The existing background desktop replay remains independent.
- **Verified** — Isolated pytest passed, including `tests/test_continuous_voice.py`. In a separate synthetic Piper → fake pipe → Whisper test, volume, “a little lower”, Konsole, reported speech and “stop listening” behaved as intended. Checked the read-only KDE lock query. The owner's active PR 6 checkout, services and config were left alone.
- **Open** — No physical microphone, real PipeWire audio, GTK display, screen capture, NPU, suspend or real input trial was run for this preview. Obtain permission before any live trial. Measure false accepts, speaker echo, quiet speech, mute latency and CPU use before deciding whether any final utterances may act. Keep “stop listening” separate from command cancellation. Retain the PR 5 dropdown fix during integration.

## The goal

Waypilot is a voice and text assistant for one Linux PC. It turns "open Chrome and search for cats" into real clicks, keys and app switches. Everything runs locally. The owner wants something like ChatGPT Skydive, but private and tuned to this hardware, and in the end **faster than a person with mouse and keyboard**. The parts they care about most: it acts while they talk, they can steer it mid-task, and it already knows what is on the screen. Drawing (on the screen, then in apps such as Krita) comes later.

Machine: ASUS ROG Flow Z13, Ryzen AI Max+ 395 (CPU, Radeon 8060S GPU, XDNA 2 NPU), 64 GB, CachyOS, KDE Plasma 6 on Wayland, Toshy key remapping, built-in screen plus an HDMI TV. More in `SETUP_SUMMARY.md` (dated 2026-12-23, partly outdated).

## Rules that must not be broken

1. **Dry run stays on until the owner says otherwise.** `live_execute = false` in `~/.config/waypilot/config.toml` is the master switch. **A missing config file means live**, because the default is `true`; an unreadable one means dry run. Never turn real actions on yourself. A yes covers one run, not later ones.
2. **Ask before every test that shows on, photographs or takes over either screen, even for seconds**, and before every microphone recording. Tests have interrupted the owner before. Say which screen, how long, and what will happen.
3. **If you have Waypilot's MCP tools, they control the owner's real desktop.** Do not use them to click, type or look at the screen without asking. Dry run still looks at the screen, clipboard and browser tabs, and switching monitors and remembering facts still really happen in it.
4. **Emergency Stop (Left Ctrl + Left Win + Esc) must always work** and survive restarts. Only the user resumes (Left Ctrl + Left Win + U). New actions must go through `not_allowed()` in `desktop_ops.py` or `InputController._guard()`.
5. **A needless question is better than a wrong click.** Do not loosen a guard to raise a score.
6. **Never give the language model a tool that runs shell commands it wrote.**
7. On an unfinished spoken sentence, only opening or switching to a known app may start. Everything else waits for the final text.
8. Logs, screenshots and test scores on the machine hold window titles. Do not commit or upload them.
9. Do not merge, force-push, change system settings (Toshy, Lemonade, KDE, microphone level) or delete branches without the owner's OK.

## State of the work

| PR | Branch | Base | What it is |
|---|---|---|---|
| 5 | `claude/project-thread-ktgxq4` | `main` | Reliability: two-monitor clicks, Emergency Stop, voice guards, clicking by name. Contains PRs 1 to 4 |
| 6 | `claude/project-thread-0ywj6l` | PR 5 | One small bar as the overlay, logo, click light, amber ring for questions |
| 7 | `claude/project-thread-hj6xng` | PR 6 | Speed: acts while talking, several steps per sentence, corrections, live screen map, this file |

As of the handoff, PRs 1–4 are closed and included in PR 5, which merged to `main` at `8174669`. PRs 6 and 7 are open. PR 6 still targets the PR 5 branch. PR 7 contains PR 6. Both lack the final PR 5 dropdown and checkbox change at `c509314`. Check the PR bases and preserve that change when integrating. The combined code has not been tested here.

The desktop checkout was clean on PR 6 at `91b9c9a` with dry run configured. PR 7 was tested separately in isolation. Check the running service versions before assuming a checkout change is active.

## How it fits together

Four background services, started by `waypilot start`:

- `waypilot-hotkeys` (`hotkey_daemon.py`): Copilot key (hold to talk, tap to type), Emergency Stop, speech to text (`voice_asr.py`, `listen_ahead.py`).
- `waypilot-agentd` (`agent_daemon.py`): receives requests over a Unix socket, decides and acts.
- `waypilot-overlay` (`overlay_hud.py`, `bar_view.py`, `click_effect.py`): the bar and marks. Runs under the system Python with GTK 4.
- `waypilot-pipewire` (`pipewire_capture_daemon.py`): puts screen frames in `/dev/shm`.

Outside Waypilot: Qwen4-35B-A3B in Lemonade/Loom on the GPU (port 13305), and the icon detector on the NPU (ZMQ port 5555).

A request goes through `run_goal()` in this order:

1. `corrections.py`: "no, I meant Firefox" becomes the corrected command.
2. `_take_steps()` with `steps.py`: splits a sentence, but only after parts that are complete, exact commands.
3. `_quick_command()` with `quick_commands.py`: apps, websites, searches, levels, scrolling, keys, typing. No model.
4. `_click()` with `click_target.py`: reads the screen (OCR on the CPU, icons on the NPU, via `screen_map.py`), clicks a single clear match, asks when several match. No model.
5. Only what is left goes to Qwen, with tools. `_dispatch()` runs every tool call, whoever made it.

Guards: `level_guard` (volume, brightness), `close_guard` (closing windows), `screen_guard` (changing monitor), `ClickGuard` in `click_target.py`, `action_check` (claims without action), `hands.py` (the user has the mouse). The first four judge the words of the request, so call `_new_request(step)` for each step of a sentence.

Coordinates: KWin stretches an absolute pointer over the whole workspace, so a position in a captured frame must be converted with `screen_layout.py`.

## Where things are

```text
waypilot/                  the repository; on the machine: ~/Projects/Linux General/waypilot
├── AGENTS.md              this guide
├── README.md              for the user: commands, hotkeys, settings
├── SETUP_SUMMARY.md       hardware and installation notes
├── pyproject.toml         package and dependencies
├── src/waypilot/          the app itself, one flat folder of Python files (map above)
├── tests/                 one file per area; conftest.py keeps the real desktop out
├── scripts/               start_*.sh and stop_*.sh for each service, npu_mode.sh, setup, measurements
├── assets/                logo and icons
├── docs/                  how clicking by sight works
├── models/                icon detector (.onnx); not in git, made by scripts/export_models.py
├── repro_bundles/         saved debug captures; private, not in git
├── data/, build/, opt/    NPU cache and driver builds; not in git
└── .venv/                 the Python environment, with the `waypilot` command in bin/
```

Outside the repository:

| What | Where |
|---|---|
| Settings, including dry run | `~/.config/waypilot/config.toml` |
| Remembered facts, saved workflows | `~/.config/waypilot/memory.json`, `workflows.json` |
| Logs and times | `~/.cache/waypilot/`: `agent_history.log`, `last_agent_run.log`, `timeline.jsonl`, `race.jsonl` |
| Bar position, screen permission, spoken voice | `~/.cache/waypilot/`: `bar_position.json`, `portal_restore_token`, `tts/` |
| Shared state while running (screen frame, bar, Emergency Stop) | `/dev/shm/waypilot-*` |
| Socket for requests | `$XDG_RUNTIME_DIR/waypilot-agentd.sock` |
| Services | temporary systemd user units made by `scripts/start_*.sh`; there are no unit files, and nothing here installs an autostart |
| Qwen | managed by Lemonade, `~/.cache/lemonade/` and `~/.config/lemonade/`; the model files are on the Windows drive, which must be mounted first |
| Speech model | faster-whisper's own cache, normally `~/.cache/huggingface/` |

## Set up and test

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e ".[test]"   # a fresh install failed on Python 3.13
.venv/bin/python -m pytest -q                                      # about 40 s
```

The tests need no NPU, desktop, microphone or model, and `tests/conftest.py` blocks real actions. They do not prove that something works on KDE. There is no CI, so run them before each push. Add a test for each bug you fix.

On the machine, `.venv` already exists and works (Python 3.13); do not rebuild it. `waypilot stop` and `waypilot start` load new code; ask first, since the bar appears. Restart Antigravity after changing branch or dry run, because its own `waypilot mcp` keeps the old code. For a check without touching the running services, use a separate `git worktree` with `PYTHONPATH=<worktree>/src`.

Click test scripts are on the machine only, in `~/.cache/waypilot-click-test`: `windowless/` does not use the screens, `live/` clicks for real and needs the owner's OK for each run.

Changed on the machine by hand, so not in the repository: the settings files below `~/.config/waypilot`, a `waypilot-keyboard` line under `ignore_devices` in the Toshy config, `pytest` in the venv, and the microphone level at 0.32 (higher levels distort speech).

Logs: `~/.cache/waypilot/agent_history.log`, `journalctl --user -u waypilot-agentd` (or `-hotkeys`, `-overlay`, `-pipewire`).

## What is measured on the machine

- Real clicks: one per monitor within half a pixel; later 10 of 10 requests right on local practice pages in a test Chrome (`ce2fe91`).
- 56 click requests in dry run (`0c0b1af`): 3 wrong clicks by sight, 1 with Chrome's debugging tools, plus 8 and 5 needless questions.
- Harder click requests in dry run (`be5d2b9`, windowless Chrome): by sight 16 of 29 right, 10 questions, 1 wrong click. With Chrome tools 17 of 23, 5 questions, 0 wrong.
- Speech to text about 0.12 s with `base.en`. Exact commands 0.2 to 0.3 s. Clicks by name about 1.2 s, of which about 1 s is reading the screen. Icon detection about 0.06 s. Anything that needs Qwen 2 to 13 s.

**Not measured or tested**

- PR 7 with real speech and live desktop services, including how often early app selection is correct. The synthetic check in `scripts/measure_listen_ahead.py` exercises recognition only.
- Real typing, dragging, right-clicks, real websites and the owner's everyday apps.
- Whether Waypilot beats a person. `waypilot race` times five tasks by hand and by voice, but needs real actions on and the owner present.

## Open problems

- Old replay exports may include key names and screenshots. Consider an explicit replay opt-in and separate capture pause. Keep private artifacts out of Git.
- `format_memory_context()` can repeat saved facts in chat history. A preference that mentions an app can divert a simple launch to the model. Prefer explicit aliases and bounded, relevant context.

- One extra click of unknown origin stopped a real test run. Waypilot's log does not show it as its own. Find the source before wider real use.
- The amber question ring was seen on a star icon but not on a bell. `db3a590` centres that mark on the icon and `91b9c9a` leads the eye to it; neither is checked on the machine.
- Icons without a name: "the bell" was once marked on the shopping cart beside it.
- A dropdown with a separate label: the label is clicked instead of the box. `is_framed` in `frame_finder.py` fails because the OCR text boxes are about as tall as the dropdown itself.
- By sight, "os.path" and "module index" on a documentation page are not clicked correctly.
- Loom sometimes crashes with a GPU page fault and restarts. It looks like ROCm/hrx-system issue 4117. Turning off `--pool_backing=elastic` in Lemonade's options was offered; the owner has not decided. Waypilot waits up to 15 s and asks again.
- Asking apps for their own buttons (AT-SPI): only 2 of 8 open windows answered, not Chrome or the KDE apps. Desktop accessibility is off, and turning it on is a system-wide change that needs the owner's OK.

## Lessons that cost time

- Qwen reuses element numbers from old pictures. Every click needs a fresh look in the same request, and any action makes a look out of date. `screen_map.py` may reuse a reading only for an identical picture.
- Misheard text can score as well as correct text, so confidence alone cannot protect. Keep numbers and settings out of the speech prompt's example sentences: Whisper repeats them on poor audio.
- Stay on `base.en`. Three other models were compared and none gave fewer wrong commands. The owner does not want a slower or backup model.
- Never keep "I did not do that" answers in the model's history: Qwen copies them. A new tool that only looks must be added to `LOOKING` in `action_check.py`.
- When closing a notice, never offer "Accept". Yes/no questions must end with "Shall I ...?", or the bar shows no buttons.
- The owner dislikes anything lying over app controls. The bar hides while idle and must let clicks through while Waypilot works.
- The hotkey daemon only listens, so KDE sees every key too. A new hotkey must be free in KDE as Meta+Alt+key.
- Any overlay movement makes KDE send whole new frames, which costs processor time.
- KDE sends frames only on change and has 2 to 4 buffers. Never hold more than one.
- A test on the HDMI screen must block `switch_monitor`, or the bar jumps to the screen in use.
- Chrome's debugging port works only with a separate profile, not the everyday one.

## Proposed next checks

1. Check tab identity when two tabs have the same title. Keep the unexplained extra click under investigation before wider live use.
2. Compare resolved app targets as well as transcribed words in the synthetic speech check. Extend simulated preview checks to noisy speech, change-of-mind phrases and echo. Never rely on speech alone to authorize sensitive actions.
3. Recheck PR bases, the combined changes and tests before asking for integration approval. Keep drawing work on the backlog.
4. Obtain separate permission for any real voice, display or input trial under the rules above. `waypilot race` requires live actions and the owner present.

Write to the owner in plain language, lead with the result, and say clearly what was not tested.
