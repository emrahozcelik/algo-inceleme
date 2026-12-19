# Breakout Quality MTF Refactor TODO

## Inventory

- `backtest.py` currently owns backtest timeframe selection, data fetch, signal queueing, trade simulation, and reporting.
- `SMCAnalyzer` detects MSS/BOS events and builds momentum signals through `_create_momentum_signal`.
- OB runtime code is spread across `SMCAnalyzer`, `main.py`, `backtest.py`, and `stats_tracker.py`.
- Active strategy direction is MSS/BOS breakout validation. OB entry logic must stay outside the active runtime path.

## Implementation Order

1. [x] Remove the 4H backtest lock and add canonical multi-timeframe config.
2. [x] Disable active OB entry generation and lifecycle hooks before deleting OB schema/imports.
3. [x] Add `BreakoutValidator` as the scoring layer between MSS/BOS detection and final signal approval.
4. [x] Add pending confirmation for non-immediate breakout grades without lookahead.
5. [x] Add reclaim exit metadata and report columns after signal contract stabilizes.

## Safety Notes

- Keep live execution disabled by default with `TRADE_EXECUTION_ENABLED=false` and `ALLOW_LIVE_TRADING=false`.
- Do not add strategy decisions to `TradeExecutor`; it should execute already-approved signals.
- Preserve analyzer responsibility: detect structure events and expose event metadata.
- Prefer source fixes over downstream workarounds when a module receives incomplete data.

## Remaining After Refactor

- Run backtest and paper-trade validation on the new MSS/BOS breakout path.
- Tune `BREAKOUT_*` thresholds from grade funnel output instead of changing entry logic first.
- Decide after validation whether multi-timeframe reports should stay as one report per timeframe or add a combined sweep summary.
- Add automated tests only after backtest/paper behavior is accepted.
