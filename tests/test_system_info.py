"""system_info with small fakes for /proc, /sys and the power profile service."""
from __future__ import annotations

import json
import subprocess

import pytest

from waypilot import system_info as si


def add_process(proc, pid, name, flags=0, ticks=0, resident=0, shared=0):
    d = proc / str(pid)
    d.mkdir()
    (d / "stat").write_text(f"{pid} ({name}) S 1 1 1 0 -1 {flags} 0 0 0 0 {ticks} 0 0 0 20 0 1 0 5\n")
    (d / "statm").write_text(f"999999 {resident} {shared} 1 0 1 0\n")


@pytest.fixture
def machine(tmp_path, monkeypatch):
    proc, power = tmp_path / "proc", tmp_path / "power"
    proc.mkdir()
    pages = 10**9 // si.PAGE
    add_process(proc, 1, "systemd", ticks=10)
    add_process(proc, 2, "kthreadd", flags=si.KERNEL_THREAD)
    add_process(proc, 30, "Web (tab) 1", ticks=10, resident=2 * pages, shared=pages)
    add_process(proc, 31, "Web (tab) 1", ticks=0, resident=2 * pages, shared=pages)
    (proc / "stat").write_text("cpu 100 0 0 800 100 0 0 0 0 0\ncpu0 1 1 1 1\n")
    (proc / "meminfo").write_text("MemTotal: 64000000 kB\nMemFree: 1 kB\nMemAvailable: 48000000 kB\nHugePages_Total: 0\n")
    for name, files in {
        "AC0": {"type": "Mains"},
        "BAT0": {"type": "Battery", "capacity": "81", "status": "Discharging"},
        "mouse": {"type": "Battery", "scope": "Device", "capacity": "5"},
    }.items():
        (power / name).mkdir(parents=True)
        for file, text in files.items():
            (power / name / file).write_text(text + "\n")
    monkeypatch.setattr(si, "PROC", proc)
    monkeypatch.setattr(si, "POWER", power)
    monkeypatch.setattr(si, "_power_profile", lambda: "balanced")

    def half_a_second_later(_s):
        (proc / "stat").write_text("cpu 150 0 0 840 110 0 0 0 0 0\n")
        (proc / "30" / "stat").write_text("30 (Web (tab) 1) S 1 1 1 0 -1 0 0 0 0 0 35 5 0 0 20 0 1 0 5\n")

    monkeypatch.setattr(si.time, "sleep", half_a_second_later)
    return power


def test_reports_the_machine(machine):
    info = si.system_info()
    assert info["processes"] == {"total": 4, "apps_and_services": 3, "kernel_threads": 1}
    assert info["cpu"]["used_percent"] == 50
    assert info["cpu"]["busiest_percent_of_all_cores"] == {"Web (tab) 1": 30.0}
    assert info["memory"] == {"total_gb": 65.5, "used_gb": 16.4, "used_percent": 25, "largest_gb": {"Web (tab) 1": 2.0}}
    assert info["battery"] == [{"percent": 81, "status": "discharging"}]
    assert info["power_profile"] == "balanced"
    assert info["disk"]["/"]["total_gb"] >= 0
    json.dumps(info)


def test_desktop_without_a_battery(machine, monkeypatch, tmp_path):
    monkeypatch.setattr(si, "POWER", tmp_path / "missing")
    assert si.system_info()["battery"] == "none found"


@pytest.mark.parametrize("answers,firmware,expected", [
    ({"org.freedesktop.UPower.PowerProfiles": "balanced"}, "quiet", "balanced"),  # the service wins
    ({"net.hadess.PowerProfiles": "power-saver"}, None, "power save"),
    ({}, "quiet", "power save"),
    (None, "performance", "performance"),  # busctl is not installed
    ({}, None, "unknown"),
])
def test_power_profile(monkeypatch, tmp_path, answers, firmware, expected):
    def busctl(cmd, **_k):
        if answers is None:
            raise FileNotFoundError("busctl")
        assert cmd[:3] == ["busctl", "--system", "get-property"]
        name = answers.get(cmd[3])
        return subprocess.CompletedProcess(cmd, 0 if name else 1, f's "{name}"\n' if name else "", "")

    monkeypatch.setattr(si.subprocess, "run", busctl)
    monkeypatch.setattr(si, "PLATFORM_PROFILE", tmp_path / "platform_profile")
    if firmware:
        si.PLATFORM_PROFILE.write_text(firmware + "\n")
    assert si._power_profile() == expected
