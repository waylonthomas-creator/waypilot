"""Unified configuration loader for Waypilot (~/.config/waypilot/config.toml)."""
from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "waypilot"
CONFIG_PATH = CONFIG_DIR / "config.toml"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "waypilot"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "waypilot"

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


@dataclass
class PathsConfig:
    project_root: Path = field(default_factory=lambda: DEFAULT_PROJECT_ROOT)
    models_dir: Path = field(default_factory=lambda: DEFAULT_PROJECT_ROOT / "models")
    repro_dir: Path = field(default_factory=lambda: DEFAULT_PROJECT_ROOT / "repro_bundles")


@dataclass
class LlmConfig:
    api_url: str = "http://127.0.0.1:13305/api/v1/chat/completions"
    model: str = "Qwen4-35B-A3B-Uncensored-UD-Q4_K_XL-Loom"
    max_turns: int = 8
    temperature: float = 0.1
    max_tokens: int = 1024  # per reply
    max_seconds: float = 60.0  # per command
    thinking: bool = False  # long reasoning before each step; slow


@dataclass
class NpuConfig:
    default_mode: str = "option-b"
    option_b_model: str = "omniparser-icon-640"
    option_b_zmq: str = "tcp://127.0.0.1:5555"
    option_a_model: str = "minicpm-v-4.7:1b"
    option_a_url: str = "http://127.0.0.1:52625/v1"


@dataclass
class ControlConfig:
    live_execute: bool = True
    toshy_mac_shortcuts: bool = True
    dev_overlay: bool = False


@dataclass
class VoiceConfig:
    shortcut_mode: str = "hold"  # "toggle" enables continuous preview on Ctrl+Win+V
    whisper_model: str = "base.en"
    mic_target: str = ""  # PipeWire source name; empty = the default microphone
    vocabulary: str = ""  # extra names to listen for, comma separated
    cpu_threads: int = 8
    act_while_talking: bool = True  # open an app as soon as it is named, before the key is released
    tts_on_voice: bool = True
    tts_always: bool = False
    tts_voice: str = "en_US-lessac-medium"


@dataclass
class BrowserConfig:
    cdp_url: str = "http://127.0.0.1:9222"
    auto_cdp_on_launch: bool = True


@dataclass
class WaypilotConfig:
    paths: PathsConfig = field(default_factory=PathsConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    npu: NpuConfig = field(default_factory=NpuConfig)
    control: ControlConfig = field(default_factory=ControlConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    browser: BrowserConfig = field(default_factory=BrowserConfig)

    @property
    def option_b_onnx(self) -> Path:
        stem = self.npu.option_b_model.removesuffix(".onnx")
        return self.paths.models_dir / f"{stem}.onnx"

    def to_toml(self) -> str:
        return (
            "# Waypilot configuration (~/.config/waypilot/config.toml)\n"
            "# Environment overrides: LOOM_API, LOOM_MODEL, XDNA_ZMQ, FLM_URL, WAYPILOT_DRY_RUN\n\n"
            "[paths]\n"
            f'project_root = "{self.paths.project_root}"\n'
            f'models_dir = "{self.paths.models_dir}"\n'
            f'repro_dir = "{self.paths.repro_dir}"\n\n'
            "[llm]\n"
            f'api_url = "{self.llm.api_url}"\n'
            f'model = "{self.llm.model}"\n'
            f"max_turns = {self.llm.max_turns}\n"
            f"temperature = {self.llm.temperature}\n"
            f"max_tokens = {self.llm.max_tokens}\n"
            f"max_seconds = {self.llm.max_seconds}\n"
            f"thinking = {'true' if self.llm.thinking else 'false'}\n\n"
            "[npu]\n"
            f'default_mode = "{self.npu.default_mode}"\n'
            f'option_b_model = "{self.npu.option_b_model}"\n'
            f'option_b_zmq = "{self.npu.option_b_zmq}"\n'
            f'option_a_model = "{self.npu.option_a_model}"\n'
            f'option_a_url = "{self.npu.option_a_url}"\n\n'
            "[control]\n"
            "# Master switch: false forces dry-run everywhere (typed, voice, CLI, MCP, workflows)\n"
            f"live_execute = {'true' if self.control.live_execute else 'false'}\n"
            f"toshy_mac_shortcuts = {'true' if self.control.toshy_mac_shortcuts else 'false'}\n"
            f"dev_overlay = {'true' if self.control.dev_overlay else 'false'}\n\n"
            "[voice]\n"
            f'shortcut_mode = "{self.voice.shortcut_mode}"\n'
            f'whisper_model = "{self.voice.whisper_model}"\n'
            f"mic_target = {json.dumps(self.voice.mic_target)}\n"
            f"vocabulary = {json.dumps(self.voice.vocabulary)}\n"
            f"cpu_threads = {self.voice.cpu_threads}\n"
            f"act_while_talking = {'true' if self.voice.act_while_talking else 'false'}\n"
            f"tts_on_voice = {'true' if self.voice.tts_on_voice else 'false'}\n"
            f"tts_always = {'true' if self.voice.tts_always else 'false'}\n"
            f'tts_voice = "{self.voice.tts_voice}"\n\n'
            "[browser]\n"
            f'cdp_url = "{self.browser.cdp_url}"\n'
            f"auto_cdp_on_launch = {'true' if self.browser.auto_cdp_on_launch else 'false'}\n"
        )


def _expand(p: str | Path) -> Path:
    return Path(os.path.expanduser(str(p)))


def ensure_default_config(overwrite: bool = False) -> Path:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if overwrite or not CONFIG_PATH.is_file():
        CONFIG_PATH.write_text(WaypilotConfig().to_toml(), encoding="utf-8")
    return CONFIG_PATH


def load_config(path: Path | None = None) -> WaypilotConfig:
    cfg = WaypilotConfig()
    cfg_file = path or CONFIG_PATH
    if cfg_file.is_file():
        try:
            raw: dict[str, Any] = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
        except Exception:
            # Unreadable config: the user may have asked for dry-run, so never assume live.
            raw = {}
            cfg.control.live_execute = False
        p = raw.get("paths", {})
        if "project_root" in p:
            cfg.paths.project_root = _expand(p["project_root"])
        if "models_dir" in p:
            cfg.paths.models_dir = _expand(p["models_dir"])
        if "repro_dir" in p:
            cfg.paths.repro_dir = _expand(p["repro_dir"])

        l = raw.get("llm", {})
        cfg.llm.api_url = str(l.get("api_url", cfg.llm.api_url))
        cfg.llm.model = str(l.get("model", cfg.llm.model))
        cfg.llm.max_turns = int(l.get("max_turns", cfg.llm.max_turns))
        cfg.llm.temperature = float(l.get("temperature", cfg.llm.temperature))

        cfg.llm.max_tokens = int(l.get("max_tokens", cfg.llm.max_tokens))
        cfg.llm.max_seconds = float(l.get("max_seconds", cfg.llm.max_seconds))
        cfg.llm.thinking = bool(l.get("thinking", cfg.llm.thinking))

        n = raw.get("npu", {})
        cfg.npu.default_mode = str(n.get("default_mode", cfg.npu.default_mode))
        cfg.npu.option_b_model = str(n.get("option_b_model", cfg.npu.option_b_model))
        cfg.npu.option_b_zmq = str(n.get("option_b_zmq", cfg.npu.option_b_zmq))
        cfg.npu.option_a_model = str(n.get("option_a_model", cfg.npu.option_a_model))
        cfg.npu.option_a_url = str(n.get("option_a_url", cfg.npu.option_a_url))

        c = raw.get("control", {})
        # Only a real TOML `true` enables live actions (bool("false") would be True).
        cfg.control.live_execute = c.get("live_execute", cfg.control.live_execute) is True
        cfg.control.toshy_mac_shortcuts = bool(c.get("toshy_mac_shortcuts", cfg.control.toshy_mac_shortcuts))
        cfg.control.dev_overlay = bool(c.get("dev_overlay", cfg.control.dev_overlay))

        v = raw.get("voice", {})
        cfg.voice.shortcut_mode = "toggle" if v.get("shortcut_mode") == "toggle" else "hold"
        cfg.voice.whisper_model = str(v.get("whisper_model", cfg.voice.whisper_model))
        cfg.voice.mic_target = str(v.get("mic_target", cfg.voice.mic_target))
        cfg.voice.vocabulary = str(v.get("vocabulary", cfg.voice.vocabulary))
        cfg.voice.cpu_threads = int(v.get("cpu_threads", cfg.voice.cpu_threads))
        cfg.voice.act_while_talking = bool(v.get("act_while_talking", cfg.voice.act_while_talking))
        cfg.voice.tts_on_voice = bool(v.get("tts_on_voice", cfg.voice.tts_on_voice))
        cfg.voice.tts_always = bool(v.get("tts_always", cfg.voice.tts_always))
        cfg.voice.tts_voice = str(v.get("tts_voice", cfg.voice.tts_voice))

        b = raw.get("browser", {})
        cfg.browser.cdp_url = str(b.get("cdp_url", cfg.browser.cdp_url))
        cfg.browser.auto_cdp_on_launch = bool(b.get("auto_cdp_on_launch", cfg.browser.auto_cdp_on_launch))

    # Environment overrides
    if os.environ.get("LOOM_API"):
        cfg.llm.api_url = os.environ["LOOM_API"]
    if os.environ.get("LOOM_MODEL"):
        cfg.llm.model = os.environ["LOOM_MODEL"]
    if os.environ.get("XDNA_ZMQ"):
        cfg.npu.option_b_zmq = os.environ["XDNA_ZMQ"]
    if os.environ.get("FLM_URL"):
        cfg.npu.option_a_url = os.environ["FLM_URL"]
    if os.environ.get("WAYPILOT_CDP_URL"):
        cfg.browser.cdp_url = os.environ["WAYPILOT_CDP_URL"]
    if os.environ.get("WAYPILOT_DRY_RUN") == "1" or os.environ.get("XDNA_DRY_RUN") == "1":
        cfg.control.live_execute = False

    return cfg


def live_execution_allowed() -> bool:
    """Master switch: False means nothing in Waypilot may act for real.

    Re-reads the config on every call so long-running daemons obey an edit without a
    restart. ``--execute``, the command bar button, and the saved exec_mode preference
    can only choose dry-run on top of this; they can never override it.
    """
    try:
        return load_config().control.live_execute
    except Exception:
        return False
