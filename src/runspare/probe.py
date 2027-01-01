"""Print this machine's load as JSON. Sent to hosts over SSH: standard library only, Python 3.9+."""

import ctypes
import glob
import json
import os
import subprocess
import sys
import threading
import time

SILENCE_SECONDS = 60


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


def _ticks():
    """(idle, all) processor time since the start. Linux and macOS only."""
    if sys.platform == "darwin":
        system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        system.mach_host_self.restype = ctypes.c_uint
        ticks, count = (ctypes.c_uint * 4)(), ctypes.c_uint(4)  # user, system, idle, nice
        if system.host_statistics(ctypes.c_uint(system.mach_host_self()), 3, ticks, ctypes.byref(count)):
            raise OSError("host_statistics failed")
        return ticks[2], sum(ticks)
    with open("/proc/stat") as f:
        ticks = [int(x) for x in f.readline().split()[1:9]]
    return ticks[3] + ticks[4], sum(ticks)


def _busy(before):
    """(new ticks, processor use in percent since the ones before), or None when the numbers never move."""
    for _ in range(20):  # macOS repeats the same answer for a while
        after = _ticks()
        if after[1] > before[1]:
            return after, min(max(100.0 * (1 - (after[0] - before[0]) / (after[1] - before[1])), 0.0), 100.0)
        time.sleep(0.1)
    return before, None


def readings(seconds):
    """Measure again and again. cpu_percent is the processor use since the reading before."""
    windows = os.name == "nt"  # measure() already reports it there
    before = None if windows else _ticks()
    time.sleep(0 if windows else 0.3)
    while True:
        began = time.monotonic()
        data = measure(True)
        if not windows:
            before, data["cpu_percent"] = _busy(before)
        yield data
        time.sleep(max(seconds - (time.monotonic() - began), 0.1))


def watch(stdin, seconds):
    """Print readings until stdin closes or stays silent, so nothing is left running here."""
    heard = [time.monotonic()]

    def listen():
        while stdin.read1(4096):
            heard[0] = time.monotonic()
        os._exit(0)

    threading.Thread(target=listen, daemon=True).start()
    for data in readings(seconds):
        try:
            print(json.dumps(data), flush=True)
        except OSError:
            os._exit(0)
        if time.monotonic() - heard[0] > SILENCE_SECONDS + 2 * seconds:
            os._exit(0)


if __name__ == "__main__":
    print(json.dumps(measure(True)))
