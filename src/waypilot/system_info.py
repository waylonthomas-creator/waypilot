"""Read-only facts about this computer: processes, CPU, memory, disk, battery and power profile.

Nothing from the model reaches this code. It reads /proc and /sys, and runs one fixed command
that asks the power profile service which profile is active.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

PROC = Path("/proc")
POWER = Path("/sys/class/power_supply")
PLATFORM_PROFILE = Path("/sys/firmware/acpi/platform_profile")
PROFILE_SERVICES = ("org.freedesktop.UPower.PowerProfiles", "net.hadess.PowerProfiles")  # new and old name
# The names in KDE's battery menu, for the service's names and the firmware's.
PROFILE_NAMES = {"power-saver": "power save", "low-power": "power save", "quiet": "power save"}
KERNEL_THREAD = 0x00200000  # PF_KTHREAD
PAGE = os.sysconf("SC_PAGE_SIZE")
GB = 1e9


def _processes() -> dict[int, tuple[str, bool, int]]:
    """Each process as pid -> (name, is a kernel thread, CPU ticks used so far)."""
    found = {}
    for stat in PROC.glob("[0-9]*/stat"):
        try:
            text = stat.read_text(errors="replace")
        except OSError:
            continue  # it has just ended
        # The name is in brackets and may itself contain spaces or brackets.
        name, _, rest = text.partition("(")[2].rpartition(")")
        f = rest.split()
        found[int(stat.parent.name)] = (name, bool(int(f[6]) & KERNEL_THREAD), int(f[11]) + int(f[12]))
    return found


def _cpu_ticks() -> tuple[int, int]:
    """(all ticks, idle ticks) of all cores together since boot."""
    # user nice system idle iowait irq softirq steal; the guest columns are already part of user
    t = [int(v) for v in (PROC / "stat").read_text().splitlines()[0].split()[1:9]]
    return sum(t), t[3] + t[4]


def _private_bytes(pid: int) -> int:
    try:
        _, resident, shared = (PROC / str(pid) / "statm").read_text().split()[:3]
    except (OSError, ValueError):
        return 0
    return (int(resident) - int(shared)) * PAGE


def _memory() -> dict[str, float]:
    kb = {}
    for line in (PROC / "meminfo").read_text().splitlines():
        key, _, value = line.partition(":")
        kb[key] = int(value.split()[0])
    total, free = kb["MemTotal"], kb["MemAvailable"]
    return {
        "total_gb": round(total * 1024 / GB, 1),
        "used_gb": round((total - free) * 1024 / GB, 1),
        "used_percent": round(100 * (total - free) / total),
    }


def _disks() -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    seen = set()
    for place in (Path("/"), Path.home()):
        try:
            use = shutil.disk_usage(place)
        except OSError:
            continue
        if (use.total, use.free) in seen:
            continue  # the home folder is on the same drive
        seen.add((use.total, use.free))
        out[str(place)] = {
            "total_gb": round(use.total / GB),
            "free_gb": round(use.free / GB),
            "used_percent": round(100 * use.used / ((use.used + use.free) or 1)),
        }
    return out


def _batteries() -> list[dict[str, Any]]:
    out = []
    for supply in sorted(POWER.glob("*")):
        def read(name: str, supply: Path = supply) -> str:
            try:
                return (supply / name).read_text().strip()
            except OSError:
                return ""

        # Scope "Device" is the battery of a mouse, pen or headset.
        if read("type") == "Battery" and read("scope") != "Device" and read("capacity").isdigit():
            out.append({"percent": int(read("capacity")), "status": read("status").lower()})
    return out


def _power_profile() -> str:
    """The profile that KDE shows, or the firmware's own setting if the service is not there."""
    for service in PROFILE_SERVICES:
        cmd = ["busctl", "--system", "get-property", service, "/" + service.replace(".", "/"), service, "ActiveProfile"]
        try:
            run = subprocess.run(cmd, capture_output=True, text=True, timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            break
        if run.returncode == 0 and (name := run.stdout.partition('"')[2].partition('"')[0]):  # s "balanced"
            return PROFILE_NAMES.get(name, name)
    try:
        name = PLATFORM_PROFILE.read_text().strip()
    except OSError:
        name = ""
    return PROFILE_NAMES.get(name, name) or "unknown"


def _top(amounts: dict[str, float], digits: int) -> dict[str, float]:
    top = sorted(amounts.items(), key=lambda kv: -kv[1])[:5]
    return {name: rounded for name, value in top if (rounded := round(value, digits)) > 0}


def system_info(sample_s: float = 0.5) -> dict[str, Any]:
    before, (all_before, idle_before) = _processes(), _cpu_ticks()
    time.sleep(sample_s)
    procs, (all_after, idle_after) = _processes(), _cpu_ticks()
    ticks = max(all_after - all_before, 1)

    cpu: dict[str, float] = defaultdict(float)
    memory: dict[str, float] = defaultdict(float)
    for pid, (name, _, used) in procs.items():
        if pid in before and before[pid][0] == name:
            cpu[name] += 100 * (used - before[pid][2]) / ticks
        memory[name] += _private_bytes(pid) / GB

    kernel = sum(is_kernel for _, is_kernel, _ in procs.values())
    return {
        "processes": {"total": len(procs), "apps_and_services": len(procs) - kernel, "kernel_threads": kernel},
        "cpu": {
            "used_percent": round(100 * (1 - (idle_after - idle_before) / ticks)),
            "cores": os.cpu_count(),
            "busiest_percent_of_all_cores": _top(cpu, 1),
        },
        "memory": {**_memory(), "largest_gb": _top(memory, 1)},
        "disk": _disks(),
        "battery": _batteries() or "none found",
        "power_profile": _power_profile(),
    }
