# Hyperliquid Agents Evaluator

Vergelijkt Nicks vier Hyperliquid **paper-trading-agents** op één dagelijks rapport:
v1 (uurlijkse directionele baseline), v2 (15-min trailing-ladder), v3 (4-uurs swing)
en v4 (4-uurs funding-harvest). Gebouwd als stateful
[Mistral Workflow](https://docs.mistral.ai) die zelf **nooit handelt**.

> ⚠️ **Alleen vergelijken, nooit traden.** Geen orders, geen exchange-credentials,
> geen financieel advies. Doel: de data laten rijpen en straks de beslissing
> onderbouwen welke agent (of geen) live gaat.

## Wat de evaluator doet

Elke cyclus (standaard **dagelijks om 00:05 UTC**):

1. **Snapshot ophalen**: `data/agents-state.json` uit deze repo (publieke raw-URL,
   ververst vanuit Vibe bij elke check-in): per agent de volledige `get_account`-
   state plus het laatste cycluscijfer (equity, cycle).
2. **Deterministisch rekenen** (geen model-aanroep, dus vrijwel gratis en
   reproduceerbaar):
   - Portfolio-tabel: equity, netto na fees, realized, fees, trades, win-rate.
   - Per agent: exit-redenen, resultaat per richting en per coin, gemiddelde
     winst/verlies, profit-factor.
   - v1-specifiek: **shadow-exitladder** (journaal-entries, volledige
     vergelijkingen, gem. echte-exit-R en ladder-delta), richtwaarde 5-10
     vergelijkingen.
   - v2-specifiek: **live ladder-exits** (ladder-stop / be-lock / trailing).
   - v3-specifiek: **setup-selectiviteit** (entries per week op basis van
     cycli en cadans).
   - v4-specifiek: **funding-harvest** (gesloten carries, funding-inkomsten
     tegen fees).
   - **Equity-trend**: de evaluator bouwt zelf een geschiedenis op (max 400
     meetpunten) en toont per agent de curve sinds de start.
   - **Ranking netto na fees** + rijpings-advies: onder ~30 gesloten trades
     per agent geldt "laten rijpen".
3. **Rapport**: Nederlands Markdown, op te vragen via de `get_last_report`-query.

## Structuur

```
apps/worker/src/worker/workflows/
├── eval_analysis.py      # pure core: state-parsing, metrics, historie, rapport, slots
└── agents_evaluator.py   # stateful workflow: fetch-activity, dagelijkse loop, queries
apps/worker/tests/
└── test_eval_analysis.py # stdlib-only unittests
data/
└── agents-state.json     # snapshots van v1-v4 (vers geüpdatet vanuit Vibe)
```

Queries op de draaiende evaluator: `get_last_report` (laatste
vergelijkingsrapport) en `get_state` (cyclosteller + equity-geschiedenis).
Update: `reset_state`.

## Snapshot-formaat

```json
{
  "updated_at": "2026-11-28T08:00:00Z",
  "agents": [
    {
      "name": "v1-uurlijks",
      "role": "uurlijkse directionele baseline",
      "execution_id": "...",
      "meta": {"cycle_seconds": 3600},
      "account": {"balance": 991.22, "realized_pnl": -0.36, "fees_paid": 8.42,
                  "trades": [], "cycles": 283, "positions": {}, "shadow_b": {}},
      "last_cycle": {"cycle": 283, "equity": 991.22}
    }
  ]
}
```

Validatie is strikt (`eval_analysis.parse_state`): een kapotte of lege snapshot
laat de cyclus netjes falen zonder de loop te breken; de volgende cyclus probeert
opnieuw.

## Lokaal testen

```bash
cd apps/worker/tests
python3 -m unittest test_eval_analysis.py   # geen netwerk nodig
```

## Inputs (executie)

`state_url` (raw-URL van de snapshot), `cycle_seconds` (86400, dagelijks),
`align_to_hour`/`cycle_minute` (00:05 UTC), `history_max_points` (400),
`report_language` ("nl"), optioneel `seed` (herstel van de equity-geschiedenis).

## Deployment

Managed deployment vanaf `main` met `deploy/docker/Dockerfile.worker`
(build-directory `.`), daarna één keer starten via `execute_workflow`; de loop
draait daarna dagelijks vanzelf door. Continue-as-new neemt de equity-geschiedenis
mee als seed, zodat de trend de history-cap overleeft.
