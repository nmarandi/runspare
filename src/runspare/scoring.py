"""Pick a host. Pure functions: the same metrics always give the same answer."""

from dataclasses import dataclass, field

from .config import Config, Host
from .metrics import Gpu, Metrics


@dataclass
class Decision:
    alias: str | None
    scores: dict[str, float] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _clamp(x: float) -> float:
    return min(max(x, 0.0), 1.0)


def _freest(gpus) -> Gpu | None:
    known = [g for g in gpus if g.free_mb is not None]
    return max(known, key=lambda g: g.free_mb) if known else None


def cpu_busy(host: Host, m: Metrics) -> float:
    use_percent = m.load1 is None or (host.os == "windows" and m.cpu_percent is not None)
    return _clamp(m.cpu_percent / 100 if use_percent else m.load1 / m.cores)


def cpu_now(host: Host, m: Metrics) -> float:
    """Without the delay of load1, which is the average of the last minute."""
    return cpu_busy(host, m) if m.cpu_percent is None else _clamp(m.cpu_percent / 100)


def too_busy(cfg: Config, host: Host, m: Metrics) -> str | None:
    if m.online:
        cpu, memory = cpu_now(host, m), _clamp(1 - m.mem_available / m.mem_total)
        if cpu * 100 > cfg.busy_cpu_percent:
            return f"processor {cpu:.0%} busy"
        if memory * 100 > cfg.busy_memory_percent:
            return f"memory {memory:.0%} in use"
    return None


def score_host(cfg: Config, host: Host, m: Metrics, gpu: bool) -> float:
    score = cfg.cpu_weight * cpu_busy(host, m) + cfg.mem_weight * _clamp(1 - m.mem_available / m.mem_total)
    card = _freest(m.gpus) if gpu else None
    if card:
        known = [x for x in (card.used, card.util) if x is not None]
        score = 0.5 * score + 0.5 * sum(known) / len(known) if known else score
    return score


def why_not(cfg: Config, host: Host, m: Metrics, *, gpu: bool, needs, shell: str) -> str | None:
    """The reason this host cannot take the command, leaving out whether it is online."""
    missing = [t for t in needs if t not in host.tags]
    if missing:
        return f"missing tag {', '.join(missing)}"
    if shell not in host.shells:
        return f"no {shell} shell configured"
    if gpu and m.online:
        if not m.gpus:
            return "no GPU found"
        card = _freest(m.gpus)
        if card is None:
            return "cannot read free GPU memory"
        if card.free_mb < cfg.min_free_vram_mb:
            return f"only {card.free_mb:.0f} MB of GPU memory free, {cfg.min_free_vram_mb:.0f} needed"
    return None


def choose(cfg: Config, metrics: dict[str, Metrics], *, gpu: bool, needs, shell: str, excluded: dict[str, str]) -> Decision:
    decision = Decision(None)
    remotes = []
    local_ok = False
    for host in cfg.hosts:
        m = metrics[host.alias]
        reason = excluded.get(host.alias) or why_not(cfg, host, m, gpu=gpu, needs=needs, shell=shell)
        if m.online:
            decision.scores[host.alias] = score_host(cfg, host, m, gpu)
        elif not reason and (gpu or not host.local):
            reason = f"offline: {m.error}"
        if reason:
            decision.reasons[host.alias] = reason
        elif host.local:
            local_ok = True
        else:
            remotes.append(host.alias)
    local = cfg.local.alias
    best = min(remotes, key=decision.scores.get, default=None)  # min keeps config order on ties
    if not local_ok:
        decision.alias = best
    elif local not in decision.scores:
        decision.alias = local
        decision.warnings.append(f"cannot read this machine's load, so staying local: {metrics[local].error}")
    elif best is not None and decision.scores[best] < decision.scores[local] - cfg.margin:
        decision.alias = best
    else:
        decision.alias = local
    return decision


def decision_line(cfg: Config, decision: Decision) -> str:
    scores = " ".join(f"{h.alias}={decision.scores[h.alias]:.2f}" if h.alias in decision.scores else f"{h.alias}=n/a"
                      for h in cfg.hosts)
    if decision.alias is None:
        return f"{scores} -> NO HOST"
    return f"{scores} -> " + ("LOCAL" if decision.alias == cfg.local.alias else f"REMOTE ({decision.alias})")
