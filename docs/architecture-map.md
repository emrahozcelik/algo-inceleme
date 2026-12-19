# Mimari Harita - Automaton_Algo

Bu harita aktif trade karar akışını, backtest yolunu ve modül sahiplik sınırlarını gösterir.

## Aktif Karar Akışı

```text
DataLoader
  -> SMCAnalyzer
  -> signal_mapper / FinalSignalModel
  -> SignalGate
  -> TradePlanner
  -> LiveExecutionGuard
  -> TradeExecutor
  -> BybitClient
  -> StatsTracker / AlertManager
```

## Paper / Live Path

```text
main.py
  -> config_provider.build_*_config(context="live")
  -> DataLoader
  -> SMCAnalyzer
  -> SignalGate
  -> TradeExecutor.execute_signal(signal)
```

Paper mode:

```text
TradeExecutor
  -> record_signal
  -> StatsTracker active signal tracking
  -> optional Telegram paper notifications
```

Live mode:

```text
TradeExecutor
  -> SignalGate.can_open_new_trade
  -> StatsTracker.record_signal
  -> TradePlanner.build_entry_order_plan
       -> price provider
       -> stop provider
       -> RiskService.calculate_entry_sizing
       -> BybitClient round_price / round_qty
       -> OrderPlan
  -> LiveExecutionGuard.validate_entry_order(OrderPlan, ExecutionPreflightContext)
       -> execution config checks
       -> symbol whitelist
       -> SL distance policy
       -> notional cap
       -> max concurrent final check
       -> current exposure final check
       -> fail-closed reconciliation state
  -> set_leverage
  -> BybitClient.place_limit_order / place_market_order
  -> StatsTracker order lifecycle updates
  -> CopyTradeManager follower copy preflight
```

## Backtest Path

```text
backtest.py / FTSHybridBacktester
  -> build_trading_config(context="backtest")
  -> SMCAnalyzer
  -> BacktestExecutionAdapter
       -> TradePlanner.build_entry_order_plan
       -> RiskService.calculate_entry_sizing
       -> OrderPlan
  -> BacktestTradeSimulator
       -> fill / timeout / forced close shaping
       -> result row shaping
  -> BacktestPnlService
  -> BacktestRService
  -> BacktestMetricsBuilder
  -> report/log output
```

Backtest is allowed to simulate:

- Fill behavior
- Fees
- Slippage
- Timeout
- Exit/outcome path
- Reporting and analytics

Backtest must not own:

- Entry sizing policy
- Notional cap policy
- Entry order contract shape
- Risk USD calculation

Those belong to `RiskService`, `TradePlanner`, and `OrderPlan`.

## Ownership Boundaries

| Owner | Owns | Must Not Own |
|---|---|---|
| `SMCAnalyzer` | Analyzer data and strategy signal candidates | Order sizing, exchange execution, live account state |
| `signal_mapper` | Analyzer output to `FinalSignalModel` mapping | Risk sizing or guard decisions |
| `SignalGate` | Duplicate, cooldown, max-concurrent reservation gate | Exchange order planning |
| `RiskService` | Entry risk USD, raw qty, capped qty, notional cap sizing | Exchange API calls |
| `TradePlanner` | Final `OrderPlan` construction from signal + config + exchange rules | Sending orders or mutating exchange state |
| `LiveExecutionGuard` | Final preflight acceptance/rejection | Planning prices or quantities |
| `TradeExecutor` | Orchestration and approved plan execution | Manual risk/qty/notional math |
| `ExchangeStateReconciler` | Exchange/tracker reconciliation and fail-closed unsafe state | Signal generation or order sizing |
| `StatsTracker` | Tracked signal lifecycle, events, persisted state | Analyzer decisions |
| `BacktestExecutionAdapter` | Backtest bridge into `TradePlanner` contract | Independent sizing formulas |
| `BacktestTradeSimulator` | Simulation result shaping and non-execution state payloads | Live exchange execution |
| `BacktestPnlService` | Backtest fee and PnL math | Entry sizing |
| `BacktestRService` | Fee-independent R multiple math | Fee/PnL math |
| `BacktestMetricsBuilder` | High-level report summary metrics | Trade decisions |

## Reconciliation Fail-Closed Policy

Live execution is unsafe when reconciliation sees account state that the bot cannot safely own.

Fail-closed sources:

- Exchange positions cannot be fetched during reconciliation.
- External exchange position exists while `ADOPT_EXTERNAL_POSITIONS=false`.
- Bot entry order is orphaned and `CANCEL_ORPHAN_ENTRY_ORDERS=false`.
- Bot entry order orphan cleanup fails.

When unsafe, `StatsTracker.live_execution_unsafe=True` and reasons are passed into `ExecutionPreflightContext`.
`LiveExecutionGuard` rejects new live entry orders until the unsafe state is handled.

## Copy Trade Path

```text
TradeExecutor master order success
  -> CopyTradeManager.copy_limit_order / copy_market_order
  -> follower OrderPlan
  -> LiveExecutionGuard follower preflight
  -> follower margin/leverage setup
  -> follower BybitClient order placement
```

Follower entry copy orders are guarded before follower margin/leverage changes and before order placement.
Reduce-only market copy orders are close operations and are not treated as entry preflight.

## kNN / Market Architecture Isolation

`market_architecture.py`, `knn.txt`, and related docs/tests are inactive research scaffolding.

Current status:

- Not connected to live trade decisions.
- Not connected to paper trade decisions.
- Not connected to backtest entry/exit/sizing decisions.
- May be used only as future report-only/backtest-only metadata after explicit approval.

This layer must not become a filter or decision input without a separate parity/test phase.

## Config And Data Contracts

Runtime config is loaded through `config_provider`.

Core execution contracts:

- `RiskSizingResult`
- `OrderPlan`
- `ExecutionPreflightContext`
- `GuardDecision`
- `RetryDecision`

These contracts are intentionally small and exchange-independent where possible.

## Verification Policy

Per project instructions, the agent performs syntax validation only:

```bash
python3 -m py_compile <touched-files>
```

Full unit/integration tests are left to the user.
