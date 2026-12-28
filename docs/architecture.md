# Architecture

Last updated: 2026-12-28

## Product Boundary

`stocks-tool` is a paper-first trading workbench for U.S. equities and options. It is not a live autonomous trading agent.

The current product loop is:

1. Load account, order, execution, journal, event, and strategy state.
2. Evaluate deterministic strategy checks for paper workflows.
3. Let the user approve or explicitly arm narrowly scoped automation.
4. Submit only guarded broker orders through the Longbridge adapter.
5. Reconcile broker state back into local orders, executions, strategy records, and operator-facing warnings.

DeepSeek/advisor output is read-only strategy input. It can record local proposals and reviews, but it must not submit broker orders or bypass deterministic checks.

## Runtime Shape

The application is a modular monolith:

```text
Dashboard (/)
  -> FastAPI routers
    -> application services
      -> domain models and lifecycle invariants
      -> repositories
      -> Longbridge / DeepSeek / market-event adapters
        -> PostgreSQL
        -> external providers

In-process scheduler
  -> nonblocking account/order sync dispatch
  -> bull put monitor, scan, review
  -> covered-call lifecycle reconciliation
  -> zero-DTE scan
  -> market-event import
```

Swagger remains at `/docs`. The dashboard remains at `/`.

## Bounded Contexts

| Context | Responsibility | Main Code |
| --- | --- | --- |
| Accounts | broker accounts, account snapshots, positions | `api/routes/account_snapshots.py`, `api/routes/broker_accounts.py`, Longbridge account sync |
| Orders | order intents, broker submission, refresh, replace, cancel | `api/routes/orders.py`, `application/services/orders.py` |
| Executions | broker fills and execution summaries | `api/routes/executions.py`, `application/services/execution.py` |
| Journals | user and system trade notes | `api/routes/journals.py`, `application/services/journal.py` |
| Market Events | earnings, macro events, provider imports | `api/routes/market_events.py`, market-event services |
| Strategy Runtime | shared controls, scheduler state, lifecycle checks | `application/services/reconciliation.py`, strategy services |
| Bull Put | candidate scan, paper entry, monitor, close, review, pre-open board | `application/services/bull_put_strategy.py` |
| Covered Call | preview, proposal, approval, open, monitor, roll, close | `application/services/covered_call_strategy.py` |
| Zero-DTE Lottery | same-day long-option preview and hard execution lock | `application/services/zero_dte_lottery_strategy.py` |
| Advisor | DeepSeek dry-run, advisor context, audit, local intake | `application/services/strategy_experiments.py`, `strategy_advisor_intake.py` |
| Broker Profile | broker capability, credential, and paper guard read model | `adapters/brokers/longbridge.py`, `api/routes/brokers.py` |
| Operator Audit | cross-module explanation events and unattended posture | `application/services/operator_status.py`, `/ops/*` |
| Research Workspace | deduplicated symbol/read-model context, progressive technicals, chart history | `application/services/research_workspace.py`, `api/routes/research.py` |
| Watchlists | persisted list/default/item-note management for research context | `api/routes/watchlists.py`, watchlist repository |
| Dashboard | native browser workstation without a build step | `src/stocks_tool/ui/static/` |
| Regression/Ops | smoke scripts, JSON artifacts, unattended status | `scripts/`, `docs/regression-matrix.md` |

## API Router Map

The root app includes routers from `src/stocks_tool/api/routes`. Strategy routes are grouped behind the stable `/strategies` prefix:

- `/strategies/zero-dte-lottery/*`
- `/strategies/covered-call/*`
- `/strategies/advisor-context`
- `/strategies/advisor/*`
- `/strategies/experiment`, `/strategies/controls`, `/strategies/proposals`, `/strategies/runs`, `/strategies/signals`, `/strategies/reviews`
- `/strategies/pre-open-risk`, `/strategies/pre-open-runs*`
- `/strategies/bull-put/*`

Route paths are a compatibility surface. Internal route modules may change, but dashboard and regression scripts should not need URL changes for refactors.

## Research Workstation Shell

`GET /` and `GET /app` render the same fixed shell. The default Research Desk shares a symbol context with Strategy Lab, Macro & Events, Portfolio, and Operations; it is not a draggable dashboard and it does not introduce React, Vue, a separate build service, or runtime CDN dependencies.

The native static modules divide browser responsibilities as follows:

- `workspace-shell.js`: five-workspace navigation, sidebar persistence, and workspace/strategy ARIA tabs.
- `execution-drawer.js`: native execution `dialog`, Ticket/Orders/Detail/Journal tabs, focus restoration, and mobile read-only form state.
- `research-view.js`: universe fetch, sequential technical batches, table/chart selection, filter/sort persistence, and explicit symbol-only handoff to the ticket.
- `chart-view.js`: local candlestick, volume, SMA20, and SMA50 rendering through the bundled Lightweight Charts asset.
- `watchlist-view.js`: selected/default list context plus create, update, note edit, and confirmed item removal.
- `account-loader.js`: selected-account generations, scoped reads, pagination and detail state. Views render that state and cannot accept responses from an obsolete account generation.
- `bull-put-view.js`: current/manual-action spreads, on-demand history and ID details, recovery disclosure and completed-action feedback.
- `strategy-view.js`: strategy runtime, Zero-DTE, Covered Call, experiment and market-event rendering; it does not own account requests.
- `orders-view.js`, `advisor-view.js`, and `operations-recovery-view.js`: their existing account-scoped surfaces behind the account loader and shared safety decision.
- `trading-safety.js`: the common broker-mutation decision used by button state, confirmation entry and the final request entry. Confirmation rechecks account, mode, generation, current business eligibility and recovery state.
- `app.js`: startup and existing account, strategy, order, confirmation, and safety coordination.

The top bar shows account, Paper posture, data time, global status, language, refresh, and the explicit Execution entry point. The 224px sidebar persists its 64px collapsed state. The retired `Focus` / `All` toggle and `stocks-tool-view-mode` storage key are not part of the current UI contract; the workstation uses `stocks-tool-workspace` and `stocks-tool-sidebar-collapsed`. Research-specific selection, filters, sort, view, column group, and chart range use `stocks-tool-research-state`. Existing language, collapsed-module, and session idempotency storage remain compatible.

Research Desk never blocks its initial table on technical bars. `/research/universe` provides the initial quote/account/event/strategy context; `/research/technicals` is requested sequentially in frontend batches of at most 10 and technical filters remain disabled until all batches complete. The history endpoint reads the existing Longbridge daily-bar path and its cache, but cached or degraded market data is display evidence only and never a trading authorization input.

The chart dependency is TradingView Lightweight Charts `5.2.0`, committed as a standalone local asset in `ui/static/vendor/`, with its license and third-party notice. The chart enables the vendor attribution logo and makes no runtime CDN request.

Execution is an explicit 640px native dialog with Ticket, Orders, Order Detail, and Journal tabs. Research can set the ticket symbol only; the operator must still choose direction, quantity, type, and price. This presentation change does not bypass confirmation, `Idempotency-Key` handling, duplicate/unknown-outcome locks, paper guards, or Zero-DTE preview-only policy. On viewports `<=780px`, broker-writing controls remain disabled while the dialog can be used for read-only inspection.

## Vibe-Trading Inspired Read Models

The project borrows three high-value patterns from Vibe-Trading while keeping the current monolith and paper-first boundary:

- `BrokerProfile` makes connector/account posture explicit. The Longbridge paper profile for `LBPT10087357` uses `paper_guard=config_declared`; the SDK response is not treated as proof that an account is paper or live.
- `AdvisorRunCard` is a read projection over existing DeepSeek advisor run/audit data. It includes provider/model, context format/hash, token usage, output counts, recorded state, downstream ids, and warnings. It does not grant direct execution authority.
- `AdvisorPlaybook` is a static registry of allowed advisor task boundaries. It is exposed at `GET /strategies/advisor/playbooks` and currently includes `bull_put_v1`, `covered_call_v1`, and `zero_dte_lottery_v1`.
- `PaperMandate` joins enabled strategies, symbol universe, daily/risk caps, automation switches, manual pause, and kill switch state. `/strategies/controls` exposes the static policy view; `/ops/unattended-status` enriches it with runtime state.
- `StrategyAuditEvent` is an explanation layer assembled from durable `strategy_audit_events` plus synthetic compatibility projections from strategy signals, advisor runs, scheduler runs, and local order observations. It does not replace orders, executions, journals, scheduler rows, or strategy records.
- `OperatorConsistencySummary` is a read-first explanation layer over orders, strategy runs/signals/proposals, and bull put spreads. It reports local ledger drift and exposes guarded repair ids only for local-only repairs that never submit broker orders.
- `SchedulerTaskState` is the latest-state read model for in-process scheduler tasks. It projects the latest status, consecutive failures, next attempt, and single-flight lease for each account/task from `scheduler_task_states`; `scheduler_job_runs` remains the append-only observation history.
- `OperatorStatusCheck.reason_detail` is populated from the backend reason-code catalog so UI and CLI evidence share the same explanatory text for scheduler backoff, manual pause, kill switch, advisor pending record, manual recovery, and degraded broker states.

## Durable Audit Ledger

New audit events are forward-only rows in `strategy_audit_events` after migration `20260616_0014_strategy_audit_events.py`. Durable writes currently cover proposal approve/reject, advisor proposal/run record, paper order submit/refresh/cancel, scheduler lifecycle advance, and bull put recover-close submit/reject/complete actions. `/ops/audit` merges durable rows with older synthetic projections and exposes `event_origin=durable|synthetic` plus filters for account, mode, source, strategy, action, warning-only, since, and limit. `/ops/audit/summary` groups the same event stream by account, mode, source, action, strategy, warning code, and event origin for operator evidence exports.

## Exact-Once Trading Intent Ledger

Migration `20260711_0016` adds `trade_action_intents` for public/scheduler action idempotency and 1:N child `order_intents` for individual broker mutations. Standalone order actions still receive a one-child parent so all writes share the same recovery model. A broker call is made only after its child intent is durable. Unknown outcomes remain blocked and are reconciled from broker order history using the deterministic `st:<16-hex>` remark marker; callers must not retry with a new key. The trading-ledger module owns the local order, execution-summary, audit, and intent transaction so a local audit failure cannot be reported as a safe-to-retry broker failure.

Public broker-mutation routes require `Idempotency-Key`. Replaying the same payload returns the original status/body; reusing a key for another payload or retrying an unresolved outcome returns a structured `409`. Read-only child intent state is exposed under `/ops/trading-intents`; parent multi-leg action state is exposed under `/ops/trade-actions`.

For manual submission and replacement the ledger checks unresolved actions and child intents in the same statement, excluding only the current pair. Quantities are reserved per symbol, while buying power is reserved across the account and mode. Reconciliation retains every observation of a broker order until identity agreement is established. Conflicts invalidate negative evidence. Only a task canceled before starting is a known timeout non-dispatch. Running mutation timeouts stay unknown.

Migration `20261002_0017` persists the start/end of complete broker-history reads. Old zero-match counts without that evidence cannot authorize a no-order resolution. History is requested from the earliest unresolved intent rather than a fixed lookback, and a saturated broker response fails closed. Imported or refreshed U.S. option orders derive contract metadata from the shared option-symbol parser.

Advisor response recording uses one repository transaction for proposals, reviews, policy signals, durable audit events, and the advisor run state. A run row lock serializes simultaneous Record Output requests; matching retries return the existing downstream records, while mismatched payloads or run ownership are rejected. Other strategy CRUD commands do not provide an alternate non-atomic advisor intake path.

Each external Advisor dry-run call preallocates its own run ID and persists the complete response, local provenance, usage and status in one transaction. A database failure cannot leave a successful but incomplete run. Calls are not deduplicated by response text and external model requests are not retried automatically.

## Strategy Orchestration and Read Models

Bull Put's existing facade retains public validation and parent-action prepare/replay/finalization. `bull_put/entry.py` and `bull_put/close.py` own entry and close/recovery sequencing; `bull_put/execution.py` shares order, quote and CAS mechanics. The existing pre-open module remains independent. Covered Call's `covered_call/lifecycle.py` coordinates open, close, roll and continuation while the facade retains public parent actions and the existing candidate/policy/order checks.

Current Bull Put reads select active or manual-action records in SQL. Historical dashboard reads use a separate immutable account/mode keyset backed by migration `20261002_0019`; the legacy complete list and ID detail remain available. Lifecycle decisions do not use dashboard pages.

Covered Call activity and Advisor summaries aggregate all account/mode records in SQL. Their display limits affect only visible details. The lifecycle worker first selects active proposals, then batches their latest runs by proposal and run type. Consistency has different semantics: old valid order links remain valid even if newer runs omit them. It scans legacy metadata in bounded batches, keeps only bounded display details and emits global counts. Incomplete evidence cannot become an overall healthy result.

Scheduler task acquisition errors skip the task instead of granting a lease. Concurrent first creation of a lease state row is retried after rollback, then evaluated against the committed owner. The scheduling interval decision uses a broker/account/mode/status-scoped existence query rather than materializing order history.

## Manual Recovery Boundary

`GET /strategies/bull-put/spreads/{spread_id}/recover-close/eligibility` is the read-only recovery drill surface for the dashboard. `POST /strategies/bull-put/spreads/{spread_id}/recover-close` is the paper-only manual recovery action for a specific bull put close failure. It refuses live mode, missing confirmation, account mismatch, `should_close=false`, a nonfailed old short close order, and any existing working replacement. It can submit a replacement short-leg buy-to-close and then uses the existing long-leg close flow if the replacement fills. This is not autonomous live trading and does not recover open spreads whose latest monitor no longer requires a close.

`scripts\run_regression.py bull-put-recovery-drill` wraps the eligibility read into a JSON evidence report and intentionally never calls the POST recovery action.

## Consistency and Local Repair

`GET /ops/consistency` reports local consistency checks for zero-DTE manual-scan strategy recording, covered-call proposal order linkage, and bull put close-order lifecycle warning drift. `POST /ops/consistency/repairs/{repair_id}` is guarded and currently repairs only missing local zero-DTE run/signal rows for an existing paper manual-scan order. It requires explicit paper/local-repair confirmation and never calls broker order submission.

## Scheduler State and Broker Resilience

Migration `20260618_0015_scheduler_task_states.py` adds `scheduler_task_states` as a DB-backed latest-state projection for scheduler backoff and single-flight leases. The scheduler still runs in-process and still records every observation in `scheduler_job_runs`, but `/ops/scheduler` and `/ops/unattended-status` now merge run history with task state so restart/backoff and active lease evidence remain explainable after an API restart.

Longbridge market-data reads keep a short in-process quote cache for degraded read-only rendering. Cache fallback is surfaced on `SecurityQuoteSnapshot` as `data_quality=cached`, `warning_code=quote_cache_fallback`, and `cache_age_seconds`. Order submission paths do not use cached quote evidence as authority; they still go through strategy-specific live broker checks and guarded paper submit paths.

## Safety Posture

- The real local Longbridge paper account id used in examples is `LBPT10087357`.
- Paper mode is the default execution boundary.
- Live order submission is blocked unless environment configuration explicitly enables it.
- Bull put execution requires candidate locking and account/runtime caps.
- Zero-DTE is preview-only. Execute, force-scan, and auto-enable paths are blocked until the complete expiration lifecycle exists.
- Covered-call broker order entry requires an approved local proposal and lifecycle reconciliation.
- Advisor and DeepSeek flows remain read-only until a separate local record action is explicitly requested; recorded proposals still require deterministic policy checks and manual approval.
- Operator posture is explained through `/ops/unattended-status`, including broker profiles, paper mandate state, audit summaries, consistency summaries, scheduler summaries, lifecycle warnings, `primary_blocker`, `local_repair_available`, `latest_evidence_at`, and a short `operator_posture_reason`.
- Operator checks and paper mandates may include reason codes, reason details, and severity fields. Dashboard and unattended scripts consume the same explanation fields for broker degradation, scheduler backoff, manual pause, kill switch, advisor pending record, and manual action required states.
- `.env` secrets must not be printed or copied into chat or committed artifacts.

## Professional Workbench Modules

The October 4 upgrade keeps the same web application and database. New research
and backtest records have their own tables and application modules; they do not
replace the trading ledger or create a second frontend.

- Account snapshots carry nullable `execution_mode` and server-assigned
  `broker_sync`, `public_upload`, or `legacy_unknown` provenance. Historical
  unknown records remain intact. New public uploads default to declared paper
  mode when omitted, but always remain untrusted for opening authorization.
- Snapshot sync validates provider account, broker, typed mode and timestamp
  before persisting. Bull Put runtime identity includes account, strategy and
  mode; an existing ID cannot be moved into another scope.
- Generic order opening and risk-increasing replacement require an injected
  authorization module, trusted current account evidence, working-order
  reservations and current quote evidence. Exact idempotent replay returns the
  original result before fetching fresh evidence. Valid protective actions keep
  their original linked-order/unknown/quarantine guards without new-entry caps.
- Execution and journal reads accept optional mode filtering through verified
  order links. New standalone journals can persist an explicit mode; old
  unscoped journals stay unknown. Omitted-mode legacy list reads remain complete.
- Research screens are mutable saved configurations; research cases freeze the
  selected configuration, primary symbol, universe, technicals, history, source,
  warnings and linked proposal/advisor IDs. Capture fetches data only on an
  explicit action. Screen/case/timeline lists use bounded cursors.
- Portfolio analytics are server read models. Every time point carries currency
  and provenance. NAV change is not investment return without cash-flow evidence;
  fees and Greeks are not inferred as zero. Known maximum loss is explicitly
  Bull Put-only, with excluded risks and currency-aware NAV ratios disclosed.
- New browser modules request account data through `account-loader` generation
  guards. Entity selections also have request tokens. Historical case details
  display their immutable saved evidence rather than current live research.
- LEAN runs are isolated local compute jobs with a global database lease,
  owned-container identity, worker sessions, heartbeat and interruption recovery.
  The launcher uses a fixed official image, `--pull never`, no network, read-only
  verified inputs and separate results. It receives no broker credentials and
  cannot write orders, executions or trading intents.
- Pure rules under `domain/strategies/` are shared with supported online
  selectors. Run manifests bind strategy, actual algorithm source, dataset,
  parameters, capital, fees, slippage and lifecycle assumptions. Formal holdout
  access requires a matching frozen validation run. Fixture evidence is never
  historical performance evidence.
- `/health/live` reports process liveness; `/health/ready` separates database and
  schema usability from account/action authorization. A global health result
  never grants trading permission. Request IDs and bounded latency observations
  aid diagnosis; errors exposed to users and logs are sanitized.

## Supporting Docs

- `docs/runtime-operations.md`: startup, scheduler, operator posture, and external dependency notes.
- `docs/strategy-lifecycle.md`: lifecycle state and invariant catalog.
- `docs/regression-matrix.md`: verification commands and what each gate proves.
- `docs/api-route-inventory.md`: grouped public route inventory.
- `docs/project-wide-optimization-campaign.md`: current implementation scope and acceptance gates.
- `docs/project-optimization-design.md`: historical four-batch design and baseline acceptance.
- `docs/vibe-trading-inspired-roadmap.md`: durable roadmap for broker profile, run-card, mandate, audit, and operator posture work.
- `docs/session-summary.md`: current handoff log, not durable architecture.
