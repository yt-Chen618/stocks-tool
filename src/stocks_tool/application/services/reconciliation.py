from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from stocks_tool.adapters.brokers.longbridge import (
    LongbridgeIntegrationError,
)
from stocks_tool.application.services.bull_put_strategy import BullPutStrategyService
from stocks_tool.application.services.covered_call_strategy import CoveredCallStrategyService
from stocks_tool.application.services.journal import JournalService
from stocks_tool.application.services.longbridge_integration import LongbridgeIntegrationService
from stocks_tool.application.services.market_event_ingestion import MarketEventIngestionService
from stocks_tool.application.services.market_event_provider_ingestion import (
    MarketEventProviderIngestionService,
    SettingsMarketEventProviderFactory,
)
from stocks_tool.application.services.orders import OrderService
from stocks_tool.application.services.order_authorization import OrderAuthorizationService
from stocks_tool.application.services.risk import RiskService
from stocks_tool.application.services.zero_dte_lottery_strategy import (
    ZeroDteLotteryStrategyService,
)
from stocks_tool.core.config import Settings
from stocks_tool.domain.enums import (
    BrokerName,
    ExecutionMode,
    OrderStatus,
    SchedulerJobRunStatus,
    SpreadStatus,
    StrategyProposalStatus,
)
from stocks_tool.domain.models import (
    CreateStrategyAuditEventRequest,
    ImportMarketEventsFromProviderRequest,
    SchedulerJobRun,
    SchedulerTaskState,
    AccountSnapshot,
)
from stocks_tool.domain.option_symbols import same_day_expiring_option_positions
from stocks_tool.ports.broker_gateway import BrokerGateway
from stocks_tool.ports.repository import SchedulerJobRunRepository, SchedulerTaskStateRepository, StrategyAuditEventRepository
from stocks_tool.repositories.sqlalchemy_account_snapshot_repository import (
    SQLAlchemyAccountSnapshotRepository,
)
from stocks_tool.repositories.sqlalchemy_broker_account_repository import (
    SQLAlchemyBrokerAccountRepository,
)
from stocks_tool.repositories.sqlalchemy_bull_put_spread_repository import (
    SQLAlchemyBullPutSpreadRepository,
)
from stocks_tool.repositories.sqlalchemy_bull_put_strategy_runtime_repository import (
    SQLAlchemyBullPutStrategyRuntimeRepository,
)
from stocks_tool.repositories.sqlalchemy_execution_repository import (
    SQLAlchemyExecutionRepository,
)
from stocks_tool.repositories.sqlalchemy_journal_repository import (
    SQLAlchemyJournalRepository,
)
from stocks_tool.repositories.sqlalchemy_market_event_repository import (
    SQLAlchemyMarketEventRepository,
)
from stocks_tool.repositories.sqlalchemy_order_repository import (
    SQLAlchemyOrderRepository,
)
from stocks_tool.repositories.sqlalchemy_pre_open_assessment_run_repository import (
    SQLAlchemyPreOpenAssessmentRunRepository,
)
from stocks_tool.repositories.sqlalchemy_scheduler_job_run_repository import (
    SQLAlchemySchedulerJobRunRepository,
)
from stocks_tool.repositories.sqlalchemy_strategy_audit_event_repository import (
    SQLAlchemyStrategyAuditEventRepository,
)
from stocks_tool.repositories.sqlalchemy_strategy_experiment_repository import (
    SQLAlchemyStrategyExperimentRepository,
)
from stocks_tool.repositories.sqlalchemy_trade_plan_repository import (
    SQLAlchemyTradePlanRepository,
)
from stocks_tool.repositories.sqlalchemy_trading_intent_ledger import SQLAlchemyTradingIntentLedger

logger = logging.getLogger(__name__)

WORKING_ORDER_STATUSES = {
    OrderStatus.CREATED,
    OrderStatus.SUBMITTED,
    OrderStatus.PARTIALLY_FILLED,
}

_SCHEDULER_LEASE_UNAVAILABLE = object()

MONITORABLE_SPREAD_STATUSES = (
    SpreadStatus.OPEN,
    SpreadStatus.EXIT_PENDING_SHORT,
    SpreadStatus.EXIT_PENDING_LONG,
)


@dataclass
class AutomaticTaskBackoffState:
    consecutive_failures: int = 0
    next_attempt_at: datetime | None = None


class ReconciliationCoordinator:
    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: sessionmaker,
        longbridge_adapter: BrokerGateway,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.longbridge_adapter = longbridge_adapter
        self._automatic_task_backoffs: dict[tuple[str, str], AutomaticTaskBackoffState] = {}
        self._last_market_event_import_at: datetime | None = None
        self._last_market_event_provider_import_at: datetime | None = None
        self._last_covered_call_proposal_scan_at: dict[str, datetime] = {}
        self._last_covered_call_monitor_at: dict[str, datetime] = {}
        self._last_covered_call_lifecycle_at: dict[str, datetime] = {}
        self._last_zero_dte_lottery_scan_at: dict[str, datetime] = {}
        self._scheduler_job_runs: SchedulerJobRunRepository | None = None
        self._scheduler_task_states: SchedulerTaskStateRepository | None = None
        self._strategy_audit_events: StrategyAuditEventRepository | None = None
        self._active_lease: tuple[str, str, str] | None = None

    def run_once(self) -> None:
        with self.session_factory() as session:
            broker_accounts = SQLAlchemyBrokerAccountRepository(session)
            account_snapshots = SQLAlchemyAccountSnapshotRepository(session)
            orders = SQLAlchemyOrderRepository(session)
            executions = SQLAlchemyExecutionRepository(session)
            trade_plans = SQLAlchemyTradePlanRepository(session)
            spreads = SQLAlchemyBullPutSpreadRepository(session)
            runtime_states = SQLAlchemyBullPutStrategyRuntimeRepository(session)
            pre_open_runs = SQLAlchemyPreOpenAssessmentRunRepository(session)
            scheduler_repository = SQLAlchemySchedulerJobRunRepository(session)
            self._scheduler_job_runs = scheduler_repository
            self._scheduler_task_states = scheduler_repository
            self._strategy_audit_events = SQLAlchemyStrategyAuditEventRepository(session)
            market_events = SQLAlchemyMarketEventRepository(session)
            experiments = SQLAlchemyStrategyExperimentRepository(session)
            order_authorization = OrderAuthorizationService(
                orders=orders,
                account_snapshots=account_snapshots,
                market_data=self.longbridge_adapter,
            )
            account_service = LongbridgeIntegrationService(
                adapter=self.longbridge_adapter,
                broker_accounts=broker_accounts,
                account_snapshots=account_snapshots,
            )
            order_service = OrderService(
                settings=self.settings,
                broker_accounts=broker_accounts,
                trade_plans=trade_plans,
                orders=orders,
                executions=executions,
                longbridge_adapter=self.longbridge_adapter,
                audit_events=self._strategy_audit_events,
                intent_ledger=SQLAlchemyTradingIntentLedger(session),
                order_authorization=order_authorization,
            )
            journal_service = JournalService(
                journals=SQLAlchemyJournalRepository(session),
                orders=orders,
                trade_plans=trade_plans,
                executions=executions,
            )
            strategy_service = BullPutStrategyService(
                settings=self.settings,
                broker_accounts=broker_accounts,
                account_snapshots=account_snapshots,
                spreads=spreads,
                runtime_states=runtime_states,
                pre_open_runs=pre_open_runs,
                order_service=order_service,
                longbridge_adapter=self.longbridge_adapter,
                risk_service=RiskService(settings=self.settings),
                journal_service=journal_service,
            )
            covered_call_service = CoveredCallStrategyService(
                settings=self.settings,
                broker_accounts=broker_accounts,
                account_snapshots=account_snapshots,
                experiments=experiments,
                longbridge_adapter=self.longbridge_adapter,
                order_service=order_service,
                market_events=market_events,
                audit_events=self._strategy_audit_events,
                order_authorization=order_authorization,
            )
            zero_dte_lottery_service = ZeroDteLotteryStrategyService(
                settings=self.settings,
                broker_accounts=broker_accounts,
                longbridge_adapter=self.longbridge_adapter,
                order_service=order_service,
                experiments=experiments,
            )

            now = datetime.now(timezone.utc)
            self._import_market_events_if_due(market_events=market_events, now=now)
            self._import_market_events_from_provider_if_due(market_events=market_events, now=now)

            for broker_account in broker_accounts.list_broker_accounts():
                if not broker_account.is_active or not broker_account.auto_reconcile_enabled:
                    continue
                if broker_account.broker != BrokerName.LONGBRIDGE:
                    continue

                intent_ready = self._run_account_task(
                    external_account_id=broker_account.external_account_id,
                    task_key="order-intent-reconciliation",
                    task_label="order intent reconciliation",
                    now=datetime.now(timezone.utc),
                    callback=lambda: order_service.reconcile_unresolved_intents(
                        broker_account.external_account_id,
                        mode=ExecutionMode.PAPER,
                    ),
                )

                has_working_orders = orders.has_working_orders(
                    external_account_id=broker_account.external_account_id,
                    broker=broker_account.broker,
                    mode=ExecutionMode.PAPER,
                    statuses=WORKING_ORDER_STATUSES,
                )
                orders_interval = (
                    self.settings.reconciliation_working_orders_interval_seconds
                    if has_working_orders
                    else self.settings.reconciliation_orders_interval_seconds
                )
                orders_due = self._is_due(
                    broker_account.orders_last_sync_attempt_at,
                    orders_interval,
                    now,
                )
                orders_ready = (
                    self._run_account_task(
                        external_account_id=broker_account.external_account_id,
                        task_key="orders-sync",
                        task_label="order reconciliation",
                        now=datetime.now(timezone.utc),
                        callback=lambda: order_service.sync_today_orders(
                            external_account_id=broker_account.external_account_id,
                            mode=ExecutionMode.PAPER,
                        ),
                    )
                    if orders_due
                    else False
                )

                account_due = self._is_due(
                    broker_account.account_last_sync_attempt_at,
                    self.settings.reconciliation_account_interval_seconds,
                    now,
                )
                account_ready = (
                    self._run_account_task(
                        external_account_id=broker_account.external_account_id,
                        task_key="account-sync",
                        task_label="account reconciliation",
                        now=datetime.now(timezone.utc),
                        callback=lambda: account_service.sync_account(
                            external_account_id=broker_account.external_account_id,
                            mode=ExecutionMode.PAPER,
                        ),
                    )
                    if account_due
                    else False
                )
                trading_cycle_ready = (
                    intent_ready
                    and orders_ready
                    and account_ready
                    and not order_service.has_unresolved_intents(
                        broker_account.external_account_id,
                        mode=ExecutionMode.PAPER,
                    )
                )
                same_day_option_entry_blocked = False
                if account_ready:
                    latest_snapshot = account_snapshots.get_latest_account_snapshot(
                        external_account_id=broker_account.external_account_id,
                        mode=ExecutionMode.PAPER,
                        trusted_only=True,
                    )
                    if isinstance(latest_snapshot, AccountSnapshot):
                        same_day_option_entry_blocked = self._guard_same_day_option_positions(
                            snapshot=latest_snapshot,
                            now=now,
                        )
                new_entry_cycle_ready = (
                    trading_cycle_ready and not same_day_option_entry_blocked
                )

                bull_put_cycle_ready = trading_cycle_ready
                if self.settings.bull_put_strategy.enabled and trading_cycle_ready:
                    bull_put_cycle_ready = self._run_account_task(
                        external_account_id=broker_account.external_account_id,
                        task_key="bull-put-intent-linkage",
                        task_label="bull put reconciled intent linkage",
                        now=datetime.now(timezone.utc),
                        callback=lambda: strategy_service.relink_reconciled_order_intents(
                            external_account_id=broker_account.external_account_id,
                            mode=ExecutionMode.PAPER,
                        ),
                    )

                if self.settings.bull_put_strategy.enabled:
                    if self.settings.bull_put_strategy.auto_monitor_enabled:
                        if bull_put_cycle_ready:
                            monitor_ready = self._monitor_due_spreads(
                                external_account_id=broker_account.external_account_id,
                                spreads=spreads,
                                strategy_service=strategy_service,
                                now=datetime.now(timezone.utc),
                            )
                            if not monitor_ready:
                                bull_put_cycle_ready = False
                                new_entry_cycle_ready = False
                        else:
                            self._emit_sync_blocked_spread_risk_alert(
                                external_account_id=broker_account.external_account_id,
                                spreads=spreads,
                                now=now,
                                intent_ready=intent_ready,
                                orders_ready=orders_ready,
                                account_ready=account_ready,
                                linkage_ready=bull_put_cycle_ready,
                            )
                if self.settings.covered_call_strategy.enabled:
                    if self.settings.covered_call_strategy.auto_lifecycle_enabled and trading_cycle_ready:
                        self._run_account_task(
                            external_account_id=broker_account.external_account_id,
                            task_key="covered-call-lifecycle",
                            task_label="covered call lifecycle reconciliation",
                            now=datetime.now(timezone.utc),
                            callback=lambda: self._reconcile_covered_call_lifecycle(
                                external_account_id=broker_account.external_account_id,
                                covered_call_service=covered_call_service,
                                now=now,
                            ),
                        )
                    if self.settings.covered_call_strategy.auto_monitor_enabled and trading_cycle_ready:
                        self._run_account_task(
                            external_account_id=broker_account.external_account_id,
                            task_key="covered-call-monitor",
                            task_label="covered call monitor",
                            now=datetime.now(timezone.utc),
                            callback=lambda: self._monitor_covered_call_proposals(
                                external_account_id=broker_account.external_account_id,
                                experiments=experiments,
                                covered_call_service=covered_call_service,
                                now=now,
                            ),
                        )

                # Every existing strategy lifecycle runs before any new-entry scan.
                if self.settings.bull_put_strategy.enabled:
                    if (
                        self.settings.bull_put_strategy.auto_scan_enabled
                        and bull_put_cycle_ready
                        and new_entry_cycle_ready
                    ):
                        self._run_account_task(
                            external_account_id=broker_account.external_account_id,
                            task_key="bull-put-scan",
                            task_label="bull put entry scan",
                            now=datetime.now(timezone.utc),
                            callback=lambda: strategy_service.run_entry_scan(
                                external_account_id=broker_account.external_account_id,
                                mode=ExecutionMode.PAPER,
                                as_of=now,
                            ),
                        )
                if (
                    self.settings.covered_call_strategy.enabled
                    and self.settings.covered_call_strategy.auto_propose_enabled
                    and new_entry_cycle_ready
                ):
                    self._run_account_task(
                        external_account_id=broker_account.external_account_id,
                        task_key="covered-call-propose",
                        task_label="covered call proposal scan",
                        now=datetime.now(timezone.utc),
                        callback=lambda: self._run_covered_call_proposal_scan(
                            external_account_id=broker_account.external_account_id,
                            experiments=experiments,
                            covered_call_service=covered_call_service,
                            now=now,
                        ),
                    )

                if self.settings.bull_put_strategy.enabled:
                    if self.settings.bull_put_strategy.auto_review_enabled:
                        self._run_account_task(
                            external_account_id=broker_account.external_account_id,
                            task_key="bull-put-review",
                            task_label="bull put review",
                            now=datetime.now(timezone.utc),
                            callback=lambda: strategy_service.run_review(
                                external_account_id=broker_account.external_account_id,
                                mode=ExecutionMode.PAPER,
                                as_of=now,
                            ),
                        )
                    self._run_account_task(
                        external_account_id=broker_account.external_account_id,
                        task_key="pre-open-capture",
                        task_label="pre-open assessment capture",
                        now=datetime.now(timezone.utc),
                        callback=lambda: strategy_service.capture_pre_open_run(
                            external_account_id=broker_account.external_account_id,
                            as_of=now,
                            automatic=True,
                        ),
                    )
                    self._run_account_task(
                        external_account_id=broker_account.external_account_id,
                        task_key="pre-open-review",
                        task_label="pre-open review",
                        now=datetime.now(timezone.utc),
                        callback=lambda: strategy_service.review_pre_open_run(
                            external_account_id=broker_account.external_account_id,
                            as_of=now,
                        ),
                    )

    def _guard_same_day_option_positions(
        self,
        *,
        snapshot: AccountSnapshot,
        now: datetime,
    ) -> bool:
        positions = same_day_expiring_option_positions(snapshot, as_of=now)
        if not positions:
            return False
        warning_code = "same_day_option_position_requires_manual_action"
        session_date = now.astimezone(ZoneInfo("America/New_York")).date()
        position_fingerprint = "|".join(
            sorted(
                f"{position.symbol}:{position.quantity}:{parsed.expiration_date.isoformat()}"
                for position, parsed in positions
            )
        )
        already_emitted = False
        if self._strategy_audit_events is not None:
            try:
                recent_events = self._strategy_audit_events.list_events(
                        external_account_id=snapshot.account_id,
                        mode=ExecutionMode.PAPER,
                        warning_only=True,
                        since=now - timedelta(days=2),
                        limit=100,
                    )
                already_emitted = any(
                    event.warning_code == warning_code
                    and event.emitted_at.astimezone(ZoneInfo("America/New_York")).date()
                    == session_date
                    and event.payload.get("position_fingerprint") == position_fingerprint
                    for event in recent_events
                )
            except Exception:
                logger.exception("Could not check same-day option warning history.")
            if not already_emitted:
                try:
                    self._strategy_audit_events.create_event(
                        CreateStrategyAuditEventRequest(
                            emitted_at=now,
                            external_account_id=snapshot.account_id,
                            mode=ExecutionMode.PAPER,
                            actor="reconciliation_scheduler",
                            source="account_safety_gate",
                            strategy="all_entry_strategies",
                            action="same_day_option_position_blocked_entry",
                            warning_code=warning_code,
                            summary=(
                                "Critical manual action required for a non-zero option position "
                                "expiring today; all strategy entries are blocked."
                            ),
                            payload={
                                "severity": "critical",
                                "manual_action_required": True,
                                "position_fingerprint": position_fingerprint,
                                "positions": [
                                    {
                                        "symbol": position.symbol,
                                        "quantity": str(position.quantity),
                                        "expiration_date": parsed.expiration_date.isoformat(),
                                        "right": parsed.right,
                                    }
                                    for position, parsed in positions
                                ],
                            },
                        )
                    )
                except Exception:
                    logger.exception("Could not persist the same-day option safety warning.")
        return True

    def _run_account_task(
        self,
        *,
        external_account_id: str,
        task_key: str,
        task_label: str,
        now: datetime,
        callback: Callable[[], object],
    ) -> bool:
        if self._is_task_backoff_active(
            external_account_id=external_account_id,
            task_key=task_key,
            now=now,
        ):
            state = self._automatic_task_backoffs.get((external_account_id, task_key))
            persisted_state = self._get_task_state(external_account_id=external_account_id, task_key=task_key)
            self._record_scheduler_job_run(
                external_account_id=external_account_id,
                task_key=task_key,
                task_label=task_label,
                status=SchedulerJobRunStatus.SKIPPED,
                started_at=now,
                completed_at=now,
                next_attempt_at=(
                    state.next_attempt_at if state is not None else persisted_state.next_attempt_at if persisted_state else None
                ),
                consecutive_failures=(
                    state.consecutive_failures
                    if state is not None
                    else persisted_state.consecutive_failures
                    if persisted_state
                    else 0
                ),
                detail="Skipped because task backoff is active.",
                update_task_state=False,
            )
            return False
        active_lease = self._try_acquire_task_lease(
            external_account_id=external_account_id,
            task_key=task_key,
            task_label=task_label,
            now=now,
        )
        if active_lease is _SCHEDULER_LEASE_UNAVAILABLE:
            self._record_scheduler_lease_unavailable(
                external_account_id=external_account_id,
                task_key=task_key,
                task_label=task_label,
                now=now,
            )
            return False
        if active_lease is not None:
            self._record_scheduler_job_run(
                external_account_id=external_account_id,
                task_key=task_key,
                task_label=task_label,
                status=SchedulerJobRunStatus.SKIPPED,
                started_at=now,
                completed_at=now,
                next_attempt_at=active_lease.lease_expires_at,
                detail="Skipped because scheduler task lease is active.",
                raw_payload={
                    "lease_status": "active",
                    "lease_expires_at": active_lease.lease_expires_at.isoformat()
                    if active_lease.lease_expires_at
                    else None,
                },
                update_task_state=False,
            )
            return False
        try:
            result = callback()
        except Exception as exc:
            if self._should_backoff_for_failure(exc):
                completed_at = datetime.now(timezone.utc)
                delay_seconds = self._record_task_backoff(
                    external_account_id=external_account_id,
                    task_key=task_key,
                    now=completed_at,
                )
                state = self._automatic_task_backoffs.get((external_account_id, task_key))
                self._record_scheduler_job_run(
                    external_account_id=external_account_id,
                    task_key=task_key,
                    task_label=task_label,
                    status=SchedulerJobRunStatus.BACKOFF,
                    started_at=now,
                    completed_at=completed_at,
                    next_attempt_at=state.next_attempt_at if state is not None else None,
                    backoff_seconds=delay_seconds,
                    consecutive_failures=state.consecutive_failures if state is not None else 1,
                    error_message=str(exc),
                    detail=f"Transient broker failure; backing off for {delay_seconds}s.",
                )
                logger.warning(
                    "Automatic %s failed for %s; backing off for %ss. %s",
                    task_label,
                    external_account_id,
                    delay_seconds,
                    exc,
                )
                return False
            self._clear_task_backoff(
                external_account_id=external_account_id,
                task_key=task_key,
            )
            completed_at = datetime.now(timezone.utc)
            self._record_scheduler_job_run(
                external_account_id=external_account_id,
                task_key=task_key,
                task_label=task_label,
                status=SchedulerJobRunStatus.FAILED,
                started_at=now,
                completed_at=completed_at,
                error_message=str(exc),
                detail="Task failed without a retry backoff classification.",
            )
            logger.exception(
                "Automatic %s failed for %s",
                task_label,
                external_account_id,
            )
            return False
        else:
            self._clear_task_backoff(
                external_account_id=external_account_id,
                task_key=task_key,
            )
            return self._record_scheduler_job_run(
                external_account_id=external_account_id,
                task_key=task_key,
                task_label=task_label,
                status=SchedulerJobRunStatus.SUCCEEDED,
                started_at=now,
                completed_at=datetime.now(timezone.utc),
                raw_payload=self._scheduler_result_payload(result),
            )
        finally:
            self._release_task_lease(external_account_id=external_account_id, task_key=task_key)

    def _monitor_due_spreads(
        self,
        *,
        external_account_id: str,
        spreads: SQLAlchemyBullPutSpreadRepository,
        strategy_service: BullPutStrategyService,
        now: datetime,
    ) -> bool:
        task_key = "bull-put-monitor"
        if self._is_task_backoff_active(
            external_account_id=external_account_id,
            task_key=task_key,
            now=now,
        ):
            state = self._automatic_task_backoffs.get((external_account_id, task_key))
            persisted_state = self._get_task_state(external_account_id=external_account_id, task_key=task_key)
            self._record_scheduler_job_run(
                external_account_id=external_account_id,
                task_key=task_key,
                task_label="bull put monitor",
                status=SchedulerJobRunStatus.SKIPPED,
                started_at=now,
                completed_at=now,
                next_attempt_at=(
                    state.next_attempt_at if state is not None else persisted_state.next_attempt_at if persisted_state else None
                ),
                consecutive_failures=(
                    state.consecutive_failures
                    if state is not None
                    else persisted_state.consecutive_failures
                    if persisted_state
                    else 0
                ),
                detail="Skipped because task backoff is active.",
                update_task_state=False,
            )
            return False
        active_lease = self._try_acquire_task_lease(
            external_account_id=external_account_id,
            task_key=task_key,
            task_label="bull put monitor",
            now=now,
        )
        if active_lease is _SCHEDULER_LEASE_UNAVAILABLE:
            self._record_scheduler_lease_unavailable(
                external_account_id=external_account_id,
                task_key=task_key,
                task_label="bull put monitor",
                now=now,
            )
            return False
        if active_lease is not None:
            self._record_scheduler_job_run(
                external_account_id=external_account_id,
                task_key=task_key,
                task_label="bull put monitor",
                status=SchedulerJobRunStatus.SKIPPED,
                started_at=now,
                completed_at=now,
                next_attempt_at=active_lease.lease_expires_at,
                detail="Skipped because scheduler task lease is active.",
                raw_payload={
                    "lease_status": "active",
                    "lease_expires_at": active_lease.lease_expires_at.isoformat()
                    if active_lease.lease_expires_at
                    else None,
                },
                update_task_state=False,
            )
            return False
        try:
            return self._monitor_due_spreads_unlocked(
                external_account_id=external_account_id,
                spreads=spreads,
                strategy_service=strategy_service,
                now=now,
            )
        finally:
            self._release_task_lease(
                external_account_id=external_account_id,
                task_key=task_key,
            )

    def _emit_sync_blocked_spread_risk_alert(
        self,
        *,
        external_account_id: str,
        spreads: SQLAlchemyBullPutSpreadRepository,
        now: datetime,
        intent_ready: bool,
        orders_ready: bool,
        account_ready: bool,
        linkage_ready: bool,
    ) -> None:
        if self._strategy_audit_events is None:
            return
        try:
            active_spreads = []
            for status in MONITORABLE_SPREAD_STATUSES:
                active_spreads.extend(
                    spreads.list_spreads(
                        external_account_id=external_account_id,
                        status=status,
                        mode=ExecutionMode.PAPER,
                    )
                )
            if not active_spreads:
                return
            self._strategy_audit_events.create_event(
                CreateStrategyAuditEventRequest(
                    emitted_at=now,
                    external_account_id=external_account_id,
                    mode=ExecutionMode.PAPER,
                    actor="scheduler",
                    source="scheduler",
                    strategy=BullPutStrategyService.strategy_id,
                    action="bull_put_monitor_blocked_sync",
                    warning_code="bull_put_sync_incomplete_risk_alert",
                    summary=(
                        "Bull Put positions require attention, but lifecycle orders are blocked until "
                        "intent, order, account synchronization, and reconciled-leg linkage all succeed "
                        "in one cycle."
                    ),
                    detail="No monitor or broker exit mutation was executed in this cycle.",
                    payload={
                        "spread_ids": [spread.id for spread in active_spreads],
                        "intent_ready": intent_ready,
                        "orders_ready": orders_ready,
                        "account_ready": account_ready,
                        "linkage_ready": linkage_ready,
                    },
                )
            )
        except Exception as exc:
            logger.debug("Failed to emit sync-blocked Bull Put risk alert: %s", exc)

    def _monitor_due_spreads_unlocked(
        self,
        *,
        external_account_id: str,
        spreads: SQLAlchemyBullPutSpreadRepository,
        strategy_service: BullPutStrategyService,
        now: datetime,
    ) -> bool:
        task_key = "bull-put-monitor"

        executed_monitor = False
        monitored_count = 0
        failed_count = 0
        for status in MONITORABLE_SPREAD_STATUSES:
            try:
                account_spreads = spreads.list_spreads(
                    external_account_id=external_account_id,
                    status=status,
                    mode=ExecutionMode.PAPER,
                )
            except Exception as exc:
                if self._should_backoff_for_failure(exc):
                    completed_at = datetime.now(timezone.utc)
                    delay_seconds = self._record_task_backoff(
                        external_account_id=external_account_id,
                        task_key=task_key,
                        now=completed_at,
                    )
                    state = self._automatic_task_backoffs.get((external_account_id, task_key))
                    self._record_scheduler_job_run(
                        external_account_id=external_account_id,
                        task_key=task_key,
                        task_label="bull put monitor",
                        status=SchedulerJobRunStatus.BACKOFF,
                        started_at=now,
                        completed_at=completed_at,
                        next_attempt_at=state.next_attempt_at if state is not None else None,
                        backoff_seconds=delay_seconds,
                        consecutive_failures=state.consecutive_failures if state is not None else 1,
                        error_message=str(exc),
                        detail=f"Transient failure while loading bull put spreads for status {status.value}.",
                        raw_payload={"status": status.value},
                    )
                else:
                    self._clear_task_backoff(
                        external_account_id=external_account_id,
                        task_key=task_key,
                    )
                    self._record_scheduler_job_run(
                        external_account_id=external_account_id,
                        task_key=task_key,
                        task_label="bull put monitor",
                        status=SchedulerJobRunStatus.FAILED,
                        started_at=now,
                        completed_at=datetime.now(timezone.utc),
                        error_message=str(exc),
                        detail=f"Failed to load bull put spreads for status {status.value}.",
                        raw_payload={"status": status.value},
                    )
                logger.exception(
                    "Automatic bull put monitoring could not load spreads for %s with status %s",
                    external_account_id,
                    status.value,
                )
                return False
            for spread in account_spreads:
                if not self._is_due(
                    spread.last_synced_at,
                    self.settings.bull_put_strategy.monitor_interval_seconds,
                    now,
                ):
                    continue
                try:
                    strategy_service.monitor_spread(spread.id, as_of=now)
                except Exception as exc:
                    if self._should_backoff_for_failure(exc):
                        completed_at = datetime.now(timezone.utc)
                        delay_seconds = self._record_task_backoff(
                            external_account_id=external_account_id,
                            task_key=task_key,
                            now=completed_at,
                        )
                        state = self._automatic_task_backoffs.get((external_account_id, task_key))
                        self._record_scheduler_job_run(
                            external_account_id=external_account_id,
                            task_key=task_key,
                            task_label="bull put monitor",
                            status=SchedulerJobRunStatus.BACKOFF,
                            started_at=now,
                            completed_at=completed_at,
                            next_attempt_at=state.next_attempt_at if state is not None else None,
                            backoff_seconds=delay_seconds,
                            consecutive_failures=state.consecutive_failures if state is not None else 1,
                            error_message=str(exc),
                            detail=f"Transient broker failure while monitoring spread {spread.id}.",
                            raw_payload={"spread_id": spread.id},
                        )
                        logger.warning(
                            "Automatic bull put monitoring failed for %s on spread %s; backing off for %ss. %s",
                            external_account_id,
                            spread.id,
                            delay_seconds,
                            exc,
                        )
                        return False
                    self._clear_task_backoff(
                        external_account_id=external_account_id,
                        task_key=task_key,
                    )
                    failed_count += 1
                    logger.exception(
                        "Automatic bull put monitoring failed for spread %s",
                        spread.id,
                    )
                    continue
                executed_monitor = True
                monitored_count += 1
        if executed_monitor and not failed_count:
            self._clear_task_backoff(
                external_account_id=external_account_id,
                task_key=task_key,
            )
            completed_at = datetime.now(timezone.utc)
            return self._record_scheduler_job_run(
                external_account_id=external_account_id,
                task_key=task_key,
                task_label="bull put monitor",
                status=SchedulerJobRunStatus.SUCCEEDED,
                started_at=now,
                completed_at=completed_at,
                detail=f"Monitored {monitored_count} due bull put spread(s).",
                raw_payload={
                    "monitored_spreads": monitored_count,
                    "failed_spreads": failed_count,
                },
            )
        if failed_count:
            completed_at = datetime.now(timezone.utc)
            self._record_scheduler_job_run(
                external_account_id=external_account_id,
                task_key=task_key,
                task_label="bull put monitor",
                status=SchedulerJobRunStatus.FAILED,
                started_at=now,
                completed_at=completed_at,
                detail=f"{failed_count} bull put spread monitor attempt(s) failed.",
                raw_payload={"failed_spreads": failed_count},
            )
            return False
        return self._record_scheduler_job_run(
            external_account_id=external_account_id,
            task_key=task_key,
            task_label="bull put monitor",
            status=SchedulerJobRunStatus.SKIPPED,
            started_at=now,
            completed_at=datetime.now(timezone.utc),
            detail="No monitorable bull put spread was due.",
        )

    def _run_covered_call_proposal_scan(
        self,
        *,
        external_account_id: str,
        experiments: SQLAlchemyStrategyExperimentRepository,
        covered_call_service: CoveredCallStrategyService,
        now: datetime,
    ) -> None:
        last_scan_at = self._last_covered_call_proposal_scan_at.get(external_account_id)
        if not self._is_due(
            last_scan_at,
            self.settings.covered_call_strategy.proposal_interval_seconds,
            now,
        ):
            return
        if self._has_active_covered_call_proposal(
            external_account_id=external_account_id,
            experiments=experiments,
        ):
            self._last_covered_call_proposal_scan_at[external_account_id] = now
            return

        covered_call_service.create_proposal(
            external_account_id=external_account_id,
            mode=ExecutionMode.PAPER,
            as_of=now,
        )
        self._last_covered_call_proposal_scan_at[external_account_id] = now

    def _run_zero_dte_lottery_scan(
        self,
        *,
        external_account_id: str,
        zero_dte_lottery_service: ZeroDteLotteryStrategyService,
        now: datetime,
    ) -> None:
        last_scanned_at = self._last_zero_dte_lottery_scan_at.get(external_account_id)
        if not self._is_due(
            last_scanned_at,
            self.settings.zero_dte_lottery_strategy.scan_interval_seconds,
            now,
        ):
            return
        zero_dte_lottery_service.run_scan(
            external_account_id=external_account_id,
            mode=ExecutionMode.PAPER,
            as_of=now,
        )
        self._last_zero_dte_lottery_scan_at[external_account_id] = now

    def _monitor_covered_call_proposals(
        self,
        *,
        external_account_id: str,
        experiments: SQLAlchemyStrategyExperimentRepository,
        covered_call_service: CoveredCallStrategyService,
        now: datetime,
    ) -> None:
        last_monitor_at = self._last_covered_call_monitor_at.get(external_account_id)
        if not self._is_due(
            last_monitor_at,
            self.settings.covered_call_strategy.monitor_interval_seconds,
            now,
        ):
            return

        proposals = experiments.list_proposals(
            external_account_id=external_account_id,
            strategy_id=CoveredCallStrategyService.strategy_id,
            status=StrategyProposalStatus.EXECUTED,
            mode=ExecutionMode.PAPER,
            proposed_actions=CoveredCallStrategyService.open_proposal_actions,
            limit=None,
        )
        for proposal in proposals:
            covered_call_service.monitor_proposal(
                proposal.id,
                as_of=now,
                record_signal=True,
            )
        self._last_covered_call_monitor_at[external_account_id] = now

    def _reconcile_covered_call_lifecycle(
        self,
        *,
        external_account_id: str,
        covered_call_service: CoveredCallStrategyService,
        now: datetime,
    ) -> None:
        last_reconciled_at = self._last_covered_call_lifecycle_at.get(external_account_id)
        if not self._is_due(
            last_reconciled_at,
            self.settings.covered_call_strategy.lifecycle_interval_seconds,
            now,
        ):
            return
        covered_call_service.reconcile_pending_lifecycle(
            external_account_id=external_account_id,
            as_of=now,
        )
        self._last_covered_call_lifecycle_at[external_account_id] = now

    @staticmethod
    def _has_active_covered_call_proposal(
        *,
        external_account_id: str,
        experiments: SQLAlchemyStrategyExperimentRepository,
    ) -> bool:
        proposals = experiments.list_proposals(
            external_account_id=external_account_id,
            strategy_id=CoveredCallStrategyService.strategy_id,
            statuses=(
                StrategyProposalStatus.PENDING,
                StrategyProposalStatus.APPROVED,
                StrategyProposalStatus.EXECUTED,
            ),
            mode=ExecutionMode.PAPER,
            proposed_actions=CoveredCallStrategyService.open_proposal_actions,
            limit=None,
        )
        return bool(proposals)

    def _import_market_events_if_due(
        self,
        *,
        market_events: SQLAlchemyMarketEventRepository,
        now: datetime,
    ) -> None:
        if not self.settings.market_event_auto_import_enabled:
            return
        if not self.settings.market_event_import_csv_path:
            return
        if not self._is_due(
            self._last_market_event_import_at,
            self.settings.market_event_import_interval_seconds,
            now,
        ):
            return

        self._last_market_event_import_at = now
        try:
            result = MarketEventIngestionService(market_events).import_csv(
                Path(self.settings.market_event_import_csv_path)
            )
        except Exception:
            logger.exception("Automatic market event CSV import failed.")
            return
        if result.created or result.skipped_duplicates:
            logger.info(
                "Automatic market event CSV import completed: %s created, %s duplicate(s) skipped.",
                result.created,
                result.skipped_duplicates,
            )

    def _import_market_events_from_provider_if_due(
        self,
        *,
        market_events: SQLAlchemyMarketEventRepository,
        now: datetime,
    ) -> None:
        if not self.settings.market_event_provider_auto_import_enabled:
            return
        if not self._is_due(
            self._last_market_event_provider_import_at,
            self.settings.market_event_import_interval_seconds,
            now,
        ):
            return

        self._last_market_event_provider_import_at = now
        start = now.date()
        end = (now + timedelta(days=self.settings.market_event_provider_lookahead_days)).date()
        try:
            result = MarketEventProviderIngestionService(
                ingestion_service=MarketEventIngestionService(market_events),
                provider_factory=SettingsMarketEventProviderFactory(self.settings),
            ).import_from_provider(
                ImportMarketEventsFromProviderRequest(
                    provider=self.settings.market_event_provider,
                    start=start,
                    end=end,
                    symbols=parse_config_symbols(self.settings.market_event_provider_symbols),
                )
            )
        except Exception:
            logger.exception("Automatic market event provider import failed.")
            return
        if result.created or result.skipped_duplicates:
            logger.info(
                "Automatic market event provider import completed from %s: %s created, %s duplicate(s) skipped.",
                self.settings.market_event_provider,
                result.created,
                result.skipped_duplicates,
            )

    def _is_task_backoff_active(
        self,
        *,
        external_account_id: str,
        task_key: str,
        now: datetime,
    ) -> bool:
        state = self._automatic_task_backoffs.get((external_account_id, task_key))
        if state is None or state.next_attempt_at is None:
            persisted = self._get_task_state(external_account_id=external_account_id, task_key=task_key)
            if persisted is None or persisted.next_attempt_at is None:
                return False
            return now < persisted.next_attempt_at
        return now < state.next_attempt_at

    def _record_task_backoff(
        self,
        *,
        external_account_id: str,
        task_key: str,
        now: datetime,
    ) -> int:
        key = (external_account_id, task_key)
        state = self._automatic_task_backoffs.get(key, AutomaticTaskBackoffState())
        persisted = self._get_task_state(external_account_id=external_account_id, task_key=task_key)
        if persisted is not None:
            state.consecutive_failures = max(state.consecutive_failures, persisted.consecutive_failures)
        state.consecutive_failures += 1
        delay_seconds = self._task_backoff_delay_seconds(state.consecutive_failures)
        state.next_attempt_at = now + timedelta(seconds=delay_seconds)
        self._automatic_task_backoffs[key] = state
        return delay_seconds

    def _clear_task_backoff(
        self,
        *,
        external_account_id: str,
        task_key: str,
    ) -> None:
        self._automatic_task_backoffs.pop((external_account_id, task_key), None)

    def _get_task_state(
        self,
        *,
        external_account_id: str,
        task_key: str,
    ) -> SchedulerTaskState | None:
        if self._scheduler_task_states is None:
            return None
        try:
            return self._scheduler_task_states.get_state(
                external_account_id=external_account_id,
                job_key=task_key,
            )
        except Exception as exc:
            logger.debug("Failed to read scheduler task state for %s: %s", task_key, exc)
            return None

    def _record_scheduler_job_run(
        self,
        *,
        external_account_id: str | None,
        task_key: str,
        task_label: str,
        status: SchedulerJobRunStatus,
        started_at: datetime,
        completed_at: datetime | None = None,
        next_attempt_at: datetime | None = None,
        backoff_seconds: int | None = None,
        consecutive_failures: int = 0,
        error_message: str | None = None,
        detail: str | None = None,
        raw_payload: dict | None = None,
        update_task_state: bool = True,
    ) -> bool:
        if self._scheduler_job_runs is None:
            return self._scheduler_task_states is None
        lease = self._active_lease
        owner = lease[2] if lease and lease[:2] == (external_account_id, task_key) else None
        duration_ms = None
        if completed_at is not None:
            duration_ms = max(0, int((completed_at - started_at).total_seconds() * 1000))
        try:
            run = self._scheduler_job_runs.create_run(
                SchedulerJobRun(
                    external_account_id=external_account_id,
                    job_key=task_key,
                    job_label=task_label,
                    status=status,
                    started_at=started_at,
                    completed_at=completed_at,
                    duration_ms=duration_ms,
                    next_attempt_at=next_attempt_at,
                    backoff_seconds=backoff_seconds,
                    consecutive_failures=consecutive_failures,
                    error_message=error_message,
                    detail=detail,
                    raw_payload=raw_payload,
                ),
                update_task_state=update_task_state,
                lease_owner=owner,
            )
            self._append_scheduler_audit_event(run)
            if (run.raw_payload or {}).get("lease_status") == "lost":
                self._automatic_task_backoffs.pop((external_account_id, task_key), None)
                return False
            return True
        except Exception as exc:
            logger.warning("Failed to record scheduler job run for %s: %s", task_key, exc)
            return False

    def _record_scheduler_lease_unavailable(
        self,
        *,
        external_account_id: str,
        task_key: str,
        task_label: str,
        now: datetime,
    ) -> None:
        self._record_scheduler_job_run(
            external_account_id=external_account_id,
            task_key=task_key,
            task_label=task_label,
            status=SchedulerJobRunStatus.SKIPPED,
            started_at=now,
            completed_at=now,
            detail="Skipped because scheduler task lease could not be acquired.",
            raw_payload={"lease_status": "unavailable"},
            update_task_state=False,
        )

    def _try_acquire_task_lease(
        self,
        *,
        external_account_id: str,
        task_key: str,
        task_label: str,
        now: datetime,
    ) -> SchedulerTaskState | None | object:
        if self._scheduler_task_states is None:
            return None
        owner = f"pid-{os.getpid()}:{uuid4().hex}"
        try:
            lease = self._scheduler_task_states.try_acquire_lease(
                external_account_id=external_account_id,
                job_key=task_key,
                job_label=task_label,
                lease_owner=owner,
                lease_expires_at=now + timedelta(seconds=self._task_lease_ttl_seconds()),
                now=now,
            )
        except Exception as exc:
            logger.warning(
                "Failed to acquire scheduler task lease for %s; task will be skipped: %s",
                task_key,
                exc,
            )
            return _SCHEDULER_LEASE_UNAVAILABLE
        if lease.lease_owner == owner:
            self._active_lease = (external_account_id, task_key, owner)
            return None
        return lease

    def renew_active_lease(self) -> None:
        lease = self._active_lease
        if lease is None:
            return
        account_id, job_key, owner = lease
        # The coordinator's transaction belongs to its worker thread. Renew
        # only the captured attempt from a separate short-lived session.
        with self.session_factory() as session:
            now = datetime.now(timezone.utc)
            SQLAlchemySchedulerJobRunRepository(session).renew_lease(
                external_account_id=account_id, job_key=job_key, lease_owner=owner,
                now=now, lease_expires_at=now + timedelta(seconds=self._task_lease_ttl_seconds()),
            )

    def _release_task_lease(
        self,
        *,
        external_account_id: str,
        task_key: str,
    ) -> None:
        lease = self._active_lease
        if self._scheduler_task_states is None or not lease or lease[:2] != (external_account_id, task_key):
            return
        self._active_lease = None
        owner = lease[2]
        try:
            self._scheduler_task_states.release_lease(
                external_account_id=external_account_id,
                job_key=task_key,
                lease_owner=owner,
            )
        except Exception as exc:
            logger.debug("Failed to release scheduler task lease for %s: %s", task_key, exc)

    def _append_scheduler_audit_event(self, run: SchedulerJobRun) -> None:
        if self._strategy_audit_events is None:
            return
        try:
            self._strategy_audit_events.create_event(
                CreateStrategyAuditEventRequest(
                    emitted_at=run.completed_at or run.started_at,
                    external_account_id=run.external_account_id,
                    mode=ExecutionMode.PAPER,
                    actor="scheduler",
                    source="scheduler",
                    strategy=run.job_key,
                    action="scheduler_lifecycle_advance",
                    run_id=run.id,
                    warning_code=run.status.value
                    if run.status in {SchedulerJobRunStatus.FAILED, SchedulerJobRunStatus.BACKOFF}
                    else None,
                    summary=run.detail or run.error_message,
                    detail=run.error_message,
                    payload={
                        "job_key": run.job_key,
                        "job_label": run.job_label,
                        "status": run.status.value,
                        "consecutive_failures": run.consecutive_failures,
                        "next_attempt_at": run.next_attempt_at.isoformat() if run.next_attempt_at else None,
                    },
                )
            )
        except Exception as exc:
            logger.debug("Failed to append scheduler audit event for %s: %s", run.job_key, exc)

    @staticmethod
    def _scheduler_result_payload(result: object) -> dict | None:
        if result is None:
            return None
        payload: dict[str, object] = {"result_type": type(result).__name__}
        for attr in (
            "positions_synced",
            "synced_orders",
            "created_orders",
            "updated_orders",
            "executed",
            "captured",
            "reviewed",
            "reason",
        ):
            if hasattr(result, attr):
                payload[attr] = getattr(result, attr)
        return payload

    def _task_backoff_delay_seconds(self, consecutive_failures: int) -> int:
        base_seconds = max(
            self.settings.reconciliation_poll_interval_seconds,
            self.settings.longbridge_circuit_breaker_seconds,
        )
        max_seconds = max(
            base_seconds,
            self.settings.reconciliation_account_interval_seconds,
            self.settings.reconciliation_orders_interval_seconds,
            self.settings.reconciliation_working_orders_interval_seconds,
            self.settings.bull_put_strategy.monitor_interval_seconds,
            self.settings.covered_call_strategy.proposal_interval_seconds,
            self.settings.covered_call_strategy.monitor_interval_seconds,
            self.settings.covered_call_strategy.lifecycle_interval_seconds,
        )
        return min(max_seconds, base_seconds * (2 ** max(0, consecutive_failures - 1)))

    def _task_lease_ttl_seconds(self) -> int:
        return max(
            300,
            self.settings.reconciliation_poll_interval_seconds * 4,
            self.settings.longbridge_request_timeout_seconds * 3,
        )

    @staticmethod
    def _should_backoff_for_failure(exc: Exception) -> bool:
        if isinstance(exc, SQLAlchemyError):
            return True
        if not isinstance(exc, LongbridgeIntegrationError):
            return False
        message = str(exc).lower()
        transient_markers = (
            "timed out",
            "timeout",
            "skipping attempt",
            "connectivity failed",
            "client error (connect)",
            "connection refused",
            "connection reset",
            "connection aborted",
            "dns",
            "socket/token",
            "network",
        )
        return any(marker in message for marker in transient_markers)

    @staticmethod
    def _is_due(
        last_attempt_at: datetime | None,
        interval_seconds: int,
        now: datetime,
    ) -> bool:
        if last_attempt_at is None:
            return True
        return (now - last_attempt_at).total_seconds() >= interval_seconds

def parse_config_symbols(value: str) -> list[str]:
    return [symbol.strip().upper() for symbol in value.split(",") if symbol.strip()]


class ReconciliationScheduler:
    def __init__(
        self,
        *,
        coordinator: ReconciliationCoordinator,
        poll_interval_seconds: int,
    ) -> None:
        self.coordinator = coordinator
        self.poll_interval_seconds = poll_interval_seconds
        self._stop_event = asyncio.Event()
        self.heartbeat_at: datetime | None = None

    async def run(self) -> None:
        try:
            while not self._stop_event.is_set():
                # A stalled coordinator must eventually go stale. A timer
                # independent of actual work would mask a hung broker read.
                self.heartbeat_at = datetime.now(timezone.utc)
                try:
                    work = asyncio.create_task(asyncio.to_thread(self.coordinator.run_once))
                    while not work.done():
                        done, _ = await asyncio.wait({work}, timeout=max(1, self.poll_interval_seconds))
                        if not done:
                            try:
                                await asyncio.to_thread(self.coordinator.renew_active_lease)
                            except Exception:
                                logger.exception("Scheduler lease renewal failed.")
                    await work
                except Exception:
                    logger.exception("Automatic reconciliation loop failed.")
                self.heartbeat_at = datetime.now(timezone.utc)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval_seconds)
                except asyncio.TimeoutError:
                    continue
        finally:
            self.heartbeat_at = None

    async def stop(self) -> None:
        self._stop_event.set()
