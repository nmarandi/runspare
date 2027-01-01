"""Print this machine's load as JSON. Sent to hosts over SSH: standard library only, Python 3.9+."""

import ctypes
import glob
import json
import os
import subprocess
import sys
import time


def _run(*argv):
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=3, check=True, creationflags=flags).stdout.decode("utf-8", "replace")


def _windows():
    from ctypes import wintypes

    class Memory(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
            (n, ctypes.c_ulonglong) for n in ("total", "available", "a", "b", "c", "d", "e")]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    memory = Memory(length=ctypes.sizeof(Memory))
    if not kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
        raise OSError("GlobalMemoryStatusEx failed")

    def times():
        idle, system, user = (ctypes.c_ulonglong() for _ in range(3))
        if not kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(system), ctypes.byref(user)):
            raise OSError("GetSystemTimes failed")
        return idle.value, system.value + user.value  # system time includes idle time

    idle0, all0 = times()
    time.sleep(0.5)
    idle1, all1 = times()
    percent = 100.0 * (1 - (idle1 - idle0) / max(all1 - all0, 1))
    return {"cpu_percent": min(max(percent, 0.0), 100.0), "mem_total": memory.total, "mem_available": memory.available}


def _linux():
    with open("/proc/meminfo") as f:
        mem = {line.split(":")[0]: int(line.split()[1]) * 1024 for line in f if ":" in line}
    return {"load1": os.getloadavg()[0], "mem_total": mem["MemTotal"], "mem_available": mem["MemAvailable"]}


def _macos():
    total = int(_run("/usr/sbin/sysctl", "-n", "hw.memsize"))
    lines = _run("/usr/bin/vm_stat").splitlines()
    page = int(lines[0].split("page size of")[1].split()[0])
    pages = {k.strip(): int(v.strip().rstrip(".")) for k, v in (x.split(":", 1) for x in lines[1:] if ":" in x)
             if v.strip().rstrip(".").isdigit()}
    free = sum(pages.get("Pages " + k, 0) for k in ("free", "inactive", "speculative", "purgeable"))
    return {"load1": os.getloadavg()[0], "mem_total": total, "mem_available": min(free * page, total)}


def _number(text):
    try:
        return float(text)
    except ValueError:
        return None  # nvidia-smi prints [N/A] for some laptop and virtual cards


def _gpus():
    found = []
    try:
        out = _run("nvidia-smi", "--query-gpu=name,memory.total,memory.free,utilization.gpu",
                   "--format=csv,noheader,nounits")
        for line in out.splitlines():
            name, total, free, util = (x.strip() for x in line.rsplit(",", 3))
            found.append({"name": name, "total_mb": _number(total), "free_mb": _number(free), "util": _number(util)})
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    for used_file in sorted(glob.glob("/sys/class/drm/card*/device/mem_info_vram_used")):
        try:
            folder = os.path.dirname(used_file)
            with open(used_file) as f, open(folder + "/mem_info_vram_total") as g, open(folder + "/gpu_busy_percent") as h:
                used, total, util = int(f.read()), int(g.read()), float(h.read())
            found.append({"name": "AMD " + folder.split("/")[4], "total_mb": total / 2**20,
                          "free_mb": (total - used) / 2**20, "util": util})
        except (OSError, ValueError):
            pass
    return found


def measure(gpu):
    system = _windows if os.name == "nt" else _macos if sys.platform == "darwin" else _linux
    return {"cores": os.cpu_count() or 1, **system(), "gpus": _gpus() if gpu else []}


if __name__ == "__main__":
    print(json.dumps(measure(True)))
