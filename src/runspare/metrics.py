"""Ask every host how busy it is: Glances first, then our own probe."""

import http.client
import json
import math
import subprocess
import time
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from . import probe as probe_script
from .config import Host
from .session import program, ssh_argv

GLANCES_SECONDS = 2
PROBE_SECONDS = 6
MAX_REPLY = 1_000_000


@dataclass(frozen=True)
class Gpu:
    name: str
    total_mb: float | None
    free_mb: float | None
    used: float | None  # 0 to 1
    util: float | None  # 0 to 1
    temp: float | None = None  # degrees Celsius


@dataclass(frozen=True)
class Metrics:
    online: bool
    source: str
    cores: int | None = None
    load1: float | None = None
    cpu_percent: float | None = None
    mem_total: float | None = None
    mem_available: float | None = None
    gpus: tuple = ()
    error: str | None = None


class _Unusable(Exception):
    pass


def _number(data, key):
    value = data.get(key) if isinstance(data, dict) else None
    good = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return value if good else None


def _metrics(source, load, cpu, mem, gpus=()) -> Metrics:
    """Build Metrics from untrusted numbers, or raise when a score would be impossible."""
    cores, load1, percent = _number(load, "cores"), _number(load, "load1"), _number(cpu, "percent")
    total, available = _number(mem, "total"), _number(mem, "available")
    if not cores or cores < 1:
        load1 = None
    if load1 is None and percent is None:
        raise _Unusable("no CPU reading")
    if not total or total <= 0 or available is None:
        raise _Unusable("no memory reading")
    return Metrics(True, source, cores and int(cores), load1, percent, total, available, tuple(gpus))


def _fraction(percent):
    return None if percent is None else min(max(percent / 100, 0.0), 1.0)


def _get(connection, deadline, method, path, headers):
    def left():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise _Unusable("Glances is too slow")
        return seconds

    connection.timeout = left()
    if connection.sock:
        connection.sock.settimeout(left())
    connection.request(method, path, headers=headers)
    response = connection.getresponse()
    body = b""
    while chunk := response.read1(65536):
        body += chunk
        if len(body) > MAX_REPLY:
            raise _Unusable("Glances reply is too large")
        if connection.sock:
            connection.sock.settimeout(left())
    if response.status != 200:
        raise _Unusable(f"Glances answered {response.status} for {path}")
    return json.loads(body)


def glances(host: Host, gpu: bool) -> Metrics:
    parts = urlsplit(host.glances.url)
    kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    deadline = time.monotonic() + GLANCES_SECONDS
    # http.client uses no proxy and follows no redirect.
    connection = kind(parts.hostname, parts.port, timeout=GLANCES_SECONDS)
    headers = {}
    try:
        if host.glances.password_file:
            password = Path(host.glances.password_file).expanduser().read_text(encoding="utf-8").strip()
            basic = b64encode(f"{host.glances.username}:{password}".encode()).decode()
            # One login, then a token: Glances hashes the password slowly on every Basic request.
            reply = _get(connection, deadline, "POST", parts.path + "/api/5/token", {"Authorization": f"Basic {basic}"})
            headers = {"Authorization": f"Bearer {reply['access_token']}"}

        def get(plugin):
            return _get(connection, deadline, "GET", f"{parts.path}/api/5/{plugin}", headers)

        load, cpu, mem = get("load"), get("cpu"), get("mem")
        gpus = []
        if gpu:
            cards = get("gpu")
            cards = cards.get("data") if isinstance(cards, dict) else cards
            for card in cards if isinstance(cards, list) else []:
                if isinstance(card, dict):
                    gpus.append(Gpu(str(card.get("name") or "GPU"), None, None,
                                    _fraction(_number(card, "mem")), _fraction(_number(card, "proc"))))
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as e:
        raise _Unusable(f"Glances: {type(e).__name__}: {e}") from None
    finally:
        connection.close()
    return _metrics("glances", {"cores": _number(load, "cpucore"), "load1": _number(load, "min1")},
                    {"percent": _number(cpu, "total")}, mem, gpus)


def degrees(data) -> float | None:
    value = _number(data, "temp")
    return value if value is not None and -50 <= value <= 150 else None


def _gpu(card) -> Gpu:
    total, free = _number(card, "total_mb"), _number(card, "free_mb")
    used = min(max(1 - free / total, 0.0), 1.0) if total and free is not None else None
    return Gpu(str(card.get("name")), total, free, used, _fraction(_number(card, "util")), degrees(card))


def from_probe(source: str, data) -> Metrics:
    """Metrics from what probe.py measured. Raises when a score would be impossible."""
    return _metrics(source, data, {"percent": _number(data, "cpu_percent")},
                    {"total": _number(data, "mem_total"), "available": _number(data, "mem_available")},
                    [_gpu(c) for c in data.get("gpus", [])])


def probe(host: Host, gpu: bool) -> Metrics:
    source = "local_probe" if host.local else "ssh_fallback"
    try:
        if host.local:
            data = probe_script.measure(gpu)
        else:
            done = subprocess.run(ssh_argv(host), input=program(Path(probe_script.__file__).read_text(encoding="utf-8")),
                                  capture_output=True, timeout=PROBE_SECONDS)
            if done.returncode:
                lines = done.stderr.decode("utf-8", "replace").strip().splitlines()
                raise _Unusable(lines[-1] if lines else f"SSH exit code {done.returncode}")
            data = json.loads(done.stdout)
        return from_probe(source, data)
    except subprocess.TimeoutExpired:
        return Metrics(False, source, error=f"no answer in {PROBE_SECONDS} seconds")
    except Exception as e:  # a broken host must never stop the others
        return Metrics(False, source, error=str(e) or type(e).__name__)


def collect(host: Host, gpu: bool) -> Metrics:
    result = None
    if host.glances:
        try:
            result = glances(host, gpu)
        except _Unusable:
            pass
    if result is None:
        return probe(host, gpu)
    if gpu:  # Glances reports GPU memory only as a percentage
        exact = probe(host, gpu)
        if exact.gpus:
            result = replace(result, gpus=exact.gpus)
    return result


def collect_all(hosts, gpu: bool) -> dict[str, Metrics]:
    with ThreadPoolExecutor(max(len(hosts), 1)) as pool:
        return dict(zip([h.alias for h in hosts], pool.map(lambda h: collect(h, gpu), hosts)))
