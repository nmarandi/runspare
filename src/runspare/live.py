"""The page with the live load of every machine and the statistics. It works only while the command runs."""

import json
import secrets
import signal
import subprocess
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import probe, stats, waiting
from .config import Config, Host, state_dir
from .metrics import Metrics, degrees, from_probe
from .scoring import choose, cpu_now, score_host, too_busy
from .session import program, ssh_argv

RETRY_SECONDS = 5
READINGS = 60  # on a chart
MAX_LINE = 100_000


def stream_program(seconds: int) -> bytes:
    """probe.py, changed to keep measuring instead of measuring once."""
    source = Path(probe.__file__).read_text(encoding="utf-8")
    return program(f"__name__ = 'live'\n{source}\nwatch(sys.stdin.buffer, {seconds:d})\n")


class Monitor:
    """Collects readings of every machine until stop()."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.every = cfg.live_seconds
        self.window = self.every * READINGS
        self.silent = 10 + 2 * self.every  # without a reading for this long, a machine counts as offline
        self.points = {h.alias: deque(maxlen=2 * READINGS) for h in cfg.hosts}
        self.last: dict[str, Metrics] = {}
        self.seen, self.errors, self.processes, self.temps = {}, {}, {}, {}
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.threads = [threading.Thread(target=self._follow, args=(h,), daemon=True) for h in cfg.hosts]
        # Every machine has one color on the whole page, in order of first use.
        used = dict.fromkeys(row["host"] for row in stats.load())
        self.colors = {name: i for i, name in enumerate([*used, *(h.alias for h in cfg.hosts if h.alias not in used)])}

    def color(self, name: str) -> int:
        with self.lock:
            return self.colors.setdefault(name, len(self.colors))

    def start(self) -> None:
        for thread in self.threads:
            thread.start()

    def stop(self) -> None:
        self.stopped.set()
        with self.lock:
            processes = list(self.processes.values())
        for process in processes:
            _end(process)
        for thread in self.threads:
            thread.join(5)

    def _follow(self, host: Host) -> None:
        while not self.stopped.is_set():
            try:
                self._local(host) if host.local else self._remote(host)
            except Exception as e:  # one machine must never stop the others
                with self.lock:
                    self.errors[host.alias] = str(e) or type(e).__name__
                    self.last.pop(host.alias, None)
            self.stopped.wait(RETRY_SECONDS)

    def _local(self, host: Host) -> None:
        for data in probe.readings(self.every):
            if self.stopped.is_set():
                return
            self._add(host, data)

    def _remote(self, host: Host) -> None:
        process = subprocess.Popen(ssh_argv(host), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with self.lock:
            self.processes[host.alias] = process
        try:
            if self.stopped.is_set():
                return
            problem = None
            try:
                process.stdin.write(stream_program(self.every))
                process.stdin.flush()
                while line := process.stdout.readline(MAX_LINE):
                    try:
                        data = json.loads(line)
                    except ValueError:
                        problem = f"the SSH login prints extra text: {line[:80]!r}"
                        continue
                    self._add(host, data)
                    process.stdin.write(b"\n")  # tells the other side that somebody still watches
                    process.stdin.flush()
            except OSError:
                pass  # the connection closed; stderr says why
            _end(process)
            lines = process.stderr.read().decode("utf-8", "replace").strip().splitlines()
            raise ConnectionError(lines[-1] if lines else problem or "the connection closed")
        finally:
            _end(process)

    def _add(self, host: Host, data) -> None:
        m = from_probe("live", data)
        now = time.time()
        temp = degrees(data)
        card = max(m.gpus, key=lambda g: g.util or 0, default=None)
        with self.lock:
            self.last[host.alias], self.seen[host.alias] = m, now
            self.temps[host.alias] = temp, data.get("temp_sure") is True
            self.errors.pop(host.alias, None)
            self.points[host.alias].append((round(now, 2), round(cpu_now(host, m), 3), round(min(max(1 - m.mem_available / m.mem_total, 0.0), 1.0), 3),
                                            card and card.util, temp and round(temp / 100, 3)))

    def snapshot(self) -> dict:
        """Everything the page shows."""
        now = time.time()
        with self.lock:
            last, seen, errors = dict(self.last), dict(self.seen), dict(self.errors)
            points = {name: list(p) for name, p in self.points.items()}
        metrics, rows = {}, []
        for host in self.cfg.hosts:
            name = host.alias
            m, error = last.get(name), errors.get(name)
            if m and now - seen[name] > self.silent:
                m, error = None, f"no answer for {now - seen[name]:.0f} seconds"
            metrics[name] = m or Metrics(False, "live", error=error)
            row = {"name": name, "color": self.colors[name], "online": bool(m), "error": error,
                   "points": [p for p in points[name] if p[0] > now - self.window - 2 * self.every]}
            if m:
                card = max(m.gpus, key=lambda g: g.util or 0, default=None)
                row |= {"cores": m.cores, "memory_gb": round(m.mem_total / 2**30, 1), "score": round(score_host(self.cfg, host, m, gpu=False), 2),
                        "memory_used_gb": round((m.mem_total - m.mem_available) / 2**30, 1),
                        "temp_sure": self.temps[name][1],
                        "gpu": card and {"name": card.name, "temp": card.temp, "total_gb": card.total_mb and round(card.total_mb / 1024, 1),
                                         "used_gb": None if card.free_mb is None or not card.total_mb else round((card.total_mb - card.free_mb) / 1024, 1)}}
            rows.append(row)
        ready = all(r["online"] or r["error"] for r in rows)
        shell = "bash" if any("bash" in h.shells for h in self.cfg.hosts) else next(iter(self.cfg.local.shells))
        full = {h.alias: why for h in self.cfg.hosts if self.cfg.max_wait_minutes and (why := too_busy(self.cfg, h, metrics[h.alias]))}
        following, anyway = (choose(self.cfg, metrics, gpu=False, needs=(), shell=shell, excluded=e).alias if ready else None for e in (full, {}))
        return {"now": now, "window": self.window, "every": self.every, "silent": self.silent, "next": following, "full": bool(anyway and not following), "waiting": waiting.show(now), "hosts": rows}


def _end(process) -> None:
    """Closing stdin ends the other side too."""
    try:
        process.stdin.close()
    except (OSError, ValueError):  # ValueError: another thread closes it at the same moment
        pass
    try:
        process.wait(2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # the browser closed the connection early


def serve(monitor: Monitor):
    """Start the web server for this computer only. Returns (server, address)."""
    key, nonce = secrets.token_urlsafe(16), secrets.token_urlsafe(16)
    page = Path(__file__).with_name("live.html").read_text(encoding="utf-8")
    for name, value in (("NONCE", nonce), ("LIGHT", stats.color_vars(stats.LIGHT)), ("DARK", stats.color_vars(stats.DARK)), ("STYLE", stats.STYLE)):
        page = page.replace("{{" + name + "}}", value)
    policy = f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; connect-src 'self'; frame-ancestors 'none'"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == f"/{key}/":
                kind, body = "text/html; charset=utf-8", page.encode()
            elif self.path == f"/{key}/data":
                kind, body = "application/json", json.dumps(monitor.snapshot()).encode()
            elif self.path == f"/{key}/stats":
                s = stats.summarize(stats.load(), time.time())
                kind, body = "text/html; charset=utf-8", stats.section(s, monitor.color).encode("utf-8", "replace")
            else:
                return self.send_error(404)
            self.send_response(200)
            for name, value in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                                ("Content-Security-Policy", policy), ("Referrer-Policy", "no-referrer"), ("X-Content-Type-Options", "nosniff")):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = _Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}/{key}/"


def show(cfg: Config) -> int:
    stop = threading.Event()
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stop.set())
    monitor = Monitor(cfg)
    server, url = serve(monitor)
    monitor.start()
    (state_dir() / "stats.html").unlink(missing_ok=True)  # the page that 0.2.0 saved
    print(f"\nLive page: {url}\nIt works until you press Ctrl+C here.", flush=True)
    webbrowser.open(url)
    try:
        while not stop.wait(0.5):  # short waits, or Windows would not notice Ctrl+C
            pass
    finally:
        server.shutdown()
        monitor.stop()
    print("Stopped.")
    return 0
