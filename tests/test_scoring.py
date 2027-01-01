import pytest

from smart_run.metrics import Gpu, Metrics
from smart_run.scoring import choose, decision_line, score_host


def m(busy=0.0, **kw):
    """Metrics whose score is exactly `busy` with the default weights."""
    return Metrics(True, "glances", **{"cores": 10, "load1": busy * 10, "cpu_percent": None,
                                       "mem_total": 1000, "mem_available": 1000 * (1 - busy), **kw})


def pick(cfg, metrics, gpu=False, needs=(), shell="bash", excluded=None):
    return choose(cfg, metrics, gpu=gpu, needs=needs, shell=shell, excluded=excluded or {})


def test_formula(config):
    cfg = config()
    got = score_host(cfg, cfg.local, m(load1=5.0, mem_available=250), gpu=False)
    assert got == pytest.approx(0.6 * 0.5 + 0.4 * 0.75, abs=1e-9)


def test_clamps(config):
    cfg = config()
    assert score_host(cfg, cfg.local, m(load1=99.0, mem_available=0), gpu=False) == pytest.approx(1.0)
    assert score_host(cfg, cfg.local, m(load1=-1.0, mem_available=5000), gpu=False) == 0


def test_windows_uses_percent_and_others_fall_back_to_it(config):
    win = config(local={"os": "windows"})
    assert score_host(win, win.local, m(load1=0.0, cpu_percent=50.0), gpu=False) == pytest.approx(0.3)
    cfg = config()
    assert score_host(cfg, cfg.local, m(load1=None, cpu_percent=50.0), gpu=False) == pytest.approx(0.3)


def test_margin(config):
    cfg = config(top={"margin": 0.25}, a={})
    assert pick(cfg, {"local": m(0.5), "a": m(0.25)}).alias == "local"  # exactly the margin stays
    assert pick(cfg, {"local": m(0.5), "a": m(0.24)}).alias == "a"


def test_lowest_remote_wins_and_ties_go_to_config_order(config):
    cfg = config(a={}, b={}, c={})
    assert pick(cfg, {"local": m(0.9), "a": m(0.3), "b": m(0.1), "c": m(0.2)}).alias == "b"
    assert pick(cfg, {"local": m(0.9), "a": m(0.3), "b": m(0.1), "c": m(0.1)}).alias == "b"


@pytest.mark.parametrize("host, metrics, options, word", [
    ({}, Metrics(False, "ssh_fallback", error="timed out"), {}, "timed out"),
    ({}, m(), {"needs": ["docker"]}, "docker"),
    ({}, m(), {"shell": "zsh"}, "zsh"),
    ({}, m(), {"gpu": True}, "no GPU"),
    ({}, m(gpus=(Gpu("x", 8000, 100, 0.99, 0.0),)), {"gpu": True}, "100 MB"),
    ({}, m(gpus=(Gpu("x", None, None, 0.1, 0.0),)), {"gpu": True}, "cannot read"),
    ({}, m(), {"excluded": {"a": "busy"}}, "busy"),
])
def test_exclusion_reasons(config, host, metrics, options, word):
    tags = {"tags": ["docker"], "shells": {"bash": "b", "zsh": "z"}}
    gpu = (Gpu("big", 8000, 8000, 0.0, 0.0),)
    decision = pick(config(local=tags, a=host), {"local": m(0.9, gpus=gpu), "a": metrics}, **options)
    assert decision.alias == "local"
    assert word in decision.reasons["a"]


def test_gpu_score_uses_the_freest_card(config):
    cfg = config()
    cards = (Gpu("full", 8000, 3000, 0.625, 1.0), Gpu("free", 8000, 6000, 0.25, 0.5))
    assert score_host(cfg, cfg.local, m(0.2, gpus=cards), gpu=True) == pytest.approx(0.5 * 0.2 + 0.5 * 0.375)
    unknown = (Gpu("free", 8000, 6000, 0.25, None),)
    assert score_host(cfg, cfg.local, m(0.2, gpus=unknown), gpu=True) == pytest.approx(0.5 * 0.2 + 0.5 * 0.25)


def test_ineligible_local_sends_work_to_a_busy_remote(config):
    cfg = config(a={"tags": ["docker"]})
    assert pick(cfg, {"local": m(0.0), "a": m(0.9)}, needs=["docker"]).alias == "a"


def test_unreadable_local_stays_local_with_a_warning(config):
    decision = pick(config(a={}), {"local": Metrics(False, "local_probe", error="boom"), "a": m(0.0)})
    assert decision.alias == "local" and "boom" in decision.warnings[0]


def test_nobody_eligible(config):
    decision = pick(config(a={}), {"local": m(), "a": m()}, needs=["tpu"])
    assert decision.alias is None and set(decision.reasons) == {"local", "a"}


def test_decision_line(config):
    cfg = config(desktop={}, old={})
    down = Metrics(False, "ssh_fallback", error="x")
    line = decision_line(cfg, pick(cfg, {"local": m(0.42), "desktop": m(0.18), "old": down}))
    assert line == "local=0.42 desktop=0.18 old=n/a -> REMOTE (desktop)"
    assert decision_line(cfg, pick(cfg, {"local": m(0.1), "desktop": m(0.18), "old": down})).endswith("-> LOCAL")
