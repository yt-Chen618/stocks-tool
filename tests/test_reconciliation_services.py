import asyncio
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest
from sqlalchemy.exc import OperationalError

import stocks_tool.application.services.reconciliation as reconciliation_module
from stocks_tool.adapters.brokers.longbridge import LongbridgeIntegrationError
from stocks_tool.application.services.longbridge_integration import (
    LongbridgeIntegrationService,
)
from stocks_tool.application.services.orders import OrderService
from stocks_tool.application.services.reconciliation import ReconciliationCoordinator, ReconciliationScheduler
from stocks_tool.core.config import Settings
from stocks_tool.domain.enums import (
    AccountSnapshotProvenance,
    AssetType,
    BrokerName,
    ExecutionMode,
    MarketEventSeverity,
    MarketEventType,
    OrderSide,
    OrderStatus,
    OrderType,
    ReconciliationStatus,
    SchedulerJobRunStatus,
    SpreadStatus,
    StrategyProposalStatus,
    TimeInForce,
)
from stocks_tool.domain.models import (
    AccountSnapshot,
    BrokerAccount,
    BrokerOrderSnapshot,
    BullPutSpread,
    Execution,
    MarketEvent,
    MarketEventImportResult,
    PositionSnapshot,
    SchedulerJobRun,
    SchedulerTaskState,
)


class FakeSchedulerJobRunRepository:
    def __init__(self) -> None:
        self.runs: list[SchedulerJobRun] = []

    def create_run(
        self, run: SchedulerJobRun, *, update_task_state: bool = True, lease_owner: str | None = None,
    ) -> SchedulerJobRun:
        self.runs.append(run)
        return run

    def list_runs(self, **kwargs) -> list[SchedulerJobRun]:
        return self.runs


class FakeSchedulerTaskStateRepository:
    def __init__(self) -> None:
        self.states: dict[tuple[str | None, str], SchedulerTaskState] = {}

    def get_state(self, *, external_account_id: str | None, job_key: str) -> SchedulerTaskState | None:
        return self.states.get((external_account_id, job_key))

    def list_states(self, **kwargs) -> list[SchedulerTaskState]:
        return list(self.states.values())

    def try_acquire_lease(
        self,
        *,
        external_account_id: str | None,
        job_key: str,
        job_label: str | None,
        lease_owner: str,
        lease_expires_at: datetime,
        now: datetime,
    ) -> SchedulerTaskState:
        key = (external_account_id, job_key)
        state = self.states.get(key)
        if state is None:
            state = SchedulerTaskState(
                external_account_id=external_account_id,
                job_key=job_key,
                job_label=job_label,
            )
        if (
            state.lease_owner
            and state.lease_owner != lease_owner
            and state.lease_expires_at is not None
            and state.lease_expires_at > now
        ):
            self.states[key] = state
            return state
        state = state.model_copy(
            update={
                "job_label": job_label,
                "lease_owner": lease_owner,
                "lease_acquired_at": now,
                "lease_expires_at": lease_expires_at,
            }
        )
        self.states[key] = state
        return state

    def release_lease(self, *, external_account_id: str | None, job_key: str, lease_owner: str) -> SchedulerTaskState | None:
        key = (external_account_id, job_key)
        state = self.states.get(key)
        if state is None:
            return None
        if state.lease_owner == lease_owner:
            state = state.model_copy(
                update={
                    "lease_owner": None,
                    "lease_acquired_at": None,
                    "lease_expires_at": None,
                }
            )
            self.states[key] = state
        return state

    def upsert_from_run(self, run: SchedulerJobRun) -> SchedulerTaskState:
        state = SchedulerTaskState(
            external_account_id=run.external_account_id,
            job_key=run.job_key,
            job_label=run.job_label,
            last_run_id=run.id,
            last_status=run.status,
            last_started_at=run.started_at,
            last_completed_at=run.completed_at,
            next_attempt_at=run.next_attempt_at,
            backoff_seconds=run.backoff_seconds,
            consecutive_failures=run.consecutive_failures,
            error_message=run.error_message,
            detail=run.detail,
        )
        self.states[(run.external_account_id, run.job_key)] = state
        return state


class FakeSchedulerRepository(FakeSchedulerJobRunRepository, FakeSchedulerTaskStateRepository):
    def __init__(self) -> None:
        FakeSchedulerJobRunRepository.__init__(self)
        FakeSchedulerTaskStateRepository.__init__(self)


@pytest.fixture(autouse=True)
def patch_scheduler_repository(monkeypatch):
    repository = FakeSchedulerRepository()
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemySchedulerJobRunRepository",
        lambda session: repository,
    )
    return repository


def build_broker_account() -> BrokerAccount:
    now = datetime(2026, 5, 22, 9, 30, tzinfo=timezone.utc)
    return BrokerAccount(
        id="broker-account-1",
        broker=BrokerName.LONGBRIDGE,
        external_account_id="LBPT10087357",
        display_name="Paper Account",
        base_currency="USD",
        options_level=None,
        is_active=True,
        auto_reconcile_enabled=True,
        account_sync_status=ReconciliationStatus.SUCCESS,
        account_last_sync_attempt_at=None,
        account_last_synced_at=now,
        account_last_sync_error=None,
        orders_sync_status=ReconciliationStatus.SUCCESS,
        orders_last_sync_attempt_at=None,
        orders_last_synced_at=now,
        orders_last_sync_error=None,
        created_at=now,
        updated_at=now,
    )


def build_account_snapshot() -> AccountSnapshot:
    captured_at = datetime(2026, 5, 22, 9, 45, tzinfo=timezone.utc)
    return AccountSnapshot(
        id="snapshot-1",
        broker=BrokerName.LONGBRIDGE,
        account_id="LBPT10087357",
        mode=ExecutionMode.PAPER,
        provenance=AccountSnapshotProvenance.BROKER_SYNC,
        currency="USD",
        cash_balance=Decimal("12000.00"),
        net_liquidation=Decimal("15300.00"),
        buying_power=Decimal("10000.00"),
        positions=[
            PositionSnapshot(
                symbol="UNH.US",
                asset_type=AssetType.STOCK,
                quantity=Decimal("10"),
                average_cost=Decimal("388.35"),
                market_value=Decimal("3833.00"),
                unrealized_pnl=Decimal("-53.50"),
            )
        ],
        captured_at=captured_at,
    )


def build_remote_order() -> BrokerOrderSnapshot:
    submitted_at = datetime(2026, 5, 22, 10, 0, tzinfo=timezone.utc)
    updated_at = datetime(2026, 5, 22, 10, 4, tzinfo=timezone.utc)
    return BrokerOrderSnapshot(
        external_order_id="1241940481017913344",
        symbol="UNH.US",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.DAY,
        mode=ExecutionMode.PAPER,
        status=OrderStatus.SUBMITTED,
        limit_price=Decimal("321.00"),
        stop_price=None,
        executed_quantity=1,
        executed_price=Decimal("320.75"),
        submitted_at=submitted_at,
        updated_at=updated_at,
        raw_payload={"id": "1241940481017913344"},
    )


def build_open_spread(*, last_synced_at: datetime | None = None) -> BullPutSpread:
    now = datetime(2026, 5, 23, 14, 45, tzinfo=timezone.utc)
    return BullPutSpread(
        id="spread-1",
        broker=BrokerName.LONGBRIDGE,
        external_account_id="LBPT10087357",
        mode=ExecutionMode.PAPER,
        underlying_symbol="QQQ.US",
        expiration_date=datetime(2026, 6, 19, tzinfo=timezone.utc).date(),
        contracts=1,
        width=Decimal("3"),
        long_symbol="QQQ260619P467000.US",
        long_strike=Decimal("467"),
        short_symbol="QQQ260619P470000.US",
        short_strike=Decimal("470"),
        status=SpreadStatus.OPEN,
        entry_net_credit=Decimal("1.30"),
        last_synced_at=last_synced_at,
        opened_at=now,
        created_at=now,
        updated_at=now,
    )


def test_sync_blocked_spread_emits_risk_alert_without_monitoring_or_orders() -> None:
    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=Mock(),
        longbridge_adapter=Mock(),
    )
    audit_events = Mock()
    coordinator._strategy_audit_events = audit_events
    spreads = Mock()
    active = build_open_spread(last_synced_at=None)
    spreads.list_spreads.side_effect = lambda *, external_account_id, status, **kwargs: (
        [active] if status == SpreadStatus.OPEN else []
    )

    coordinator._emit_sync_blocked_spread_risk_alert(
        external_account_id="LBPT10087357",
        spreads=spreads,
        now=datetime(2026, 7, 11, 14, 30, tzinfo=timezone.utc),
        intent_ready=True,
        orders_ready=False,
        account_ready=False,
        linkage_ready=False,
    )

    event = audit_events.create_event.call_args.args[0]
    assert event.action == "bull_put_monitor_blocked_sync"
    assert event.warning_code == "bull_put_sync_incomplete_risk_alert"
    assert event.payload["spread_ids"] == [active.id]
    assert event.payload["orders_ready"] is False


def test_reconciliation_scheduler_runs_coordinator_off_event_loop() -> None:
    class BlockingCoordinator:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()

        def run_once(self) -> None:
            self.started.set()
            self.release.wait(timeout=2)

    async def exercise() -> None:
        coordinator = BlockingCoordinator()
        scheduler = ReconciliationScheduler(
            coordinator=coordinator,
            poll_interval_seconds=60,
        )
        task = asyncio.create_task(scheduler.run())
        assert await asyncio.to_thread(coordinator.started.wait, 1)

        loop = asyncio.get_running_loop()
        ticked = asyncio.Event()
        loop.call_soon(ticked.set)
        await asyncio.wait_for(ticked.wait(), timeout=0.2)

        await scheduler.stop()
        coordinator.release.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(exercise())


def test_reconciliation_coordinator_records_successful_scheduler_job_run() -> None:
    scheduler_runs = FakeSchedulerJobRunRepository()
    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=MagicMock(),
        longbridge_adapter=Mock(),
    )
    coordinator._scheduler_job_runs = scheduler_runs
    now = datetime(2026, 6, 15, 14, 30, tzinfo=timezone.utc)

    coordinator._run_account_task(
        external_account_id="LBPT10087357",
        task_key="account-sync",
        task_label="account reconciliation",
        now=now,
        callback=lambda: SimpleNamespace(positions_synced=3),
    )

    assert len(scheduler_runs.runs) == 1
    run = scheduler_runs.runs[0]
    assert run.external_account_id == "LBPT10087357"
    assert run.job_key == "account-sync"
    assert run.status == SchedulerJobRunStatus.SUCCEEDED
    assert run.raw_payload == {"result_type": "SimpleNamespace", "positions_synced": 3}


def test_reconciliation_coordinator_records_backoff_and_skip_scheduler_job_runs() -> None:
    scheduler_runs = FakeSchedulerJobRunRepository()
    coordinator = ReconciliationCoordinator(
        settings=Settings(reconciliation_poll_interval_seconds=30, longbridge_circuit_breaker_seconds=30),
        session_factory=MagicMock(),
        longbridge_adapter=Mock(),
    )
    coordinator._scheduler_job_runs = scheduler_runs
    now = datetime(2026, 6, 15, 14, 30, tzinfo=timezone.utc)

    coordinator._run_account_task(
        external_account_id="LBPT10087357",
        task_key="orders-sync",
        task_label="order reconciliation",
        now=now,
        callback=lambda: (_ for _ in ()).throw(LongbridgeIntegrationError("timed out")),
    )
    coordinator._run_account_task(
        external_account_id="LBPT10087357",
        task_key="orders-sync",
        task_label="order reconciliation",
        now=now,
        callback=lambda: None,
    )

    assert [run.status for run in scheduler_runs.runs] == [
        SchedulerJobRunStatus.BACKOFF,
        SchedulerJobRunStatus.SKIPPED,
    ]
    backoff_run = scheduler_runs.runs[0]
    skipped_run = scheduler_runs.runs[1]
    assert backoff_run.backoff_seconds == 30
    assert backoff_run.next_attempt_at == backoff_run.completed_at + timedelta(seconds=30)
    assert skipped_run.next_attempt_at == backoff_run.next_attempt_at


def test_reconciliation_coordinator_uses_persisted_backoff_state_after_restart() -> None:
    scheduler_runs = FakeSchedulerJobRunRepository()
    task_states = FakeSchedulerTaskStateRepository()
    now = datetime(2026, 6, 15, 14, 30, tzinfo=timezone.utc)
    next_attempt = datetime(2026, 6, 15, 14, 45, tzinfo=timezone.utc)
    task_states.states[("LBPT10087357", "orders-sync")] = SchedulerTaskState(
        external_account_id="LBPT10087357",
        job_key="orders-sync",
        job_label="order reconciliation",
        last_status=SchedulerJobRunStatus.BACKOFF,
        next_attempt_at=next_attempt,
        consecutive_failures=2,
    )
    callback = Mock()
    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=MagicMock(),
        longbridge_adapter=Mock(),
    )
    coordinator._scheduler_job_runs = scheduler_runs
    coordinator._scheduler_task_states = task_states

    coordinator._run_account_task(
        external_account_id="LBPT10087357",
        task_key="orders-sync",
        task_label="order reconciliation",
        now=now,
        callback=callback,
    )

    callback.assert_not_called()
    assert len(scheduler_runs.runs) == 1
    run = scheduler_runs.runs[0]
    assert run.status == SchedulerJobRunStatus.SKIPPED
    assert run.next_attempt_at == next_attempt
    assert run.consecutive_failures == 2


def test_reconciliation_coordinator_skips_when_scheduler_task_lease_is_active() -> None:
    scheduler_runs = FakeSchedulerJobRunRepository()
    task_states = FakeSchedulerTaskStateRepository()
    now = datetime(2026, 6, 15, 14, 30, tzinfo=timezone.utc)
    lease_expires = datetime(2026, 6, 15, 14, 35, tzinfo=timezone.utc)
    task_states.states[("LBPT10087357", "orders-sync")] = SchedulerTaskState(
        external_account_id="LBPT10087357",
        job_key="orders-sync",
        job_label="order reconciliation",
        lease_owner="other-worker",
        lease_acquired_at=now,
        lease_expires_at=lease_expires,
    )
    callback = Mock()
    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=MagicMock(),
        longbridge_adapter=Mock(),
    )
    coordinator._scheduler_job_runs = scheduler_runs
    coordinator._scheduler_task_states = task_states

    coordinator._run_account_task(
        external_account_id="LBPT10087357",
        task_key="orders-sync",
        task_label="order reconciliation",
        now=now,
        callback=callback,
    )

    callback.assert_not_called()
    assert len(scheduler_runs.runs) == 1
    run = scheduler_runs.runs[0]
    assert run.status == SchedulerJobRunStatus.SKIPPED
    assert run.next_attempt_at == lease_expires
    assert run.detail == "Skipped because scheduler task lease is active."


def test_reconciliation_coordinator_fails_closed_when_lease_acquisition_fails() -> None:
    class BrokenSchedulerTaskStateRepository:
        def try_acquire_lease(self, **kwargs):
            raise RuntimeError("scheduler state database unavailable")

    scheduler_runs = FakeSchedulerJobRunRepository()
    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=MagicMock(),
        longbridge_adapter=Mock(),
    )
    coordinator._scheduler_job_runs = scheduler_runs
    task_states = BrokenSchedulerTaskStateRepository()
    coordinator._scheduler_task_states = task_states
    callback = Mock()

    result = coordinator._run_account_task(
        external_account_id="LBPT10087357",
        task_key="orders-sync",
        task_label="order reconciliation",
        now=datetime(2026, 6, 15, 14, 30, tzinfo=timezone.utc),
        callback=callback,
    )

    assert result is False
    callback.assert_not_called()
    assert len(scheduler_runs.runs) == 1
    assert scheduler_runs.runs[0].status == SchedulerJobRunStatus.SKIPPED
    assert scheduler_runs.runs[0].detail == (
        "Skipped because scheduler task lease could not be acquired."
    )
    assert scheduler_runs.runs[0].raw_payload == {"lease_status": "unavailable"}


def test_reconciliation_coordinator_records_spread_read_failure_and_releases_lease() -> None:
    scheduler_runs = FakeSchedulerJobRunRepository()
    task_states = FakeSchedulerTaskStateRepository()
    spreads = Mock()
    spreads.list_spreads.side_effect = RuntimeError("spread read unavailable")
    strategy_service = Mock()
    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=MagicMock(),
        longbridge_adapter=Mock(),
    )
    coordinator._scheduler_job_runs = scheduler_runs
    coordinator._scheduler_task_states = task_states

    ready = coordinator._monitor_due_spreads(
        external_account_id="LBPT10087357",
        spreads=spreads,
        strategy_service=strategy_service,
        now=datetime(2026, 6, 15, 14, 30, tzinfo=timezone.utc),
    )

    assert ready is False
    strategy_service.monitor_spread.assert_not_called()
    state = task_states.states[("LBPT10087357", "bull-put-monitor")]
    assert state.lease_owner is None
    assert len(scheduler_runs.runs) == 1
    assert scheduler_runs.runs[0].status == SchedulerJobRunStatus.FAILED
    assert scheduler_runs.runs[0].detail == (
        "Failed to load bull put spreads for status open."
    )


def test_reconciliation_coordinator_backs_off_transient_spread_read_failure() -> None:
    scheduler_runs = FakeSchedulerJobRunRepository()
    task_states = FakeSchedulerTaskStateRepository()
    spreads = Mock()
    spreads.list_spreads.side_effect = OperationalError(
        "SELECT spreads",
        {},
        RuntimeError("database connection reset"),
    )
    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=MagicMock(),
        longbridge_adapter=Mock(),
    )
    coordinator._scheduler_job_runs = scheduler_runs
    coordinator._scheduler_task_states = task_states
    now = datetime(2026, 6, 15, 14, 30, tzinfo=timezone.utc)

    ready = coordinator._monitor_due_spreads(
        external_account_id="LBPT10087357",
        spreads=spreads,
        strategy_service=Mock(),
        now=now,
    )

    assert ready is False
    assert scheduler_runs.runs[0].status == SchedulerJobRunStatus.BACKOFF
    assert scheduler_runs.runs[0].backoff_seconds is not None
    assert scheduler_runs.runs[0].next_attempt_at is not None
    assert task_states.states[("LBPT10087357", "bull-put-monitor")].lease_owner is None


def test_reconciliation_coordinator_active_monitor_lease_blocks_new_entry_readiness() -> None:
    scheduler_runs = FakeSchedulerJobRunRepository()
    task_states = FakeSchedulerTaskStateRepository()
    now = datetime(2026, 6, 15, 14, 30, tzinfo=timezone.utc)
    task_states.states[("LBPT10087357", "bull-put-monitor")] = SchedulerTaskState(
        external_account_id="LBPT10087357",
        job_key="bull-put-monitor",
        job_label="bull put monitor",
        lease_owner="other-worker",
        lease_acquired_at=now,
        lease_expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
    )
    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=MagicMock(),
        longbridge_adapter=Mock(),
    )
    coordinator._scheduler_job_runs = scheduler_runs
    coordinator._scheduler_task_states = task_states
    strategy_service = Mock()

    ready = coordinator._monitor_due_spreads(
        external_account_id="LBPT10087357",
        spreads=Mock(),
        strategy_service=strategy_service,
        now=now,
    )

    assert ready is False
    strategy_service.monitor_spread.assert_not_called()
    assert scheduler_runs.runs[0].status == SchedulerJobRunStatus.SKIPPED
    assert scheduler_runs.runs[0].detail == "Skipped because scheduler task lease is active."
    assert task_states.states[("LBPT10087357", "bull-put-monitor")].lease_owner == "other-worker"


def test_reconciliation_coordinator_blocks_new_entry_after_spread_read_failure(monkeypatch) -> None:
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    broker_account = build_broker_account().model_copy(
        update={
            "account_last_sync_attempt_at": None,
            "orders_last_sync_attempt_at": None,
        }
    )
    broker_accounts = Mock()
    broker_accounts.list_broker_accounts.return_value = [broker_account]
    account_service = Mock()
    account_service.sync_account.return_value = SimpleNamespace()
    orders = Mock()
    orders.has_working_orders.return_value = False
    order_service = Mock()
    order_service.reconcile_unresolved_intents.return_value = SimpleNamespace()
    order_service.sync_today_orders.return_value = SimpleNamespace()
    order_service.has_unresolved_intents.return_value = False
    spreads = Mock()
    spreads.list_spreads.side_effect = RuntimeError("spread read unavailable")
    strategy_service = Mock()

    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBrokerAccountRepository",
        lambda session: broker_accounts,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyAccountSnapshotRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyOrderRepository",
        lambda session: orders,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyExecutionRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyTradePlanRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBullPutSpreadRepository",
        lambda session: spreads,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyPreOpenAssessmentRunRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyMarketEventRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyStrategyExperimentRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "BullPutStrategyService",
        lambda **kwargs: strategy_service,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "CoveredCallStrategyService",
        lambda **kwargs: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "LongbridgeIntegrationService",
        lambda **kwargs: account_service,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "OrderService",
        lambda **kwargs: order_service,
    )

    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()

    strategy_service.monitor_spread.assert_not_called()
    strategy_service.run_entry_scan.assert_not_called()
    runs = coordinator._scheduler_job_runs.runs
    monitor_runs = [run for run in runs if run.job_key == "bull-put-monitor"]
    assert monitor_runs[-1].status == SchedulerJobRunStatus.FAILED


def patch_covered_call_reconciliation_dependencies(
    monkeypatch,
    *,
    broker_accounts: Mock,
    orders: Mock,
    experiments: Mock,
    covered_call_service: Mock,
) -> None:
    order_service = Mock()
    account_service = Mock()
    order_service.reconcile_unresolved_intents.return_value = SimpleNamespace()
    order_service.has_unresolved_intents.return_value = False
    account_service.sync_account.return_value = SimpleNamespace()
    class FakeCoveredCallStrategyService:
        strategy_id = "covered_call_v1"
        open_proposal_actions = {"sell_covered_call", "roll_covered_call"}

        def __new__(cls, **kwargs):
            return covered_call_service

    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBrokerAccountRepository",
        lambda session: broker_accounts,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyAccountSnapshotRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyOrderRepository",
        lambda session: orders,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyExecutionRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyTradePlanRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBullPutSpreadRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyPreOpenAssessmentRunRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyMarketEventRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyStrategyExperimentRepository",
        lambda session: experiments,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "CoveredCallStrategyService",
        FakeCoveredCallStrategyService,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "OrderService",
        lambda **kwargs: order_service,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "LongbridgeIntegrationService",
        lambda **kwargs: account_service,
    )


def test_sync_account_marks_syncing_then_success() -> None:
    adapter = Mock()
    broker_accounts = Mock()
    account_snapshots = Mock()
    broker_account = build_broker_account()
    snapshot = build_account_snapshot()
    broker_accounts.get_by_external_account_id.return_value = broker_account
    adapter.build_account_snapshot.return_value = snapshot
    account_snapshots.create_account_snapshot.return_value = snapshot
    service = LongbridgeIntegrationService(
        adapter=adapter,
        broker_accounts=broker_accounts,
        account_snapshots=account_snapshots,
    )

    result = service.sync_account(
        external_account_id=broker_account.external_account_id,
        mode=ExecutionMode.PAPER,
    )

    assert result.snapshot_id == "snapshot-1"
    assert broker_accounts.update_account_sync_state.call_count == 2
    first_call = broker_accounts.update_account_sync_state.call_args_list[0]
    second_call = broker_accounts.update_account_sync_state.call_args_list[1]
    assert first_call.args[0] == broker_account.external_account_id
    assert first_call.kwargs["status"] == ReconciliationStatus.SYNCING
    assert second_call.kwargs["status"] == ReconciliationStatus.SUCCESS
    assert second_call.kwargs["synced_at"] == snapshot.captured_at
    create_call = account_snapshots.create_account_snapshot.call_args
    assert create_call.kwargs["provenance"] is AccountSnapshotProvenance.BROKER_SYNC
    assert create_call.args[0].mode is ExecutionMode.PAPER


def test_sync_account_marks_error_on_failure() -> None:
    adapter = Mock()
    broker_accounts = Mock()
    account_snapshots = Mock()
    broker_account = build_broker_account()
    broker_accounts.get_by_external_account_id.return_value = broker_account
    adapter.build_account_snapshot.side_effect = RuntimeError("quote bridge offline")
    service = LongbridgeIntegrationService(
        adapter=adapter,
        broker_accounts=broker_accounts,
        account_snapshots=account_snapshots,
    )

    try:
        service.sync_account(
            external_account_id=broker_account.external_account_id,
            mode=ExecutionMode.PAPER,
        )
    except RuntimeError as exc:
        assert str(exc) == "quote bridge offline"
    else:
        raise AssertionError("Expected sync_account to re-raise the adapter failure.")

    second_call = broker_accounts.update_account_sync_state.call_args_list[1]
    assert second_call.kwargs["status"] == ReconciliationStatus.ERROR
    assert second_call.kwargs["error"] == "quote bridge offline"


@pytest.mark.parametrize(
    ("update", "message"),
    [
        ({"account_id": "different-account"}, "different account"),
        ({"mode": ExecutionMode.LIVE}, "different execution mode"),
        ({"captured_at": datetime(2030, 1, 1, tzinfo=timezone.utc)}, "future"),
    ],
)
def test_sync_account_rejects_untrusted_snapshot_identity_before_persist(
    update: dict,
    message: str,
) -> None:
    adapter = Mock()
    broker_accounts = Mock()
    account_snapshots = Mock()
    broker_account = build_broker_account()
    broker_accounts.get_by_external_account_id.return_value = broker_account
    adapter.build_account_snapshot.return_value = build_account_snapshot().model_copy(update=update)
    service = LongbridgeIntegrationService(
        adapter=adapter,
        broker_accounts=broker_accounts,
        account_snapshots=account_snapshots,
    )

    with pytest.raises(ValueError, match=message):
        service.sync_account(
            external_account_id=broker_account.external_account_id,
            mode=ExecutionMode.PAPER,
        )

    account_snapshots.create_account_snapshot.assert_not_called()
    assert broker_accounts.update_account_sync_state.call_args_list[-1].kwargs["status"] == ReconciliationStatus.ERROR


def test_sync_today_orders_marks_syncing_then_success() -> None:
    broker_accounts = Mock()
    trade_plans = Mock()
    orders = Mock()
    executions = Mock()
    adapter = Mock()
    broker_account = build_broker_account()
    remote_order = build_remote_order()
    broker_accounts.get_by_external_account_id.return_value = broker_account
    adapter.list_today_orders.return_value = [remote_order]
    orders.get_by_external_order_id.return_value = None
    orders.create_order.side_effect = lambda order: order
    executions.get_by_external_execution_id.return_value = None
    service = OrderService(
        settings=Settings(),
        broker_accounts=broker_accounts,
        trade_plans=trade_plans,
        orders=orders,
        executions=executions,
        longbridge_adapter=adapter,
    )

    result = service.sync_today_orders(
        external_account_id=broker_account.external_account_id,
        mode=ExecutionMode.PAPER,
    )

    assert result.synced_orders == 1
    assert result.created_orders == 1
    assert broker_accounts.update_orders_sync_state.call_count == 2
    assert executions.upsert_execution.call_count == 1
    first_call = broker_accounts.update_orders_sync_state.call_args_list[0]
    second_call = broker_accounts.update_orders_sync_state.call_args_list[1]
    assert first_call.kwargs["status"] == ReconciliationStatus.SYNCING
    assert second_call.kwargs["status"] == ReconciliationStatus.SUCCESS
    assert second_call.kwargs["synced_at"] is not None
    execution_arg = executions.upsert_execution.call_args.args[0]
    assert isinstance(execution_arg, Execution)
    assert execution_arg.quantity == 1
    assert execution_arg.price == Decimal("320.75")


def test_sync_today_orders_imports_option_contract_metadata_from_symbol() -> None:
    broker_accounts = Mock()
    trade_plans = Mock()
    orders = Mock()
    executions = Mock()
    adapter = Mock()
    broker_account = build_broker_account()
    remote_order = build_remote_order().model_copy(update={"symbol": "UNH260717C430000.US"})
    broker_accounts.get_by_external_account_id.return_value = broker_account
    adapter.list_today_orders.return_value = [remote_order]
    orders.get_by_external_order_id.return_value = None
    orders.create_order.side_effect = lambda order: order
    executions.get_by_external_execution_id.return_value = None
    service = OrderService(
        settings=Settings(),
        broker_accounts=broker_accounts,
        trade_plans=trade_plans,
        orders=orders,
        executions=executions,
        longbridge_adapter=adapter,
    )

    service.sync_today_orders(
        external_account_id=broker_account.external_account_id,
        mode=ExecutionMode.PAPER,
    )

    imported = orders.create_order.call_args.args[0]
    assert imported.asset_type == AssetType.OPTION
    assert imported.option_contract is not None
    assert imported.option_contract.underlying_symbol == "UNH.US"
    assert imported.option_contract.expiration_date.isoformat() == "2026-07-17"
    assert imported.option_contract.strike == Decimal("430")
    assert imported.option_contract.right.value == "call"


def test_sync_today_orders_marks_error_on_failure() -> None:
    broker_accounts = Mock()
    trade_plans = Mock()
    orders = Mock()
    executions = Mock()
    adapter = Mock()
    broker_account = build_broker_account()
    broker_accounts.get_by_external_account_id.return_value = broker_account
    adapter.list_today_orders.side_effect = RuntimeError("trade bridge offline")
    service = OrderService(
        settings=Settings(),
        broker_accounts=broker_accounts,
        trade_plans=trade_plans,
        orders=orders,
        executions=executions,
        longbridge_adapter=adapter,
    )

    try:
        service.sync_today_orders(
            external_account_id=broker_account.external_account_id,
            mode=ExecutionMode.PAPER,
        )
    except RuntimeError as exc:
        assert str(exc) == "trade bridge offline"
    else:
        raise AssertionError("Expected sync_today_orders to re-raise the adapter failure.")

    second_call = broker_accounts.update_orders_sync_state.call_args_list[1]
    assert second_call.kwargs["status"] == ReconciliationStatus.ERROR
    assert second_call.kwargs["error"] == "trade bridge offline"


def test_reconciliation_coordinator_monitors_due_bull_put_spreads(monkeypatch) -> None:
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    broker_accounts = Mock()
    account_snapshots = Mock()
    orders = Mock()
    executions = Mock()
    trade_plans = Mock()
    spreads = Mock()
    pre_open_runs = Mock()
    strategy_service = Mock()
    covered_call_service = Mock()
    account_service = Mock()
    order_service = Mock()
    events: list[str] = []
    account_service.sync_account.side_effect = lambda **kwargs: events.append("account-sync") or SimpleNamespace()
    order_service.reconcile_unresolved_intents.side_effect = (
        lambda *args, **kwargs: events.append("intent-reconcile") or SimpleNamespace()
    )
    order_service.sync_today_orders.side_effect = lambda **kwargs: events.append("orders-sync") or SimpleNamespace()
    order_service.has_unresolved_intents.return_value = False
    strategy_service.monitor_spread.side_effect = lambda *args, **kwargs: events.append("bull-put-monitor")
    strategy_service.run_entry_scan.side_effect = lambda **kwargs: events.append("bull-put-scan")
    covered_call_service.reconcile_pending_lifecycle.side_effect = (
        lambda **kwargs: events.append("covered-call-lifecycle")
    )

    broker_account = build_broker_account().model_copy(
        update={
            "account_last_sync_attempt_at": None,
            "orders_last_sync_attempt_at": None,
        }
    )
    broker_accounts.list_broker_accounts.return_value = [broker_account]
    orders.list_orders.return_value = []
    spreads.list_spreads.side_effect = [
        [build_open_spread(last_synced_at=None)],
        [],
        [],
    ]

    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBrokerAccountRepository",
        lambda session: broker_accounts,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyAccountSnapshotRepository",
        lambda session: account_snapshots,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyOrderRepository",
        lambda session: orders,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyExecutionRepository",
        lambda session: executions,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyTradePlanRepository",
        lambda session: trade_plans,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBullPutSpreadRepository",
        lambda session: spreads,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyPreOpenAssessmentRunRepository",
        lambda session: pre_open_runs,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "BullPutStrategyService",
        lambda **kwargs: strategy_service,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "CoveredCallStrategyService",
        lambda **kwargs: covered_call_service,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "LongbridgeIntegrationService",
        lambda **kwargs: account_service,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "OrderService",
        lambda **kwargs: order_service,
    )

    settings = Settings(
        covered_call_strategy={"auto_lifecycle_enabled": True},
    )
    coordinator = ReconciliationCoordinator(
        settings=settings,
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()

    assert events[:6] == [
        "intent-reconcile",
        "orders-sync",
        "account-sync",
        "bull-put-monitor",
        "covered-call-lifecycle",
        "bull-put-scan",
    ]

    strategy_service.capture_pre_open_run.assert_called_once()
    strategy_service.review_pre_open_run.assert_called_once()
    strategy_service.run_entry_scan.assert_called_once()
    strategy_service.run_review.assert_called_once()
    scan_call = strategy_service.run_entry_scan.call_args
    strategy_service.monitor_spread.assert_called_once()
    monitor_call = strategy_service.monitor_spread.call_args
    assert strategy_service.method_calls[:6] == [
        call.relink_reconciled_order_intents(
            external_account_id="LBPT10087357",
            mode=ExecutionMode.PAPER,
        ),
        call.monitor_spread("spread-1", as_of=monitor_call.kwargs["as_of"]),
        call.run_entry_scan(
            external_account_id="LBPT10087357",
            mode=ExecutionMode.PAPER,
            as_of=scan_call.kwargs["as_of"],
        ),
        call.run_review(
            external_account_id="LBPT10087357",
            mode=ExecutionMode.PAPER,
            as_of=scan_call.kwargs["as_of"],
        ),
        call.capture_pre_open_run(
            external_account_id="LBPT10087357",
            as_of=scan_call.kwargs["as_of"],
            automatic=True,
        ),
        call.review_pre_open_run(
            external_account_id="LBPT10087357",
            as_of=scan_call.kwargs["as_of"],
        ),
    ]
    assert scan_call.kwargs["external_account_id"] == "LBPT10087357"


def test_scheduler_same_day_option_gate_emits_critical_alert_and_deduplicates() -> None:
    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=MagicMock(),
        longbridge_adapter=Mock(),
    )
    audit_events = Mock()
    audit_events.list_events.return_value = []
    coordinator._strategy_audit_events = audit_events
    now = datetime(2026, 5, 29, 15, 0, tzinfo=timezone.utc)
    snapshot = build_account_snapshot().model_copy(
        update={
            "captured_at": now,
            "positions": [
                PositionSnapshot(
                    symbol="UNH260529C105000.US",
                    asset_type=AssetType.STOCK,
                    quantity=Decimal("-1"),
                    average_cost=Decimal("1.20"),
                    market_value=Decimal("-120"),
                    unrealized_pnl=Decimal("0"),
                )
            ],
        }
    )

    assert coordinator._guard_same_day_option_positions(snapshot=snapshot, now=now) is True
    warning = audit_events.create_event.call_args.args[0]
    assert warning.warning_code == "same_day_option_position_requires_manual_action"
    assert warning.payload["severity"] == "critical"
    assert warning.payload["manual_action_required"] is True

    audit_events.list_events.return_value = [
        SimpleNamespace(
            warning_code="same_day_option_position_requires_manual_action",
            emitted_at=now,
            payload={"position_fingerprint": warning.payload["position_fingerprint"]},
        )
    ]
    assert coordinator._guard_same_day_option_positions(snapshot=snapshot, now=now) is True
    assert audit_events.create_event.call_count == 1

    next_session = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)
    next_snapshot = snapshot.model_copy(
        update={
            "captured_at": next_session,
            "positions": [
                snapshot.positions[0].model_copy(
                    update={"symbol": "UNH260601C105000.US"}
                )
            ],
        }
    )
    assert coordinator._guard_same_day_option_positions(
        snapshot=next_snapshot,
        now=next_session,
    ) is True
    assert audit_events.create_event.call_count == 2


def test_reconciliation_coordinator_never_runs_zero_dte_lottery_execution_scan(monkeypatch) -> None:
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    now = datetime.now(timezone.utc)
    broker_account = build_broker_account().model_copy(
        update={
            "account_last_sync_attempt_at": now,
            "orders_last_sync_attempt_at": now,
        }
    )
    broker_accounts = Mock()
    broker_accounts.list_broker_accounts.return_value = [broker_account]
    orders = Mock()
    orders.list_orders.return_value = []
    zero_dte_service = Mock()

    class FakeZeroDteLotteryStrategyService:
        def __new__(cls, **kwargs):
            return zero_dte_service

    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBrokerAccountRepository",
        lambda session: broker_accounts,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyAccountSnapshotRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyOrderRepository",
        lambda session: orders,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyExecutionRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyTradePlanRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBullPutSpreadRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBullPutStrategyRuntimeRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyPreOpenAssessmentRunRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyMarketEventRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyStrategyExperimentRepository",
        lambda session: Mock(),
    )
    monkeypatch.setattr(
        reconciliation_module,
        "ZeroDteLotteryStrategyService",
        FakeZeroDteLotteryStrategyService,
    )

    settings = Settings(
        bull_put_strategy={"enabled": False},
        covered_call_strategy={"enabled": False},
        zero_dte_lottery_strategy={
            "enabled": True,
            "auto_execute_enabled": True,
            "scan_interval_seconds": 60,
        },
    )
    coordinator = ReconciliationCoordinator(
        settings=settings,
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()

    zero_dte_service.run_scan.assert_not_called()


def test_reconciliation_coordinator_imports_configured_market_event_csv(
    monkeypatch,
    tmp_path,
) -> None:
    csv_path = tmp_path / "events.csv"
    csv_path.write_text(
        "symbol,event_type,title,scheduled_at,severity,source\n"
        "UNH.US,earnings,UNH earnings,2026-06-01T13:30:00Z,high,manual\n",
        encoding="utf-8",
    )
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    broker_accounts = Mock()
    broker_accounts.list_broker_accounts.return_value = []
    market_events = Mock()
    market_events.list_events.return_value = []
    market_events.create_event.side_effect = lambda request: MarketEvent(
        id="event-1",
        symbol=request.symbol,
        event_type=request.event_type,
        title=request.title,
        scheduled_at=request.scheduled_at,
        source=request.source,
        severity=request.severity,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )

    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBrokerAccountRepository",
        lambda session: broker_accounts,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyMarketEventRepository",
        lambda session: market_events,
    )

    coordinator = ReconciliationCoordinator(
        settings=Settings(
            market_event_auto_import_enabled=True,
            market_event_import_csv_path=str(csv_path),
            bull_put_strategy={"enabled": False},
        ),
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()
    coordinator.run_once()

    market_events.create_event.assert_called_once()
    request = market_events.create_event.call_args.args[0]
    assert request.symbol == "UNH.US"
    assert request.event_type == MarketEventType.EARNINGS
    assert request.severity == MarketEventSeverity.HIGH


def test_reconciliation_coordinator_imports_configured_market_event_provider(
    monkeypatch,
) -> None:
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    broker_accounts = Mock()
    broker_accounts.list_broker_accounts.return_value = []
    market_events = Mock()
    provider_requests = []

    class FakeProviderIngestionService:
        def __init__(self, **kwargs) -> None:
            pass

        def import_from_provider(self, request):
            provider_requests.append(request)
            return MarketEventImportResult(requested=1, created=1, skipped_duplicates=0, events=[])

    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBrokerAccountRepository",
        lambda session: broker_accounts,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyMarketEventRepository",
        lambda session: market_events,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "MarketEventProviderIngestionService",
        FakeProviderIngestionService,
    )

    coordinator = ReconciliationCoordinator(
        settings=Settings(
            market_event_provider_auto_import_enabled=True,
            market_event_provider="fmp",
            market_event_provider_symbols="UNH.US",
            market_event_provider_lookahead_days=14,
            bull_put_strategy={"enabled": False},
        ),
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()
    coordinator.run_once()

    assert len(provider_requests) == 1
    request = provider_requests[0]
    assert request.provider == "fmp"
    assert request.symbols == ["UNH.US"]
    assert (request.end - request.start).days == 14


def test_reconciliation_coordinator_runs_covered_call_proposal_scan_when_enabled(monkeypatch) -> None:
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    now = datetime.now(timezone.utc)
    broker_account = build_broker_account().model_copy(
        update={
            "account_last_sync_attempt_at": None,
            "orders_last_sync_attempt_at": None,
        }
    )
    broker_accounts = Mock()
    broker_accounts.list_broker_accounts.return_value = [broker_account]
    orders = Mock()
    orders.list_orders.return_value = []
    experiments = Mock()
    experiments.list_proposals.return_value = []
    covered_call_service = Mock()

    patch_covered_call_reconciliation_dependencies(
        monkeypatch,
        broker_accounts=broker_accounts,
        orders=orders,
        experiments=experiments,
        covered_call_service=covered_call_service,
    )

    coordinator = ReconciliationCoordinator(
        settings=Settings(
            bull_put_strategy={"enabled": False},
            covered_call_strategy={"auto_propose_enabled": True, "proposal_interval_seconds": 60},
        ),
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()
    coordinator.run_once()

    covered_call_service.create_proposal.assert_called_once()
    proposal_call = covered_call_service.create_proposal.call_args
    assert proposal_call.kwargs["external_account_id"] == "LBPT10087357"
    assert proposal_call.kwargs["mode"] == ExecutionMode.PAPER
    assert proposal_call.kwargs["as_of"] is not None
    experiments.list_proposals.assert_any_call(
        external_account_id="LBPT10087357",
        strategy_id="covered_call_v1",
        statuses=(
            StrategyProposalStatus.PENDING,
            StrategyProposalStatus.APPROVED,
            StrategyProposalStatus.EXECUTED,
        ),
        mode=ExecutionMode.PAPER,
        proposed_actions={"sell_covered_call", "roll_covered_call"},
        limit=None,
    )


def test_reconciliation_coordinator_skips_covered_call_scan_with_active_proposal(monkeypatch) -> None:
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    now = datetime.now(timezone.utc)
    broker_account = build_broker_account().model_copy(
        update={
            "account_last_sync_attempt_at": now,
            "orders_last_sync_attempt_at": now,
        }
    )
    broker_accounts = Mock()
    broker_accounts.list_broker_accounts.return_value = [broker_account]
    orders = Mock()
    orders.list_orders.return_value = []
    active_proposal = Mock()
    active_proposal.proposed_action = "sell_covered_call"
    experiments = Mock()
    experiments.list_proposals.return_value = [active_proposal]
    covered_call_service = Mock()

    patch_covered_call_reconciliation_dependencies(
        monkeypatch,
        broker_accounts=broker_accounts,
        orders=orders,
        experiments=experiments,
        covered_call_service=covered_call_service,
    )

    coordinator = ReconciliationCoordinator(
        settings=Settings(
            bull_put_strategy={"enabled": False},
            covered_call_strategy={"auto_propose_enabled": True, "proposal_interval_seconds": 60},
        ),
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()
    coordinator.run_once()

    covered_call_service.create_proposal.assert_not_called()


def test_reconciliation_coordinator_monitors_executed_covered_calls_when_enabled(monkeypatch) -> None:
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    now = datetime.now(timezone.utc)
    broker_account = build_broker_account().model_copy(
        update={
            "account_last_sync_attempt_at": None,
            "orders_last_sync_attempt_at": None,
        }
    )
    broker_accounts = Mock()
    broker_accounts.list_broker_accounts.return_value = [broker_account]
    orders = Mock()
    orders.list_orders.return_value = []
    proposal = Mock()
    proposal.id = "proposal-1"
    proposal.proposed_action = "sell_covered_call"
    experiments = Mock()
    experiments.list_proposals.return_value = [proposal]
    covered_call_service = Mock()

    patch_covered_call_reconciliation_dependencies(
        monkeypatch,
        broker_accounts=broker_accounts,
        orders=orders,
        experiments=experiments,
        covered_call_service=covered_call_service,
    )

    coordinator = ReconciliationCoordinator(
        settings=Settings(
            bull_put_strategy={"enabled": False},
            covered_call_strategy={"auto_monitor_enabled": True, "monitor_interval_seconds": 60},
        ),
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()
    coordinator.run_once()

    covered_call_service.monitor_proposal.assert_called_once()
    monitor_call = covered_call_service.monitor_proposal.call_args
    assert monitor_call.args[0] == "proposal-1"
    assert monitor_call.kwargs["as_of"] is not None
    assert monitor_call.kwargs["record_signal"] is True
    experiments.list_proposals.assert_called_once_with(
        external_account_id="LBPT10087357",
        strategy_id="covered_call_v1",
        status=StrategyProposalStatus.EXECUTED,
        mode=ExecutionMode.PAPER,
        proposed_actions={"sell_covered_call", "roll_covered_call"},
        limit=None,
    )


def test_reconciliation_coordinator_reconciles_covered_call_lifecycle_when_enabled(monkeypatch) -> None:
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    now = datetime.now(timezone.utc)
    broker_account = build_broker_account().model_copy(
        update={
            "account_last_sync_attempt_at": None,
            "orders_last_sync_attempt_at": None,
        }
    )
    broker_accounts = Mock()
    broker_accounts.list_broker_accounts.return_value = [broker_account]
    orders = Mock()
    orders.list_orders.return_value = []
    experiments = Mock()
    covered_call_service = Mock()

    patch_covered_call_reconciliation_dependencies(
        monkeypatch,
        broker_accounts=broker_accounts,
        orders=orders,
        experiments=experiments,
        covered_call_service=covered_call_service,
    )

    coordinator = ReconciliationCoordinator(
        settings=Settings(
            bull_put_strategy={"enabled": False},
            covered_call_strategy={"auto_lifecycle_enabled": True, "lifecycle_interval_seconds": 60},
        ),
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()
    coordinator.run_once()

    covered_call_service.reconcile_pending_lifecycle.assert_called_once()
    lifecycle_call = covered_call_service.reconcile_pending_lifecycle.call_args
    assert lifecycle_call.kwargs["external_account_id"] == "LBPT10087357"
    assert lifecycle_call.kwargs["as_of"] is not None


def test_reconciliation_coordinator_skips_recently_monitored_spreads(monkeypatch) -> None:
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    broker_accounts = Mock()
    account_snapshots = Mock()
    orders = Mock()
    executions = Mock()
    trade_plans = Mock()
    spreads = Mock()
    pre_open_runs = Mock()
    strategy_service = Mock()
    order_service = Mock()
    account_service = Mock()
    order_service.reconcile_unresolved_intents.return_value = SimpleNamespace()
    order_service.has_unresolved_intents.return_value = False
    account_service.sync_account.return_value = SimpleNamespace()

    now = datetime.now(timezone.utc)
    broker_account = build_broker_account().model_copy(
        update={
            "account_last_sync_attempt_at": None,
            "orders_last_sync_attempt_at": None,
        }
    )
    broker_accounts.list_broker_accounts.return_value = [broker_account]
    orders.list_orders.return_value = []
    spreads.list_spreads.side_effect = [
        [build_open_spread(last_synced_at=now)],
        [],
        [],
    ]

    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBrokerAccountRepository",
        lambda session: broker_accounts,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyAccountSnapshotRepository",
        lambda session: account_snapshots,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyOrderRepository",
        lambda session: orders,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyExecutionRepository",
        lambda session: executions,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyTradePlanRepository",
        lambda session: trade_plans,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBullPutSpreadRepository",
        lambda session: spreads,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyPreOpenAssessmentRunRepository",
        lambda session: pre_open_runs,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "BullPutStrategyService",
        lambda **kwargs: strategy_service,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "OrderService",
        lambda **kwargs: order_service,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "LongbridgeIntegrationService",
        lambda **kwargs: account_service,
    )

    settings = Settings()
    coordinator = ReconciliationCoordinator(
        settings=settings,
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()

    strategy_service.capture_pre_open_run.assert_called_once()
    strategy_service.review_pre_open_run.assert_called_once()
    strategy_service.run_entry_scan.assert_called_once()
    strategy_service.run_review.assert_called_once()
    strategy_service.monitor_spread.assert_not_called()


def test_reconciliation_coordinator_backs_off_transient_longbridge_strategy_failures(monkeypatch) -> None:
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    broker_accounts = Mock()
    account_snapshots = Mock()
    orders = Mock()
    executions = Mock()
    trade_plans = Mock()
    spreads = Mock()
    pre_open_runs = Mock()
    strategy_service = Mock()

    now = datetime.now(timezone.utc)
    broker_account = build_broker_account().model_copy(
        update={
            "account_last_sync_attempt_at": now,
            "orders_last_sync_attempt_at": now,
        }
    )
    broker_accounts.list_broker_accounts.return_value = [broker_account]
    orders.list_orders.return_value = []
    spreads.list_spreads.return_value = []
    strategy_service.capture_pre_open_run.side_effect = LongbridgeIntegrationError(
        "Longbridge timed out while trying to load quote for 'SPY.US' after 6s."
    )

    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBrokerAccountRepository",
        lambda session: broker_accounts,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyAccountSnapshotRepository",
        lambda session: account_snapshots,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyOrderRepository",
        lambda session: orders,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyExecutionRepository",
        lambda session: executions,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyTradePlanRepository",
        lambda session: trade_plans,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBullPutSpreadRepository",
        lambda session: spreads,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyPreOpenAssessmentRunRepository",
        lambda session: pre_open_runs,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "BullPutStrategyService",
        lambda **kwargs: strategy_service,
    )

    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()
    coordinator.run_once()

    assert strategy_service.capture_pre_open_run.call_count == 1
    strategy_service.review_pre_open_run.assert_called()
    assert strategy_service.review_pre_open_run.call_count == 2


def test_reconciliation_coordinator_backs_off_remaining_spread_monitors_after_transient_failure(
    monkeypatch,
) -> None:
    session_factory = MagicMock()
    session_factory.return_value.__enter__.return_value = object()
    session_factory.return_value.__exit__.return_value = False

    broker_accounts = Mock()
    account_snapshots = Mock()
    orders = Mock()
    executions = Mock()
    trade_plans = Mock()
    spreads = Mock()
    pre_open_runs = Mock()
    strategy_service = Mock()
    order_service = Mock()
    account_service = Mock()
    order_service.reconcile_unresolved_intents.return_value = SimpleNamespace()
    order_service.has_unresolved_intents.return_value = False
    account_service.sync_account.return_value = SimpleNamespace()

    now = datetime.now(timezone.utc)
    broker_account = build_broker_account().model_copy(
        update={
            "account_last_sync_attempt_at": None,
            "orders_last_sync_attempt_at": None,
        }
    )
    broker_accounts.list_broker_accounts.return_value = [broker_account]
    orders.list_orders.return_value = []
    spreads.list_spreads.return_value = [
        build_open_spread(last_synced_at=None),
        build_open_spread(last_synced_at=None).model_copy(update={"id": "spread-2"}),
    ]
    strategy_service.monitor_spread.side_effect = LongbridgeIntegrationError(
        "Longbridge timed out while trying to load quote for 'QQQ.US' after 6s."
    )

    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBrokerAccountRepository",
        lambda session: broker_accounts,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyAccountSnapshotRepository",
        lambda session: account_snapshots,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyOrderRepository",
        lambda session: orders,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyExecutionRepository",
        lambda session: executions,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyTradePlanRepository",
        lambda session: trade_plans,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyBullPutSpreadRepository",
        lambda session: spreads,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "SQLAlchemyPreOpenAssessmentRunRepository",
        lambda session: pre_open_runs,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "BullPutStrategyService",
        lambda **kwargs: strategy_service,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "OrderService",
        lambda **kwargs: order_service,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "LongbridgeIntegrationService",
        lambda **kwargs: account_service,
    )

    coordinator = ReconciliationCoordinator(
        settings=Settings(),
        session_factory=session_factory,
        longbridge_adapter=Mock(),
    )

    coordinator.run_once()
    coordinator.run_once()

    assert strategy_service.monitor_spread.call_count == 1


def test_backoff_starts_after_a_slow_failure_for_account_and_monitor():
    coordinator = ReconciliationCoordinator(settings=Settings(), session_factory=MagicMock(), longbridge_adapter=Mock())
    runs = FakeSchedulerJobRunRepository()
    coordinator._scheduler_job_runs = runs
    began = datetime.now(timezone.utc) - timedelta(minutes=5)
    failed = Mock(side_effect=LongbridgeIntegrationError("timed out"))
    assert not coordinator._run_account_task(
        external_account_id="LBPT10087357", task_key="orders-sync",
        task_label="order sync", now=began, callback=failed,
    )
    spreads = Mock()
    spreads.list_spreads.side_effect = LongbridgeIntegrationError("timed out")
    assert not coordinator._monitor_due_spreads(
        external_account_id="LBPT10087357", spreads=spreads, strategy_service=Mock(), now=began,
    )
    assert len(runs.runs) == 2
    for run in runs.runs:
        assert run.status == SchedulerJobRunStatus.BACKOFF
        assert run.next_attempt_at == run.completed_at + timedelta(seconds=run.backoff_seconds)
