"""The runspare command."""

import argparse
import json
import math
import os
import signal
import sys
import threading
from pathlib import Path

from .config import SHELLS, SYNC_MODES, ConfigError, load_config
from .dispatch import Request, hosts_status, run
from .session import Cancelled

USAGE = """runspare [options] [--] COMMAND ARGS...
       runspare [options] -c "SHELL STRING"
       runspare init | doctor | status | stats | trust | mcp"""
ABOUT = """Run a command on the freest of your machines.

  init     set up your machines        status   show how busy each one is
  doctor   check them and show fixes   trust    approve this project's setup step
  mcp      start the MCP server        stats    show live load, and how long runs took"""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(125, f"[runspare] {message}\nusage: {USAGE}\n")


def _seconds(text):
    value = float(text)
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError("must be more than 0")
    return value


def parse(argv: list[str]):
    """Return (options, words). Options end at the first word that is not one."""
    p = _Parser(prog="runspare", usage=USAGE, description=ABOUT, allow_abbrev=False,
                formatter_class=argparse.RawDescriptionHelpFormatter)
    valued = ["-c"]

    def value(name, **kw):
        valued.append(name)
        p.add_argument(name, **kw)

    p.add_argument("-c", metavar="STRING", help="a shell command, for pipes and &&")
    value("--host", metavar="NAME", help="use this machine instead of choosing")
    p.add_argument("--gpu", action="store_true", help="needs a GPU with enough free memory")
    value("--needs", metavar="TAG", action="append", default=[], help="only machines with this tag (repeatable)")
    value("--pull", metavar="PATH", action="append", default=[], help="copy this file or folder back afterwards (repeatable)")
    value("--sync", choices=SYNC_MODES, default="auto", help="how files get to the other machine")
    value("--shell", choices=SHELLS, help="default: bash")
    value("--timeout", metavar="SECONDS", type=_seconds, help="stop the command after this long")
    value("--env", metavar="NAME[=VALUE]", action="append", default=[], help="set or copy an environment variable (repeatable)")
    value("--log", metavar="FILE", help="also write the output to this file")
    p.add_argument("--dry-run", action="store_true", help="show the choice and the plan, run nothing")
    i = 0
    while i < len(argv) and argv[i].startswith("-") and argv[i] != "--":
        i += 2 if argv[i] in valued else 1
    options, words = p.parse_args(argv[:i]), argv[i:]
    if words[:1] == ["--"]:
        words = words[1:]
    if bool(words) == (options.c is not None):
        p.error("give either a command or -c, not both" if words else "no command given")
    return options, words


def parse_env(items) -> dict:
    env = {}
    for item in items:
        name, has_value, value = item.partition("=")
        if not has_value and name not in os.environ:
            raise ConfigError(f"--env {name}: that variable is not set here")
        env[name] = value if has_value else os.environ[name]
    return env


def say(text: str) -> None:
    for line in text.splitlines():
        print(f"[runspare] {line}", file=sys.stderr, flush=True)


def run_command(argv: list[str]) -> int:
    options, words = parse(argv)
    cancel = threading.Event()
    for name in ("SIGTERM", "SIGHUP"):  # SIGHUP: the terminal was closed
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: cancel.set())
    log = None
    if options.log and not options.dry_run:
        try:
            log = open(options.log, "ab")  # emptied only once there is something new to write
        except OSError as e:
            raise ConfigError(f"cannot write {options.log}: {e.strerror}") from None
    log_used = False
    lock = threading.Lock()

    def empty_log():
        nonlocal log_used
        if log and not log_used:
            log.truncate(0)
            log_used = True

    def output(name, data):
        with lock:
            try:
                stream = getattr(sys, name).buffer
                stream.write(data)
                stream.flush()
            except OSError:  # whoever read our output has gone, for example `| head`
                cancel.set()
            if log:
                empty_log()
                log.write(data)

    request = Request(
        cwd=Path.cwd(), command=options.c, words=words or None, host=options.host, gpu=options.gpu, needs=tuple(options.needs),
        pull=tuple(options.pull), sync=options.sync, shell=options.shell, timeout=options.timeout,
        env=parse_env(options.env), dry_run=options.dry_run)
    try:
        result = run(load_config(), request, output, say, cancel)
        if result.status != "dispatcher_error":
            empty_log()
    finally:
        if log:
            log.close()
    if result.plan:
        print(json.dumps(result.plan, indent=2))
    if result.pulled_files:
        say(f"pulled {len(result.pulled_files)} files")
    if result.status in ("dispatcher_error", "connection_lost"):
        say(f"error: {result.error}")
    elif result.status == "timeout":
        say(f"error: stopped after {options.timeout:g} seconds")
    # Linux and macOS keep only 8 bits, which could turn a Windows failure into 0.
    return result.exit_code if os.name == "nt" or result.exit_code < 256 else 255


def show_status() -> int:
    for row in hosts_status(load_config()):
        if not row["online"]:
            print(f"{row['host']:<16} offline  {row['error']}")
            continue
        print(f"{row['host']:<16} score {row['score']:.2f}  CPU {row['cpu']:>4.0%}  free memory {row['free_memory_gb']:.1f} of "
              f"{row['memory_gb']:.1f} GB  ({row['source']})")
        for g in row["gpus"]:
            free = "unknown" if g["free_mb"] is None else f"{g['free_mb']:.0f} MB"
            print(f"{'':<16} GPU {g['name']}: free memory {free}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")
    try:
        command = argv[0] if len(argv) == 1 else None
        if command in ("init", "doctor", "trust"):
            from . import setup_cmds

            return {"init": setup_cmds.init, "trust": setup_cmds.trust_project,
                    "doctor": lambda: setup_cmds.doctor(load_config())}[command]()
        if command == "status":
            return show_status()
        if command == "stats":
            from . import live, stats

            stats.print_summary()
            return live.show(load_config()) if stats.can_open() else 0
        if command == "mcp":
            from .mcp_server import serve

            return serve()
        if argv and argv[0] in ("init", "doctor", "status", "stats", "trust", "mcp"):
            raise ConfigError(f"runspare {argv[0]} takes no arguments; to run a program with that name use: runspare -- {argv[0]} ...")
        return run_command(argv)
    except ConfigError as e:
        say(f"error: {e}")
        return 125
    except (KeyboardInterrupt, Cancelled, EOFError):
        say("cancelled")
        return 130
    except Exception as e:  # must never look like the command's own failure
        say(f"error: {type(e).__name__}: {e}")
        return 125


def entry() -> None:
    code = main()
    if os.name == "nt" and code >= 2**31:
        code -= 2**32  # the same 32 bits, in the form Python accepts
    try:
        sys.stdout.flush()
    except OSError:
        pass
    os._exit(code)  # threads may still wait on pipes held by background processes


if __name__ == "__main__":
    entry()
