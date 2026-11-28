"""Hyperliquid agents evaluator: a durable, stateful comparison workflow.

Runs as a single long-lived execution on a managed deployment. Every cycle
(default: daily at 00:05 UTC) it fetches the agents-state snapshot (a public
JSON file in this repository, pushed from Vibe at check-ins), computes
deterministic comparison metrics for all trading agents (equity, netto after
fees, win-rate, ladder/shadow stats, funding harvest, selectivity), tracks
equity history over time and renders a Dutch Markdown report.

No trades, no model call: the report is a pure computation, so it stays
reproducible and effectively free. State lives on the workflow class and is
exposed via the ``get_last_report``/``get_state`` queries.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import mistralai.workflows as workflows
from pydantic import BaseModel, Field

from worker.workflows import eval_analysis

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}

# Feature-detection: oudere SDK's kennen continue-as-new nog niet.
_HAS_CONTINUE_AS_NEW = hasattr(workflows.workflow, "continue_as_new") and hasattr(
    workflows.workflow, "should_continue_as_new"
)

DEFAULT_STATE_URL = (
    "https://raw.githubusercontent.com/nickstaphorst-hub/"
    "hyperliquid-agents-evaluator/main/data/agents-state.json"
)


class EvaluatorInput(BaseModel):
    """Configuration for the evaluator run."""

    state_url: str = Field(
        default=DEFAULT_STATE_URL,
        description="Publieke raw-URL van data/agents-state.json in deze repo.",
    )
    report_language: str = "nl"
    cycle_seconds: int = Field(default=86_400, ge=300, le=86_400)  # dagelijks
    align_to_hour: bool = True
    cycle_minute: int = Field(default=5, ge=0, le=59)
    history_max_points: int = Field(default=400, ge=10, le=5000)
    seed: dict | None = Field(
        default=None,
        description=(
            "Optionele state-import (evaluator-history + cyclosteller) bij "
            "herstel of continue-as-new; strikt gevalideerd door "
            "eval_analysis.state_from_seed."
        ),
    )


@workflows.activity()
async def now_utc() -> str:
    """Wall clock, only ever read in an activity (the workflow body stays deterministic)."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


@workflows.activity()
async def fetch_state(state_url: str) -> dict:
    """Fetch the agents-state snapshot (public raw URL, no credentials)."""
    import httpx

    last_error = "no attempt made"
    async with httpx.AsyncClient(
        timeout=30.0, headers={"User-Agent": "hyperliquid-agents-evaluator/1.0"}
    ) as client:
        for attempt in range(4):
            try:
                resp = await client.get(state_url)
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(1.5 * (2**attempt))
                continue
            if resp.status_code == 200:
                return resp.json()
            last_error = f"HTTP {resp.status_code}"
            if resp.status_code in _RETRYABLE_STATUS:
                await asyncio.sleep(1.5 * (2**attempt))
                continue
            break
    raise RuntimeError(f"agents-state fetch failed ({state_url}): {last_error}")


@workflows.workflow.define(
    name="hyperliquid-agents-evaluator",
    workflow_display_name="Hyperliquid Agents Evaluator",
    # Lange loop: een jaar opt-in, met continue-as-new zodat de equity-
    # geschiedenis de history-cap overleeft.
    execution_timeout=timedelta(days=365),
    workflow_description=(
        "Vergelijkt Nicks Hyperliquid paper-trading-agents (v1 uurlijks, "
        "v2 15-min ladder, v3 swing, v4 funding) op basis van snapshot-data "
        "uit deze repo: equity, netto na fees, win-rate, gemiddelde winst/"
        "verlies, fee-drain, shadow-ladder- en live-ladder-exits, funding-"
        "opbrengst en setup-selectiviteit. Dagelijkse cyclus, volledig "
        "deterministisch (geen model), bouwt zelf een equity-trend op en "
        "vat samen richting de beslissing welke agent live gaat. Doet "
        "zelf nooit trades. Geen financieel advies."
    ),
)
class AgentsEvaluator:
    def __init__(self):
        self.state: dict | None = None
        self.last_report: dict | None = None
        self.started_at: str | None = None
        self.last_error: str | None = None

    @workflows.workflow.query(name="get_last_report")
    def get_last_report(self) -> dict | None:
        """Laatste vergelijkingsrapport (summary + Markdown)."""
        return self.last_report

    @workflows.workflow.query(name="get_state")
    def get_state(self) -> dict | None:
        """Evaluator-state: cyclosteller + equity-geschiedenis."""
        return self.state

    @workflows.workflow.update(name="reset_state")
    def reset_state(self) -> dict:
        """Reset de evaluator-history (cyclosteller en punten gaan naar nul)."""
        self.state = {"started_at": self.started_at, "cycles": 0, "history": []}
        self.last_report = None
        return {"ok": True, "state": self.state}

    async def _run_cycle(self, inp: EvaluatorInput) -> None:
        now = await now_utc()
        self.state["cycles"] += 1
        payload = await fetch_state(inp.state_url)
        state = eval_analysis.parse_state(payload)
        evaluation = eval_analysis.evaluate(state)
        equities = {m["name"]: m["equity"] for m in evaluation["agents"]}
        eval_analysis.push_history_point(
            self.state, now, equities, max_points=inp.history_max_points
        )
        report_markdown = eval_analysis.render_eval_report(
            now, evaluation, self.state["history"], self.state["cycles"]
        )
        self.last_report = {
            "cycle": self.state["cycles"],
            "at": now,
            "snapshot_updated_at": evaluation["updated_at"],
            "agents": evaluation["agents"],
            "ranking": [m["name"] for m in evaluation["ranked"]],
            "report_markdown": report_markdown,
        }
        self.last_error = None

    async def _sleep_to_next_cycle(self, input: EvaluatorInput) -> None:
        now = await now_utc()
        if input.align_to_hour:
            target_delay = eval_analysis.next_cycle_delay_seconds(
                now, input.cycle_minute, input.cycle_seconds
            )
        else:
            target_delay = float(input.cycle_seconds)
        await workflows.workflow.sleep(max(1, int(target_delay)))

    @workflows.workflow.entrypoint
    async def run(self, input: EvaluatorInput) -> None:
        if input.report_language != "nl":
            raise ValueError("Dit rapport is Nederlands; report_language moet 'nl' zijn.")
        now = await now_utc()
        self.started_at = now
        if input.seed:
            self.state = eval_analysis.state_from_seed(input.seed, now)
        else:
            self.state = eval_analysis.new_state(now)
        self.last_report = None
        self.last_error = None

        # De evaluator sterft niet: een falende cyclus (repo onbereikbaar,
        # kapotte snapshot) wordt genoteerd en morgen opnieuw geprobeerd.
        while True:
            try:
                await self._run_cycle(input)
            except Exception as exc:  # noqa: BLE001 - the loop must survive
                self.last_error = f"{type(exc).__name__}: {exc}"

            if (
                _HAS_CONTINUE_AS_NEW
                and workflows.workflow.should_continue_as_new()
            ):
                workflows.workflow.continue_as_new(
                    input.model_copy(
                        update={"seed": eval_analysis.seed_from_state(self.state)}
                    )
                )
                return

            await self._sleep_to_next_cycle(input)
