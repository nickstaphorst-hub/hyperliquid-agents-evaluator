"""Hyperliquid agents evaluator: pure analysis core for the multi-agent report.

Everything in this module is deterministic and stdlib-only: parsing of the
agents-state JSON (snapshots pushed to the evaluator repo), comparison
metrics per trading agent, equity-history tracking and a Dutch Markdown
report. Network calls live in the workflow activities
(``agents_evaluator.py``); this module only transforms data, so it is fully
unit-testable without any network access.

The evaluator itself never trades and never calls a model: the report is a
deterministic computation, so the comparison between the trading agents stays
reproducible and free of hallucination.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

SEED_VERSION = 1
HISTORY_MAX_POINTS = 400  # equity-metingen per agent (dagen bij dagelijkse cadans)
CARRY_OPEN_KEYS = ("carry",)  # markering op open-rijen van funding-carry's
CARRY_CLOSE_MARKERS = ("genormaliseerd", "tegenwind")
RIJPING_MIN_TRADES = 30  # onder deze hoeveelheid gesloten trades: laten rijpen
LADDER_COMPARISON_TARGET = 5  # richtwaarde voor shadow-ladder-conclusies


# --------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------

def _fmt_num(value: float | int | None, digits: int = 2) -> str:
    if value is None:
        return "-"
    text = f"{float(value):,.{digits}f}"
    return text.replace(",", "X").replace(".", ",").replace("X", ".")


def _fmt_pct(value: float | int | None) -> str:
    if value is None:
        return "-"
    return f"{float(value):+.2f}%".replace(".", ",")


def _fmt_signed(value: float | int | None, digits: int = 2) -> str:
    if value is None:
        return "-"
    return ("+" if float(value) >= 0 else "") + _fmt_num(value, digits)


# --------------------------------------------------------------------------
# State parsing (agents-state.json, gepusht vanuit Vibe bij check-ins)
# --------------------------------------------------------------------------

def parse_state(payload: Any) -> dict[str, Any]:
    """Valideer en normaliseer de agents-state-payload; ValueError bij fouten."""
    if not isinstance(payload, dict):
        raise ValueError("state moet een JSON-object zijn")
    agents_raw = payload.get("agents")
    if not isinstance(agents_raw, list) or not agents_raw:
        raise ValueError("state['agents'] moet een niet-lege lijst zijn")
    agents: list[dict[str, Any]] = []
    for index, entry in enumerate(agents_raw):
        where = f"state['agents'][{index}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} moet een object zijn")
        name = str(entry.get("name") or "").strip()
        if not name:
            raise ValueError(f"{where}: 'name' ontbreekt")
        account = entry.get("account")
        if not isinstance(account, dict):
            raise ValueError(f"{where}: 'account' ontbreekt of is geen object")
        for field in ("balance", "realized_pnl", "fees_paid", "trades", "cycles"):
            if field not in account:
                raise ValueError(f"{where}.account: '{field}' ontbreekt")
        if not isinstance(account.get("trades"), list):
            raise ValueError(f"{where}.account['trades'] moet een lijst zijn")
        agents.append(
            {
                "name": name,
                "role": str(entry.get("role") or "")[:200],
                "execution_id": str(entry.get("execution_id") or "")[:120],
                "meta": entry.get("meta") if isinstance(entry.get("meta"), dict) else {},
                "account": account,
                "last_cycle": entry.get("last_cycle") if isinstance(entry.get("last_cycle"), dict) else {},
            }
        )
    return {
        "updated_at": str(payload.get("updated_at") or "")[:40],
        "agents": agents,
    }


# --------------------------------------------------------------------------
# Metrics per agent
# --------------------------------------------------------------------------

def _pair_carry_trades(trades: list[dict[str, Any]]) -> tuple[float, float, int]:
    """Funding-inkomsten, fees en count van gesloten carry-trades bepalen.

    Een carry-open (rij met ``carry: true``) markeert de positie; de eerstvolgende
    close op dezelfde coin hoort daarbij (de engine sluit nooit twee posities in
    dezelfde coin tegelijk).
    """
    income = 0.0
    fees = 0.0
    closed = 0
    carry_open: dict[str, bool] = {}
    for trade in trades:
        coin = str(trade.get("coin") or "").upper()
        action = str(trade.get("action") or "").lower()
        if action == "open":
            carry_open[coin] = bool(trade.get("carry"))
            if carry_open[coin]:
                fees += float(trade.get("fee") or 0.0)
            continue
        if action in ("close", "stop", "target", "liquidated",
                      "ladder-stop", "ladder-be-lock", "ladder-trailing-stop"):
            if carry_open.get(coin):
                income += float(trade.get("pnl") or 0.0)
                fees += float(trade.get("fee") or 0.0)
                closed += 1
            carry_open[coin] = False
    return income, fees, closed


def agent_metrics(entry: dict[str, Any]) -> dict[str, Any]:
    """Alle vergelijkingscijfers voor één agent, puur uit de snapshot."""
    account = entry["account"]
    trades = list(account.get("trades") or [])
    balance = float(account.get("balance") or 0.0)
    realized = float(account.get("realized_pnl") or 0.0)
    fees_paid = float(account.get("fees_paid") or 0.0)
    cycles = int(account.get("cycles") or 0)

    closes = [t for t in trades if t.get("pnl") is not None]
    wins = [t for t in closes if float(t["pnl"]) > 0]
    losses = [t for t in closes if float(t["pnl"]) < 0]
    opens = [t for t in trades if str(t.get("action") or "").lower() == "open"]

    def _avg(items: list[dict[str, Any]]) -> float | None:
        return sum(float(t["pnl"]) for t in items) / len(items) if items else None

    gross_win = sum(float(t["pnl"]) for t in wins)
    gross_loss = abs(sum(float(t["pnl"]) for t in losses))

    exit_reasons: dict[str, int] = {}
    for trade in closes:
        reason = str(trade.get("action") or "close").lower()
        exit_reasons[reason] = exit_reasons.get(reason, 0) + 1

    ladder_closes = sum(n for r, n in exit_reasons.items() if r.startswith("ladder-"))

    per_side: dict[str, dict[str, float]] = {}
    per_coin: dict[str, dict[str, float]] = {}
    for trade in closes:
        side = str(trade.get("side") or "?").lower()
        coin = str(trade.get("coin") or "?").upper()
        pnl = float(trade["pnl"])
        for bucket, key in ((per_side, side), (per_coin, coin)):
            cell = bucket.setdefault(key, {"trades": 0, "pnl": 0.0})
            cell["trades"] += 1
            cell["pnl"] += pnl

    shadow = account.get("shadow_b") if isinstance(account.get("shadow_b"), dict) else {}
    journal = shadow.get("journal") if isinstance(shadow.get("journal"), list) else []
    comparisons = [j for j in journal if isinstance(j, dict) and j.get("delta_r") is not None]

    funding_income, funding_fees, funding_closed = _pair_carry_trades(trades)

    meta = entry.get("meta") or {}
    cycle_seconds = float(meta.get("cycle_seconds") or 0)
    entries_per_week = None
    if cycles > 0 and cycle_seconds > 0:
        weeks = (cycles * cycle_seconds) / (7 * 24 * 3600)
        entries_per_week = len(opens) / weeks if weeks > 0 else None

    equity = entry.get("last_cycle", {}).get("equity")
    return {
        "name": entry["name"],
        "role": entry.get("role", ""),
        "equity": float(equity) if equity is not None else balance,
        "balance": balance,
        "realized_pnl": realized,
        "fees_paid": fees_paid,
        "netto_na_fees": realized - fees_paid,
        "cycles": cycles,
        "open_positions": len(account.get("positions") or {}),
        "opens": len(opens),
        "closed_trades": len(closes),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(closes) * 100.0, 1) if closes else None,
        "avg_win": _avg(wins),
        "avg_loss": _avg(losses),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "exit_reasons": exit_reasons,
        "ladder_closes": ladder_closes,
        "per_side": per_side,
        "per_coin": per_coin,
        "shadow_entries": len(journal),
        "shadow_comparisons": len(comparisons),
        "shadow_avg_real_r": (
            round(sum(float(j.get("real_r") or 0.0) for j in comparisons) / len(comparisons), 3)
            if comparisons else None
        ),
        "shadow_avg_delta_r": (
            round(sum(float(j.get("delta_r") or 0.0) for j in comparisons) / len(comparisons), 3)
            if comparisons else None
        ),
        "funding_income": funding_income,
        "funding_fees": funding_fees,
        "funding_closed": funding_closed,
        "entries_per_week": entries_per_week,
        "halted": bool(account.get("halted")),
    }


def evaluate(state: dict[str, Any]) -> dict[str, Any]:
    """Metrics per agent + netto-ranking over de hele portfolio."""
    metrics = [agent_metrics(entry) for entry in state["agents"]]
    ranked = sorted(metrics, key=lambda m: m["netto_na_fees"], reverse=True)
    return {"updated_at": state["updated_at"], "agents": metrics, "ranked": ranked}


# --------------------------------------------------------------------------
# Equity-geschiedenis van de evaluator zelf
# --------------------------------------------------------------------------

def new_state(now_iso: str) -> dict[str, Any]:
    """Verse evaluator-state (JSON-serialiseerbaar)."""
    return {"started_at": now_iso, "cycles": 0, "history": []}


def push_history_point(
    state: dict[str, Any],
    now_iso: str,
    equities: dict[str, float],
    max_points: int = HISTORY_MAX_POINTS,
) -> None:
    """Eén equity-meting per agent toevoegen (cap op max_points)."""
    history = state.setdefault("history", [])
    if history and history[-1].get("at") == now_iso:
        history[-1]["equities"] = dict(equities)
    else:
        history.append({"at": now_iso, "equities": {k: float(v) for k, v in equities.items()}})
    if len(history) > max_points:
        del history[:-max_points]


def state_from_seed(seed: dict[str, Any], now_iso: str) -> dict[str, Any]:
    """Evaluator-state terugbouwen uit een seed (continue-as-new/herstel)."""
    if not isinstance(seed, dict):
        raise ValueError("seed moet een JSON-object zijn")
    try:
        version = int(seed.get("version", SEED_VERSION))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"seed['version'] is geen getal: {exc}") from exc
    if version != SEED_VERSION:
        raise ValueError(f"onbekende seed-versie: {version} (verwacht {SEED_VERSION})")
    history_raw = seed.get("history", [])
    if not isinstance(history_raw, list):
        raise ValueError("seed['history'] moet een lijst zijn")
    history: list[dict[str, Any]] = []
    for index, raw in enumerate(history_raw):
        where = f"seed['history'][{index}]"
        if not isinstance(raw, dict) or not isinstance(raw.get("equities"), dict):
            raise ValueError(f"{where}: 'equities' ontbreekt of is geen object")
        history.append(
            {"at": str(raw.get("at") or "")[:40], "equities": {str(k): float(v) for k, v in raw["equities"].items()}}
        )
    try:
        cycles = int(seed.get("cycles", 0))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"seed['cycles'] is geen getal: {exc}") from exc
    return {"started_at": str(seed.get("started_at") or now_iso)[:40], "cycles": cycles, "history": history}


def seed_from_state(state: dict[str, Any]) -> dict[str, Any]:
    """Compacte snapshot van de evaluator-state (voor continue-as-new)."""
    return {
        "version": SEED_VERSION,
        "started_at": state.get("started_at"),
        "cycles": int(state.get("cycles") or 0),
        "history": [dict(point) for point in (state.get("history") or [])],
    }


# --------------------------------------------------------------------------
# Rapport
# --------------------------------------------------------------------------

def _equity_trend(history: list[dict[str, Any]], agent: str) -> str:
    points = [p for p in history if agent in (p.get("equities") or {})]
    if len(points) < 2:
        return "te weinig meetpunten"
    first = float(points[0]["equities"][agent])
    last = float(points[-1]["equities"][agent])
    change = ((last - first) / first * 100.0) if first > 0 else 0.0
    return (
        f"{_fmt_num(first)} -> {_fmt_num(last)} USD over {len(points)} meetpunten "
        f"({_fmt_pct(change)})"
    )


def _agent_detail_lines(m: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if m["role"]:
        lines.append(f"- Rol: {m['role']}")
    if m["closed_trades"]:
        reasons = ", ".join(f"{r} ({n})" for r, n in sorted(m["exit_reasons"].items()))
        lines.append(f"- Exit-redenen: {reasons}")
        sides = ", ".join(
            f"{side}: {cell['trades']} trades netto {_fmt_signed(cell['pnl'])}"
            for side, cell in sorted(m["per_side"].items())
        )
        if sides:
            lines.append(f"- Per richting: {sides}")
        coins = sorted(m["per_coin"].items(), key=lambda kv: kv[1]["pnl"])
        if coins:
            best, worst = coins[-1], coins[0]
            lines.append(
                f"- Beste coin: {best[0]} ({_fmt_signed(best[1]['pnl'])}); "
                f"slechtste: {worst[0]} ({_fmt_signed(worst[1]['pnl'])})"
            )
        lines.append(
            f"- Gemiddeld: winst {_fmt_signed(m['avg_win'])} / verlies {_fmt_signed(m['avg_loss'])}"
            + (f" / profit-factor {m['profit_factor']}" if m["profit_factor"] is not None else "")
        )
    else:
        lines.append("- Nog geen gesloten trades: agent bouwt (paper-)historie op.")
    # stijl-specifieke regels, alleen als de data er is
    if m["shadow_entries"]:
        if m["shadow_comparisons"] >= LADDER_COMPARISON_TARGET:
            lines.append(
                f"- Shadow-ladder: {m['shadow_comparisons']} volledige vergelijkingen, "
                f"gem. echte exit {m['shadow_avg_real_r']}R, gem. delta (ladder - echt) "
                f"{m['shadow_avg_delta_r']}R."
            )
        else:
            lines.append(
                f"- Shadow-ladder: {m['shadow_entries']} journaal-entries, nog "
                f"{max(0, LADDER_COMPARISON_TARGET - m['shadow_comparisons'])} volledige "
                f"vergelijkingen te gaan richtwaarde {LADDER_COMPARISON_TARGET}."
            )
    if m["ladder_closes"]:
        lines.append(f"- Live ladder-exits: {m['ladder_closes']} (ladder-stop/be-lock/trailing).")
    if m["funding_closed"] or m["funding_income"]:
        lines.append(
            f"- Funding-harvest: {m['funding_closed']} gesloten carries, inkomsten "
            f"{_fmt_signed(m['funding_income'])} USD tegen {_fmt_num(m['funding_fees'])} USD fees."
        )
    if m["entries_per_week"] is not None:
        lines.append(
            f"- Selectiviteit: {m['opens']} entries op {m['cycles']} cycli "
            f"(~{m['entries_per_week']:.1f} per week)."
        )
    if m["halted"]:
        lines.append("- ⚠️ Entries zijn momenteel geblokkeerd (halt).")
    return lines


def render_eval_report(
    now_iso: str,
    evaluation: dict[str, Any],
    history: list[dict[str, Any]],
    cycle: int,
) -> str:
    """Nederlands Markdown-vergelijkingsrapport van alle agents."""
    agents = evaluation["agents"]
    ranked = evaluation["ranked"]
    lines: list[str] = []
    lines.append("# Hyperliquid Agents Evaluator - vergelijkingsrapport")
    lines.append("")
    lines.append(f"**Tijd:** {now_iso} | **Cyclus:** {cycle} | **Snapshot-bron:** {evaluation['updated_at'] or '-'}")
    lines.append("")
    lines.append("## Portfolio")
    lines.append("")
    lines.append("| Agent | Equity | Netto na fees | Realized | Fees | Trades | Win-rate |")
    lines.append("|---|---|---|---|---|---|---|")
    for m in agents:
        lines.append(
            f"| {m['name']} | {_fmt_num(m['equity'])} | {_fmt_signed(m['netto_na_fees'])} "
            f"| {_fmt_signed(m['realized_pnl'])} | {_fmt_num(m['fees_paid'])} "
            f"| {m['closed_trades']} | {m['win_rate'] if m['win_rate'] is not None else '-'}% |"
        )
    lines.append("")
    lines.append("## Per agent")
    lines.append("")
    for m in agents:
        lines.append(f"### {m['name']}")
        lines.append("")
        lines.extend(_agent_detail_lines(m))
        lines.append(f"- Equity-trend: {_equity_trend(history, m['name'])}")
        lines.append("")
    lines.append("## Ranking (netto na fees)")
    lines.append("")
    for rank, m in enumerate(ranked, start=1):
        lines.append(f"{rank}. **{m['name']}**: {_fmt_signed(m['netto_na_fees'])} USD")
    lines.append("")
    lines.append("## Advies")
    lines.append("")
    onrijp = [m for m in agents if m["closed_trades"] < RIJPING_MIN_TRADES]
    if onrijp:
        namen = ", ".join(f"{m['name']} ({m['closed_trades']})" for m in onrijp)
        lines.append(
            f"- Rijpingsfase: {namen} heeft nog minder dan {RIJPING_MIN_TRADES} gesloten "
            "trades. Laat de data rijpen; harde conclusies pas vanaf ~30 trades per agent."
        )
    if ranked:
        beste = ranked[0]
        if beste["netto_na_fees"] > 0:
            lines.append(
                f"- Best presterend op dit moment: **{beste['name']}** met netto "
                f"{_fmt_signed(beste['netto_na_fees'])} USD na fees."
            )
        else:
            lines.append(
                "- Nog geen agent is netto positief na fees; dit is normaleren in een "
                "rijpingsfase en geen reden om bij te sturen."
            )
    lines.append(
        "- Dit rapport is volledig deterministisch: geen model, geen advies-interpretatie; "
        "alleen de cijfers uit de snapshots."
    )
    lines.append("")
    lines.append("---")
    lines.append(
        "*Vergelijking van paper-agents op basis van snapshot-data. Geen financieel advies.*"
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Scheduling (identiek aan de trading-agents: vaste muurklokslots)
# --------------------------------------------------------------------------

def next_cycle_delay_seconds(
    now_iso: str, cycle_minute: int = 5, cycle_seconds: int = 86_400
) -> float:
    """Seconds to sleep until the next wall-clock slot at ``cycle_minute``.

    With ``cycle_seconds`` a whole multiple of an hour, slots repeat every
    ``cycle_seconds``: hourly (:05 each hour), every 4 hours (00:05, 04:05,
    ...) or daily (00:05 UTC). A cycle that ends less than a minute before
    the next slot waits for the following slot to avoid a tight loop.
    """
    try:
        now = datetime.fromisoformat(now_iso)
    except (TypeError, ValueError):
        return float(cycle_seconds or 3600)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    minute = max(0, min(59, int(cycle_minute)))
    step_seconds = int(cycle_seconds) if cycle_seconds and cycle_seconds > 0 else 3600
    step_hours = max(1, step_seconds // 3600) if step_seconds % 3600 == 0 else 1
    slot = now.replace(minute=minute, second=0, microsecond=0)
    for _ in range(step_hours + 2):
        if slot > now and slot.hour % step_hours == 0:
            break
        slot += timedelta(hours=1)
    delay = (slot - now).total_seconds()
    if delay < 60:
        slot += timedelta(hours=step_hours)
        delay = (slot - now).total_seconds()
    return delay
