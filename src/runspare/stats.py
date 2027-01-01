"""Remember how long each run took and where, and turn it into a summary and a part of the page."""

import json
import os
import sys
import time
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from statistics import median

from . import sessions
from .config import state_dir
from .runner import Busy, FileLock

DAYS = 30
MAX_COMMAND = 300
SLOTS = 96  # parts of the clock, 15 minutes each
MAX_TASKS, MAX_SESSIONS, MAX_LATEST = 40, 20, 30  # shown on the page
FAILED = ("command_failed", "timeout", "connection_lost")
WORDS = {"ok": "ok", "command_failed": "failed", "timeout": "timed out", "connection_lost": "connection lost", "cancelled": "cancelled"}
KINDS = {"time": (int, float), "folder": str, "project": str, "command": str, "host": str, "status": str,
         "total": (int, float), "run": (int, float)}


def history_file() -> Path:
    return state_dir() / "history.jsonl"


def _private(path: Path, flags: int) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT | flags | getattr(os, "O_BINARY", 0), 0o600)


def _replace(path: Path, data: bytes) -> None:
    temp = path.with_name(f"{path.name}.{os.getpid()}.new")
    with os.fdopen(_private(temp, os.O_TRUNC), "wb") as f:
        f.write(data)
    os.replace(temp, path)


def save(row: dict, keep: int) -> None:
    """Add one run and drop all but the newest ones. Raises OSError or Busy if that is not possible."""
    if len(row["command"]) > MAX_COMMAND:
        row = {**row, "command": row["command"][:MAX_COMMAND] + "..."}
    path = history_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + 2
    while True:
        try:
            lock = FileLock(path.with_suffix(".lock"))
            break
        except Busy:
            if time.monotonic() > end:
                raise
            time.sleep(0.01)
    try:
        with os.fdopen(_private(path, os.O_APPEND), "ab") as f:
            f.write(json.dumps(row).encode() + b"\n")
        lines = path.read_bytes().splitlines(keepends=True)
        if len(lines) > keep:
            _replace(path, b"".join(lines[-keep:]))
    finally:
        lock.release()


def load() -> list[dict]:
    """All saved runs, oldest first, without damaged lines."""
    try:
        lines = history_file().read_bytes().splitlines()
    except FileNotFoundError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and all(isinstance(row.get(k), kind) for k, kind in KINDS.items()):
            for k in ("agent", "session"):  # missing in runs typed by a person, and before 0.4.0
                if not isinstance(row.get(k), str):
                    row[k] = ""
            rows.append(row)
    return rows


def summarize(rows: list[dict], now: float) -> dict:
    hosts = list(dict.fromkeys(r["host"] for r in rows))  # in order of first use
    today = datetime.fromtimestamp(now).date()
    days = {today - timedelta(days=n): {} for n in reversed(range(DAYS))}
    start = datetime.combine(min(days), datetime.min.time()).timestamp()
    rows = [r for r in rows if start <= r["time"]]
    for r in rows:
        day = days.get(datetime.fromtimestamp(r["time"]).date())
        if day is not None:  # not when the clock was wrong and the run seems to be from tomorrow
            day[r["host"]] = day.get(r["host"], 0) + r["run"]
    clock = {}
    for r in rows:
        slots = clock.setdefault(r["host"], [0.0] * SLOTS)
        at, left = datetime.fromtimestamp(r["time"]), min(max(r["run"], 0), DAYS * 86400)
        second = at.hour * 3600 + at.minute * 60 + at.second
        while left > 0:
            part = min(left, 900 - second % 900)
            slots[int(second // 900) % SLOTS] += part
            second, left = second + part, left - part

    def group(*keys):
        groups = {}
        for row in rows:
            groups.setdefault(tuple(row[k] for k in keys), []).append(row)
        return groups

    def totals(some):
        return {"runs": len(some), "failed": sum(r["status"] in FAILED for r in some), "seconds": sum(r["run"] for r in some)}

    machines = [{"host": host, **totals(some)} for (host,), some in group("host").items()]
    started_by = [{"agent": agent, "session": session, "last": some[-1]["time"], "projects": list(dict.fromkeys(r["project"] for r in reversed(some))),
                   "machines": {h: sum(r["run"] for r in some if r["host"] == h) for h in hosts if any(r["host"] == h for r in some)}, **totals(some)}
                  for (agent, session), some in group("agent", "session").items()]
    tasks = []
    for (folder, command, host), some in group("folder", "command", "host").items():
        good = [r for r in some if r["status"] == "ok"]
        tasks.append({"folder": folder, "project": some[-1]["project"], "command": command, "host": host, **totals(some), "good": len(good),
                      "typical": median(r["run"] for r in good) if good else None,
                      "typical_total": median(r["total"] for r in good) if good else None,
                      "longest": max(r["run"] for r in some)})
    # Rows of one task stay together, and the task that took the most time comes first.
    size = {key: sum(r["run"] for r in some) for key, some in group("folder", "command").items()}
    tasks.sort(key=lambda t: (-size[t["folder"], t["command"]], t["folder"], t["command"], t["host"]))
    return {**totals(rows), "machines": sorted(machines, key=lambda m: -m["seconds"]), "tasks": tasks,
            "sessions": sorted(started_by, key=lambda x: -x["last"]),
            "latest": rows[::-1], "hosts": hosts, "clock": clock, "days": [{"date": d, "hosts": used} for d, used in days.items()]}


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    if seconds < 9.95:
        return f"{seconds:.1f} s"
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02}s"
    minutes = round(seconds / 60)
    return f"{minutes // 60}h {minutes % 60:02}m"


def _plain(text: str) -> str:
    """One line without control characters, which could change a terminal or hide text."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def _count(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _when(seconds: float) -> str:
    return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M")


# --- the page ---

LIGHT = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647")
DARK = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263")


def color_vars(colors) -> str:
    return "".join(f"--m{i}:{c};" for i, c in enumerate(colors))


STYLE = f"""
:root{{color-scheme:light dark;--page:#f9f9f9;--card:#fff;--ink:#191919;--soft:#666;--line:#e7e7e7;--bad:#dc3c3d;--other:#8a8a8a;{color_vars(LIGHT)}}}
@media(prefers-color-scheme:dark){{:root{{--page:#0b0b0b;--card:#191919;--ink:#efefef;--soft:#9c9c9c;--line:#303030;{color_vars(DARK)}}}}}
""" + """
*{box-sizing:border-box;margin:0}
body{background:var(--page);color:var(--ink);font:15px/1.5 system-ui,"Segoe UI",sans-serif}
main{max-width:1040px;margin:auto;padding:48px 20px 64px}
header{margin-bottom:24px;display:flex;flex-wrap:wrap;justify-content:space-between;align-items:baseline;gap:4px 24px}
h1{font-size:20px;font-weight:650;letter-spacing:-.01em}
h2{font-size:18px;font-weight:650;letter-spacing:-.01em}
p,small{color:var(--soft)}
code{font:13px/1.5 ui-monospace,"Cascadia Mono",Consolas,monospace}
section{margin-top:48px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:24px}
i{display:inline-block;width:10px;height:10px;border-radius:3px;background:var(--c);flex:none}
.num{font-variant-numeric:tabular-nums;white-space:nowrap}
.hero{display:grid;grid-template-columns:minmax(0,400px) minmax(0,1fr);gap:24px 48px;align-items:center;padding:32px;border-radius:20px;color:#efefef;
--soft:#a2a7b0;--line:#2b303a;background:radial-gradient(circle at 24% 50%,#232a38,#14171e 62%);""" + color_vars(DARK) + """}
.dial{display:block;width:100%;height:auto;overflow:visible}
.dial circle{fill:none;stroke-width:var(--w)}.dial .track{stroke:#fff;opacity:.07}
.dial .on{stroke:var(--c);animation:on .5s both}
.dial text{fill:var(--soft);font-size:13px;text-anchor:middle;dominant-baseline:central}
.dial .total{fill:#fff;font-size:44px;font-weight:300;letter-spacing:-.03em}
.hero .lead{color:#fff;font-size:clamp(26px,3.6vw,36px);font-weight:650;line-height:1.15;letter-spacing:-.025em;text-wrap:balance;margin:0 0 24px;overflow-wrap:anywhere}
.key{list-style:none;padding:0}
.key li{display:flex;align-items:baseline;gap:10px;padding:8px 0;border-bottom:1px solid var(--line)}
.key span{flex:1;overflow-wrap:anywhere}.key b{font-weight:600}
.note{text-align:center;font-size:13px;margin-top:12px}
.facts{display:grid;gap:8px;margin-top:24px}
.facts div{display:flex;gap:16px}.facts dt{color:var(--soft);flex:0 0 88px}.facts dd{margin:0;min-width:0;overflow-wrap:anywhere}
@keyframes on{from{opacity:0}}
@keyframes up{from{transform:scaleY(0)}}
@keyframes out{from{transform:scaleX(0)}}
.days{display:flex;gap:3px;height:160px;margin-top:32px;border-bottom:1px solid var(--line);border-top:1px dashed var(--line);position:relative}
.top{position:absolute;top:-24px;right:0;font-size:13px;color:var(--soft)}
.day{flex:1;min-width:0;display:flex;flex-direction:column-reverse;gap:2px;position:relative;outline-offset:2px}
.day>span{transform-origin:bottom;animation:up .6s cubic-bezier(.2,.8,.2,1) both;background:var(--c);min-height:2px;max-width:28px;width:100%;margin:0 auto}
.day>span:nth-last-child(2){border-radius:4px 4px 0 0}
.day:hover,.day:focus{background:var(--line)}
.tip{display:none;position:absolute;bottom:calc(100% + 6px);left:50%;transform:translateX(-50%);z-index:1;background:var(--ink);color:var(--card);border-radius:6px;padding:8px 12px;font-size:13px;white-space:nowrap}
.day:nth-child(-n+8) .tip{left:0;transform:none}.day:nth-last-child(-n+8) .tip{left:auto;right:0;transform:none}
.day:hover .tip,.day:focus .tip{display:block}
.tip div{display:flex;align-items:center;gap:6px}
.ends{display:flex;justify-content:space-between;font-size:13px;color:var(--soft);margin-top:6px}
.task{padding:20px 0;border-bottom:1px solid var(--line)}.task:first-child{padding-top:0}.task:last-child{border:0;padding-bottom:0}
.task>code{display:block;font-size:14px;overflow-wrap:anywhere}
.row{display:grid;grid-template-columns:130px 1fr 84px 210px;gap:4px 16px;align-items:center;margin-top:10px}
.who{display:flex;align-items:center;gap:8px;min-width:0;overflow-wrap:anywhere}
.bar{display:flex;height:12px;transform-origin:left;animation:out .7s cubic-bezier(.2,.8,.2,1) both}
.bar span{background:var(--c);min-width:2px}.bar span:last-child{border-radius:0 4px 4px 0}.bar .extra{opacity:.35;min-width:0}
.row b{text-align:right;font-weight:650}.row small{font-size:13px}
.fast{display:inline-block;color:var(--ink);margin-left:10px;font-size:13px;font-weight:600}
.wide{overflow-x:auto}
table{border-collapse:collapse;width:100%}
th{text-align:left;font-weight:500;font-size:13px;color:var(--soft);white-space:nowrap}
th,td{padding:10px 20px 10px 0;border-bottom:1px solid var(--line);vertical-align:top}
th{padding-top:0}tr:last-child td{border:0;padding-bottom:0}
td .who{white-space:nowrap}td b{display:block;font-weight:600;min-width:200px;overflow-wrap:anywhere}td code{display:block;min-width:200px;overflow-wrap:anywhere}td.num{color:var(--soft)}td.time{text-align:right;color:var(--ink)}
.bad::before{content:"\\2715";color:var(--bad);margin-right:6px;font-weight:700}
.head{margin-bottom:16px}
@media(prefers-reduced-motion:reduce){*{animation:none!important}}
@media(max-width:760px){.hero{grid-template-columns:1fr;padding:24px 20px}.dial{max-width:360px;margin:auto}}
@media(max-width:640px){main{padding-top:28px}.card{padding:16px}.row{grid-template-columns:1fr auto}.row .bar{grid-column:1/-1;grid-row:2}.row small{grid-column:1/-1}.days{gap:1px}}
"""


def _text(text) -> str:
    return escape(_plain(str(text)))


def _runs(row) -> str:
    return _count(row["runs"], "run") + (f", {row['failed']} failed" if row["failed"] else "")


def _faster(some):
    """(the fastest machine's row, how many times faster), once two machines have enough runs to say so."""
    known = sorted((t for t in some if t["good"] >= 3), key=lambda t: t["typical_total"])
    if len(known) > 1:
        ratio = known[-1]["typical_total"] / max(known[0]["typical_total"], 0.01)
        if ratio >= 1.1:
            return known[0], ratio
    return None, 1


def _dial(s: dict, colors: dict) -> str:
    """A 24-hour clock with a ring per machine. Brighter means busier at that time of day."""
    shown = s["machines"][:6]
    step = min(30, 90 / len(shown))
    most = max(max(slots) for slots in s["clock"].values()) or 1
    rings = ""
    for i, m in enumerate(shown):
        ring = f'r="{176 - i * step:.1f}" pathLength="{SLOTS}" style="--w:{step * 0.72:.1f}px;'
        rings += f'<circle class="track" {ring}" stroke-dasharray=".78 .22" transform="rotate(-90)"/><g style="{colors[m["host"]]}">'
        for n, seconds in enumerate(s["clock"][m["host"]]):
            if seconds:
                at = f"{n // 4:02}:{n % 4 * 15:02}"
                rings += (f'<circle class="on" {ring}animation-delay:{n * 9}ms" stroke-opacity="{0.45 + 0.55 * seconds / most:.2f}" '
                          f'stroke-dasharray=".78 {SLOTS}" transform="rotate({n * 360 / SLOTS - 90:g})">'
                          f'<title>{_text(m["host"])}, from {at}: {duration(seconds)}</title></circle>')
        rings += "</g>"
    hours = "".join(f'<text x="{x}" y="{y}">{h}</text>' for h, x, y in (("00", 0, -206), ("06", 208, 0), ("12", 0, 206), ("18", -208, 0)))
    return (f'<svg class="dial" viewBox="-220 -220 440 440" role="img" aria-label="When in the day each machine was working">{rings}{hours}'
            f'<text class="total" y="-8">{duration(s["seconds"])}</text><text y="26">in {DAYS} days</text></svg>')


def section(s: dict, place) -> str:
    """The statistics as HTML. place(host) is the number of the machine's color; past the eighth, machines share gray."""
    if not s["runs"]:
        return f"<p>No runs in the last {DAYS} days. Commands started through runspare appear here.</p>"
    colors = {host: f"--c:var(--m{place(host)})" if place(host) < len(LIGHT) else "--c:var(--other)" for host in s["hosts"]}

    def who(host):
        return f'<span class="who" style="{colors[host]}"><i></i>{_text(host)}</span>'

    key = "".join(f'<li style="{colors[m["host"]]}"><i></i><span>{_text(m["host"])}</span><small>{_runs(m)}</small><b class="num">{duration(m["seconds"])}</b></li>'
                  for m in s["machines"])
    top = s["machines"][0]
    part = round(100 * top["seconds"] / (s["seconds"] or 1))
    lead = f"{_text(top['host'])} did {'all' if len(s['machines']) == 1 else f'{part}%'} of the work"

    most = max(sum(d["hosts"].values()) for d in s["days"]) or 1
    days = ""
    for d in s["days"]:
        used = [(h, d["hosts"][h]) for h in s["hosts"] if h in d["hosts"]]
        name = f"{d['date']:%a} {d['date'].day} {d['date']:%b}"
        label = ", ".join(f"{h} {duration(v)}" for h, v in used) or "nothing"
        days += (f'<div class="day"{" tabindex=0" if used else ""} role="img" aria-label="{_text(f"{name}: {label}")}">'
                 + "".join(f'<span style="{colors[h]};height:{100 * v / most:.2f}%"></span>' for h, v in used)
                 + f'<div class="tip"><strong>{name}</strong>'
                 + ("".join(f'<div style="{colors[h]}"><i></i>{_text(h)} {duration(v)}</div>' for h, v in used) or "<div>nothing</div>") + "</div></div>")
    busiest = max(s["days"], key=lambda d: sum(d["hosts"].values()))["date"]
    first, last = s["days"][0]["date"], s["days"][-1]["date"]

    groups = {}
    for t in s["tasks"]:
        groups.setdefault((t["folder"], t["command"]), []).append(t)
    tasks = ""
    for some in list(groups.values())[:MAX_TASKS]:
        longest = max(t["typical_total"] or 0 for t in some) or 1
        fastest, ratio = _faster(some)
        tasks += f'<div class="task"><code>{_text(some[0]["command"])}</code><small title="{_text(some[0]["folder"])}">{_text(some[0]["project"])}</small>'
        for t in some:
            run = t["typical"] or 0
            extra = max((t["typical_total"] or 0) - run, 0)
            badge = f'<span class="fast">{ratio:.1f}x faster</span>' if t is fastest else ""
            tasks += (f'<div class="row" style="{colors[t["host"]]}">{who(t["host"])}<div class="bar"><span style="width:{100 * run / longest:.1f}%"></span>'
                      f'<span class="extra" style="width:{100 * extra / longest:.1f}%"></span></div><b class="num">{duration(t["typical_total"])}</b>'
                      f'<small>{_runs(t)}{badge}</small></div>')
        tasks += "</div>"

    fastest, ratio = max((_faster(some) for some in groups.values()), key=lambda found: found[1])
    win = f'<div><dt>Best win</dt><dd>{_text(_cut(fastest["command"], 60))}<br><small>{ratio:.1f}x faster on {_text(fastest["host"])}</small></dd></div>' if fastest else ""

    names = {}

    def name_of(row):
        key = row["agent"], row["session"]
        if key not in names:
            names[key] = sessions.title(*key) if row["session"] else "No session"
        return _text(_cut(names[key], 80))

    started_by = "".join(
        f'<tr><td><b>{name_of(x)}</b><small>{_text(", ".join(x["projects"][:3]))}{" and more" if len(x["projects"]) > 3 else ""}</small></td>'
        f'<td>{"".join(f"""<span class="who" style="{colors[h]}"><i></i>{_text(h)} {duration(v)}</span>""" for h, v in x["machines"].items())}</td>'
        f'<td class="num">{_runs(x)}</td><td class="num time">{duration(x["seconds"])}</td><td class="num">{_when(x["last"])}</td></tr>'
        for x in s["sessions"][:MAX_SESSIONS])
    latest = "".join(
        f'<tr><td class="num">{_when(r["time"])}</td><td><code>{_text(r["command"])}</code><small>{_text(r["project"])}{f", {name_of(r)}" if r["session"] else ""}</small></td>'
        f'<td>{who(r["host"])}</td><td class="num time">{duration(r["total"])}</td>'
        f'<td class="num"><span{" class=bad" if r["status"] in FAILED else ""}>{_text(WORDS.get(r["status"], r["status"]))}</span></td></tr>'
        for r in s["latest"][:MAX_LATEST])

    def more(shown, all_of_them):
        return f", newest {shown} of {all_of_them}" if all_of_them > shown else ""

    return f"""<div class="hero"><div>{_dial(s, colors)}<p class="note">When in the day each machine worked. Brighter is busier.</p></div><div><p class="lead">{lead}</p><ul class="key">{key}</ul>
<dl class="facts"><div><dt>Busiest day</dt><dd>{busiest.day} {busiest:%B}, {duration(most)}</dd></div>{win}</dl></div></div>
<section><h2>Day by day</h2><div class="days"><div class="top">{duration(most)}</div>{days}</div>
<div class="ends"><span>{first.day} {first:%b}</span><span>{last.day} {last:%b}</span></div></section>
<section><div class="head"><h2>Which machine is faster?</h2>
<p>Typical time of each task's successful runs. The pale end of a bar is choosing a machine and copying files.</p></div><div class="card">{tasks}</div>
{f"<p>The {MAX_TASKS} tasks that took the most time, of {len(groups)}.</p>" if len(groups) > MAX_TASKS else ""}</section>
<section><div class="head"><h2>Sessions</h2><p>Who started the runs. "No session" means typed in a terminal, or saved before runspare 0.4.0{more(MAX_SESSIONS, len(s["sessions"]))}.</p></div><div class="card wide">
<table><thead><tr><th scope="col">Session</th><th scope="col">Machines</th><th scope="col">Runs</th><th scope="col">Time</th><th scope="col">Last run</th></tr></thead>
<tbody>{started_by}</tbody></table></div></section>
<section><div class="head"><h2>Latest runs</h2><p>{_count(s["runs"], "run")}, {s["failed"]} failed{more(MAX_LATEST, s["runs"])}</p></div><div class="card wide">
<table><thead><tr><th scope="col">Started</th><th scope="col">Task</th><th scope="col">Machine</th><th scope="col">Time</th><th scope="col">Result</th></tr></thead>
<tbody>{latest}</tbody></table></div></section>
"""


# --- the command ---


def _cut(text: str, width: int) -> str:
    text = _plain(text)
    return text if len(text) <= width else text[: width - 3] + "..."


def can_open() -> bool:
    """Not for agents and scripts, nor where a text browser would take over the terminal."""
    return sys.stdout.isatty() and (sys.platform in ("win32", "darwin") or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")))


def print_summary() -> int:
    now = time.time()
    s = summarize(load(), now)
    if not s["runs"]:
        print(f"No runs saved in the last {DAYS} days. Only commands started through runspare count.")
        return 0
    print(f"Last {DAYS} days: {_count(s['runs'], 'run')}, {duration(s['seconds'])}, {s['failed']} failed\n")
    most = max(m["seconds"] for m in s["machines"]) or 1
    for m in s["machines"]:
        print(f"{m['host']:<16} {'#' * round(20 * m['seconds'] / most):<20} {duration(m['seconds']):>8}  {_count(m['runs'], 'run')}")
    print(f"\n{'Task':<40} {'Machine':<16} {'Runs':>5} {'Typical':>8} {'Longest':>8} {'Failed':>6}")
    for t in s["tasks"][:10]:
        print(f"{_cut(t['command'], 40):<40} {t['host']:<16} {t['runs']:>5} {duration(t['typical']):>8} {duration(t['longest']):>8} {t['failed']:>6}")
    return 0
