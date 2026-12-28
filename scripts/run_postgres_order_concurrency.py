from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from stocks_tool.application.services.orders import (  # noqa: E402
    OrderService,
    TradingIntentConflictError,
    TradingIntentOutcomeUnknownError,
)
from stocks_tool.application.services.order_authorization import OrderAuthorizationService  # noqa: E402
from stocks_tool.core.config import Settings, get_settings  # noqa: E402
from stocks_tool.application.services.strategy_advisor_intake import StrategyAdvisorIntakeService  # noqa: E402
from stocks_tool.application.services.strategy_experiments import StrategyExperimentService  # noqa: E402
from stocks_tool.db.models import (  # noqa: E402
    BrokerAccountRecord,
    OrderIntentRecord,
    OrderRecord,
    SchedulerTaskStateRecord,
    StrategyAdvisorRunRecord,
    StrategyAuditEventRecord,
    StrategyProposalRecord,
    StrategyReviewRecord,
    StrategySignalRecord,
    TradeActionIntentRecord,
)
from stocks_tool.domain.enums import (  # noqa: E402
    AccountSnapshotProvenance,
    AssetType,
    BrokerName,
    ExecutionMode,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from stocks_tool.domain.models import (  # noqa: E402
    AccountSnapshot,
    BrokerOrderSnapshot,
    CreateOrderRequest,
    OptionContractRef,
    PositionSnapshot,
    SchedulerJobRun,
    TradingActionContext,
    CreateStrategyAdvisorRunRequest,
    RecordStrategyAdvisorResponseRequest,
    StrategyAdvisorProposalDraft,
    StrategyAdvisorReviewDraft,
    SecurityQuoteSnapshot,
)
from stocks_tool.repositories.sqlalchemy_broker_account_repository import (  # noqa: E402
    SQLAlchemyBrokerAccountRepository,
)
from stocks_tool.repositories.sqlalchemy_account_snapshot_repository import (  # noqa: E402
    SQLAlchemyAccountSnapshotRepository,
)
from stocks_tool.repositories.sqlalchemy_execution_repository import (  # noqa: E402
    SQLAlchemyExecutionRepository,
)
from stocks_tool.repositories.sqlalchemy_order_repository import (  # noqa: E402
    SQLAlchemyOrderRepository,
)
from stocks_tool.repositories.sqlalchemy_strategy_audit_event_repository import (  # noqa: E402
    SQLAlchemyStrategyAuditEventRepository,
)
from stocks_tool.repositories.sqlalchemy_trade_plan_repository import (  # noqa: E402
    SQLAlchemyTradePlanRepository,
)
from stocks_tool.repositories.sqlalchemy_trading_intent_ledger import (  # noqa: E402
    SQLAlchemyTradingIntentLedger,
)
from stocks_tool.repositories.sqlalchemy_scheduler_job_run_repository import (  # noqa: E402
    SQLAlchemySchedulerJobRunRepository,
)
from stocks_tool.repositories.sqlalchemy_strategy_experiment_repository import (  # noqa: E402
    SQLAlchemyStrategyExperimentRepository,
)


ACCOUNT_ID = "LBPT10087357"
IDEMPOTENCY_KEY = "postgres-concurrent-order-0001"


class CountingBroker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.submit_calls = 0

    def submit_order(self, request: CreateOrderRequest) -> BrokerOrderSnapshot:
        with self._lock:
            self.submit_calls += 1
            call_number = self.submit_calls
        time.sleep(0.15)
        now = datetime.now(timezone.utc)
        return BrokerOrderSnapshot(
            external_order_id=f"mock-postgres-order-{call_number}",
            symbol=request.symbol,
            side=request.side,
            quantity=request.quantity,
            order_type=request.order_type,
            time_in_force=request.time_in_force,
            mode=request.mode,
            status=OrderStatus.SUBMITTED,
            limit_price=request.limit_price,
            stop_price=request.stop_price,
            executed_quantity=0,
            remark=request.remark,
            submitted_at=now,
            updated_at=now,
            raw_payload={"source": "p0-postgres-concurrency"},
        )

    def get_quote(self, *, symbol: str, mode: ExecutionMode) -> SecurityQuoteSnapshot:
        now = datetime.now(timezone.utc)
        return SecurityQuoteSnapshot(
            symbol=symbol,
            last_done=Decimal("321.00"),
            prev_close=Decimal("320.00"),
            open=Decimal("320.00"),
            high=Decimal("322.00"),
            low=Decimal("319.00"),
            timestamp=now,
            volume=1000,
            turnover=Decimal("321000"),
            trade_status="normal",
            data_quality="live",
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate exact-once order submission against an isolated temporary PostgreSQL database."
    )
    parser.add_argument("--json-output")
    return parser.parse_args()


def _database_url(base_url: URL, database: str) -> str:
    return base_url.set(database=database).render_as_string(hide_password=False)


def _order_request(*, limit_price: Decimal = Decimal("321.00")) -> CreateOrderRequest:
    return CreateOrderRequest(
        external_account_id=ACCOUNT_ID,
        broker=BrokerName.LONGBRIDGE,
        symbol="UNH.US",
        asset_type=AssetType.STOCK,
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.DAY,
        mode=ExecutionMode.PAPER,
        limit_price=limit_price,
        remark="p0-postgres",
    )


def _service(session: Session, database_url: str, broker: CountingBroker) -> OrderService:
    account_snapshots = SQLAlchemyAccountSnapshotRepository(session)
    orders = SQLAlchemyOrderRepository(session, attach_intent_ledger=False)
    authorization = OrderAuthorizationService(
        orders=orders,
        account_snapshots=account_snapshots,
        market_data=broker,
        max_snapshot_age_seconds=120,
        clock=lambda: datetime.now(timezone.utc),
    )
    return OrderService(
        settings=Settings(database_url=database_url),
        broker_accounts=SQLAlchemyBrokerAccountRepository(session),
        trade_plans=SQLAlchemyTradePlanRepository(session),
        orders=orders,
        executions=SQLAlchemyExecutionRepository(session),
        longbridge_adapter=broker,
        audit_events=SQLAlchemyStrategyAuditEventRepository(session),
        intent_ledger=SQLAlchemyTradingIntentLedger(session),
        order_authorization=authorization,
    )


def _run_migrations(database_url: str, revision: str = "head") -> None:
    env = dict(os.environ)
    env["DATABASE_URL"] = database_url
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", revision],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "Temporary PostgreSQL migration failed: "
            + (completed.stderr[-600:] or completed.stdout[-600:])
        )


def _verify_mixed_link_upgrade(database_url: str) -> dict:
    """Exercise a partially provisioned legacy database before seeding the race."""
    _run_migrations(database_url, "20261004_0025")
    engine = create_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE bull_put_spreads ADD CONSTRAINT fk_bull_put_spreads_long_entry_order_id_orders "
                "FOREIGN KEY (long_entry_order_id) REFERENCES orders(id) ON DELETE SET NULL"
            )
        _run_migrations(database_url)
        with engine.connect() as connection:
            links = connection.exec_driver_sql(
                "SELECT conname, obj_description(oid, 'pg_constraint') FROM pg_constraint "
                "WHERE conrelid='bull_put_spreads'::regclass AND confrelid='orders'::regclass "
                "AND convalidated AND confdeltype='n'"
            ).all()
        retained = sum(comment is None for _, comment in links)
        if len(links) != 4 or retained != 1:
            raise RuntimeError("Upgrade failed to preserve the original FK and add exactly three missing links.")
        return {"status": "passed", "retained": retained, "validated": len(links)}
    finally:
        engine.dispose()


def _run_concurrent_requests(database_url: str, broker: CountingBroker) -> list[str]:
    engine = create_engine(database_url, pool_pre_ping=True)
    barrier = threading.Barrier(2)

    def worker() -> str:
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            service = _service(session, database_url, broker)
            barrier.wait(timeout=10)
            try:
                order = service.submit_order(
                    _order_request(),
                    idempotency_key=IDEMPOTENCY_KEY,
                )
                return f"order:{order.id}"
            except TradingIntentOutcomeUnknownError as exc:
                return f"unknown:{exc.intent_id}"

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            return list(executor.map(lambda _index: worker(), range(2)))
    finally:
        engine.dispose()


def _verify(database_url: str, broker: CountingBroker, outcomes: list[str]) -> dict:
    engine = create_engine(database_url, pool_pre_ping=True)
    try:
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            order_count = session.scalar(select(func.count()).select_from(OrderRecord)) or 0
            intent_count = session.scalar(select(func.count()).select_from(OrderIntentRecord)) or 0
            action_count = session.scalar(select(func.count()).select_from(TradeActionIntentRecord)) or 0
            service = _service(session, database_url, broker)
            conflict_observed = False
            try:
                service.submit_order(
                    _order_request(limit_price=Decimal("322.00")),
                    idempotency_key=IDEMPOTENCY_KEY,
                )
            except TradingIntentConflictError:
                conflict_observed = True

        checks = {
            "broker_submit_calls": broker.submit_calls,
            "order_count": order_count,
            "order_intent_count": intent_count,
            "trade_action_intent_count": action_count,
            "different_payload_conflict": conflict_observed,
            "concurrent_outcomes": outcomes,
        }
        passed = (
            broker.submit_calls == 1
            and order_count == 1
            and intent_count == 1
            and action_count == 1
            and conflict_observed
            and len(outcomes) == 2
        )
        return {"status": "passed" if passed else "failed", **checks}
    finally:
        engine.dispose()


def _verify_buyback_race(database_url: str, broker: CountingBroker) -> dict:
    """Exercise different child keys racing for a single source call."""
    engine = create_engine(database_url)
    try:
        source_id, roll_id = str(uuid4()), str(uuid4())
        before = broker.submit_calls
        barrier = threading.Barrier(2)
        expiry = datetime.now(timezone.utc).date() + timedelta(days=21)
        symbol = f"QQQ{expiry:%y%m%d}C500000.US"
        with Session(engine) as session:
            for key in (source_id, roll_id):
                session.add(StrategyProposalRecord(
                    id=key, strategy_id="covered_call_v1", external_account_id=ACCOUNT_ID,
                    execution_mode="paper", symbol="QQQ.US", title="Buyback race", rationale="Fixture",
                    status="executed" if key == source_id else "approved",
                    proposed_action="sell_covered_call" if key == source_id else "roll_covered_call",
                    candidate_payload={} if key == source_id else {"source_proposal_id": source_id},
                ))
            session.commit()
            SQLAlchemyAccountSnapshotRepository(session).create_account_snapshot(
                AccountSnapshot(
                    broker=BrokerName.LONGBRIDGE, account_id=ACCOUNT_ID, mode=ExecutionMode.PAPER,
                    cash_balance=0, net_liquidation=10000, buying_power=0,
                    positions=[PositionSnapshot(
                        symbol=symbol, asset_type=AssetType.OPTION, quantity=-2,
                        average_cost=1, market_value=-200, unrealized_pnl=0,
                    )],
                ),
                provenance=AccountSnapshotProvenance.BROKER_SYNC,
            )

        def worker(key: str) -> str:
            with Session(engine, expire_on_commit=False, autoflush=False) as session:
                order_service = _service(session, database_url, broker)
                request = CreateOrderRequest(
                    external_account_id=ACCOUNT_ID, symbol=symbol, asset_type=AssetType.OPTION,
                    side=OrderSide.BUY, quantity=1, order_type=OrderType.LIMIT, limit_price=1,
                    option_contract=OptionContractRef(
                        underlying_symbol="QQQ.US", expiration_date=expiry, strike=500, right="call",
                    ),
                )
                context = TradingActionContext(
                    strategy_id="covered_call_v1", entity_id=key,
                    action="covered_call_close" if key == source_id else "covered_call_roll",
                    leg="short_call_close" if key == source_id else "roll_buyback",
                )
                barrier.wait(timeout=10)
                try:
                    order_service.submit_order(request, idempotency_key=f"pg-buyback-{key}", action_context=context)
                except ValueError as exc:
                    if "already reserved" not in str(exc):
                        raise
                    return "reserved"
                return "submitted"

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = sorted(executor.map(worker, (source_id, roll_id)))
        calls = broker.submit_calls - before
        return {
            "status": "passed" if calls == 1 and outcomes == ["reserved", "submitted"] else "failed",
            "outcomes": outcomes, "mock_submit_calls": calls,
        }
    finally:
        engine.dispose()


def _verify_scheduler_leases(database_url: str) -> dict:
    engine = create_engine(database_url, pool_pre_ping=True)
    acquired_counts = []
    try:
        for round_number in range(5):
            barrier = threading.Barrier(2)
            now = datetime.now(timezone.utc)

            def worker(owner: str) -> bool:
                with Session(engine, expire_on_commit=False, autoflush=False) as session:
                    repository = SQLAlchemySchedulerJobRunRepository(session)
                    barrier.wait(timeout=10)
                    state = repository.try_acquire_lease(
                        external_account_id=ACCOUNT_ID,
                        job_key=f"postgres-concurrent-lease-{round_number}",
                        job_label="PostgreSQL lease concurrency gate",
                        lease_owner=owner,
                        lease_expires_at=now + timedelta(minutes=1),
                        now=now,
                    )
                    return state.lease_owner == owner

            with ThreadPoolExecutor(max_workers=2) as executor:
                acquired_counts.append(sum(executor.map(worker, ("worker-a", "worker-b"))))
        with Session(engine) as session:
            state_count = session.scalar(
                select(func.count()).select_from(SchedulerTaskStateRecord).where(
                    SchedulerTaskStateRecord.job_key.like("postgres-concurrent-lease-%")
                )
            )
        with Session(engine, expire_on_commit=False) as session:
            repo = SQLAlchemySchedulerJobRunRepository(session)
            scope = dict(external_account_id=ACCOUNT_ID, job_key="pg-lease-takeover")
            t0 = datetime.now(timezone.utc)
            t1 = t0 + timedelta(seconds=100)
            repo.try_acquire_lease(**scope, job_label="takeover", lease_owner="A", now=t0,
                                   lease_expires_at=t0 + timedelta(seconds=30))
            renewed = repo.renew_lease(**scope, lease_owner="A", now=t0 + timedelta(seconds=10),
                                       lease_expires_at=t0 + timedelta(seconds=90))
            repo.try_acquire_lease(**scope, job_label="takeover", lease_owner="B", now=t1,
                                   lease_expires_at=t1 + timedelta(seconds=60))
            late_renewal = repo.renew_lease(**scope, lease_owner="A", now=t1,
                                            lease_expires_at=t1 + timedelta(seconds=90))
            current = repo.create_run(SchedulerJobRun(
                **scope, status="succeeded", started_at=t1, completed_at=t1 + timedelta(seconds=2),
            ), lease_owner="B")
            late = repo.create_run(SchedulerJobRun(
                **scope, status="backoff", started_at=t0, completed_at=t1 + timedelta(seconds=3),
                next_attempt_at=t1 + timedelta(seconds=30),
            ), lease_owner="A")
            repo.release_lease(**scope, lease_owner="A")
            state = repo.get_state(**scope)
            fenced = (
                renewed and not late_renewal and state.lease_owner == "B"
                and state.last_run_id == current.id and state.next_attempt_at is None
                and late.raw_payload.get("lease_status") == "lost" and len(repo.list_runs(**scope)) == 2
            )
        return {
            "status": "passed" if acquired_counts == [1] * 5 and state_count == 5 and fenced else "failed",
            "takeover_fenced": fenced,
            "acquired_per_round": acquired_counts,
            "state_rows": state_count,
        }
    finally:
        engine.dispose()


def _advisor_service(session: Session, database_url: str) -> StrategyAdvisorIntakeService:
    return StrategyAdvisorIntakeService(
        strategy_experiments=StrategyExperimentService(
            experiments=SQLAlchemyStrategyExperimentRepository(session),
            broker_accounts=SQLAlchemyBrokerAccountRepository(session),
            settings=Settings(_env_file=None, database_url=database_url),
            audit_events=SQLAlchemyStrategyAuditEventRepository(session),
        )
    )


def _verify_advisor_intake(database_url: str) -> dict:
    engine = create_engine(database_url, pool_pre_ping=True)
    try:
        def new_request(summary: str) -> RecordStrategyAdvisorResponseRequest:
            with Session(engine, expire_on_commit=False, autoflush=False) as session:
                repository = SQLAlchemyStrategyExperimentRepository(session)
                advisor_run_id = str(uuid4())
                request = RecordStrategyAdvisorResponseRequest(
                    external_account_id=ACCOUNT_ID,
                    advisor_run_id=advisor_run_id,
                    proposals=[StrategyAdvisorProposalDraft(
                        strategy_id="covered_call_v1",
                        symbol="QQQ.US",
                        title="PostgreSQL advisor atomicity gate",
                        proposed_action="sell_covered_call",
                        rationale="Isolated test data; no broker actions.",
                    )],
                    reviews=[StrategyAdvisorReviewDraft(
                        strategy_id="covered_call_v1", summary=summary,
                    )],
                )
                repository.create_advisor_run(
                    CreateStrategyAdvisorRunRequest(
                        id=advisor_run_id,
                        external_account_id=ACCOUNT_ID,
                        source="deepseek",
                        mode=ExecutionMode.PAPER,
                        provider="deepseek",
                        status="succeeded",
                        context_format="compact_v1",
                        context_limit=10,
                        proposal_count=len(request.proposals),
                        review_count=len(request.reviews),
                        response_payload=request.model_dump(mode="json", exclude_none=True),
                    )
                )
                return request

        request = new_request("PostgreSQL advisor concurrency gate")
        barrier = threading.Barrier(2)

        def worker(_index: int) -> tuple[str, str]:
            with Session(engine, expire_on_commit=False, autoflush=False) as session:
                service = _advisor_service(session, database_url)
                barrier.wait(timeout=10)
                result = service.record_response(request)
                return result.proposals[0].id, result.reviews[0].id

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(worker, range(2)))

        def row_counts() -> dict[str, int]:
            with Session(engine) as session:
                return {
                    model.__tablename__: session.scalar(select(func.count()).select_from(model))
                    for model in (
                        StrategyProposalRecord, StrategyReviewRecord,
                        StrategySignalRecord, StrategyAuditEventRecord,
                    )
                }

        before_failure = row_counts()
        failure_request = new_request("postgres-failure-injection")
        with engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE FUNCTION reject_gate_review() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF NEW.summary = 'postgres-failure-injection' THEN
                        RAISE EXCEPTION 'injected advisor persistence failure';
                    END IF;
                    RETURN NEW;
                END $$
            """)
            connection.exec_driver_sql("""
                CREATE TRIGGER reject_gate_review BEFORE INSERT ON strategy_reviews
                FOR EACH ROW EXECUTE FUNCTION reject_gate_review()
            """)
        failure_observed = False
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            try:
                _advisor_service(session, database_url).record_response(failure_request)
            except Exception as exc:
                if "injected advisor persistence failure" not in str(exc):
                    raise
                failure_observed = True
        after_failure = row_counts()
        with Session(engine) as session:
            failure_run = session.get(StrategyAdvisorRunRecord, failure_request.advisor_run_id)
            failed_run_unrecorded = failure_run.recorded_at is None and failure_run.status == "succeeded"
        passed = (
            len(set(outcomes)) == 1
            and before_failure["strategy_proposals"] == 1
            and before_failure["strategy_reviews"] == 1
            and failure_observed
            and before_failure == after_failure
            and failed_run_unrecorded
        )
        return {
            "status": "passed" if passed else "failed",
            "concurrent_results_match": len(set(outcomes)) == 1,
            "row_counts": before_failure,
            "injected_failure_observed": failure_observed,
            "failed_batch_rolled_back": before_failure == after_failure,
            "failed_run_unrecorded": failed_run_unrecorded,
        }
    finally:
        engine.dispose()


def main() -> int:
    args = parse_args()
    base_url = make_url(get_settings().database_url)
    if not base_url.drivername.startswith("postgresql"):
        raise SystemExit("P0 concurrency validation requires a PostgreSQL DATABASE_URL.")

    database_name = f"p0_safety_{uuid4().hex[:12]}"
    admin_url = _database_url(base_url, "postgres")
    database_url = _database_url(base_url, database_name)
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    payload: dict
    created_here = False
    try:
        with admin_engine.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{database_name}"')
            created_here = True
        migration = _verify_mixed_link_upgrade(database_url)
        temp_engine = create_engine(database_url, pool_pre_ping=True)
        try:
            with Session(temp_engine) as session:
                session.add(
                    BrokerAccountRecord(
                        id=str(uuid4()),
                        broker=BrokerName.LONGBRIDGE.value,
                        external_account_id=ACCOUNT_ID,
                        is_active=True,
                    )
                )
                session.commit()
                SQLAlchemyAccountSnapshotRepository(session).create_account_snapshot(
                    AccountSnapshot(
                        broker=BrokerName.LONGBRIDGE,
                        account_id=ACCOUNT_ID,
                        mode=ExecutionMode.PAPER,
                        provenance=AccountSnapshotProvenance.BROKER_SYNC,
                        currency="USD",
                        cash_balance=Decimal("100000"),
                        net_liquidation=Decimal("100000"),
                        buying_power=Decimal("100000"),
                        positions=[],
                        captured_at=datetime.now(timezone.utc),
                        raw_payload={"source": "p0-concurrency-fixture"},
                    ),
                    provenance=AccountSnapshotProvenance.BROKER_SYNC,
                )
        finally:
            temp_engine.dispose()

        broker = CountingBroker()
        outcomes = _run_concurrent_requests(database_url, broker)
        payload = _verify(database_url, broker, outcomes)
        payload["mixed_link_upgrade"] = migration
        payload["scheduler_leases"] = _verify_scheduler_leases(database_url)
        payload["advisor_intake"] = _verify_advisor_intake(database_url)
        payload["covered_call_buyback"] = _verify_buyback_race(database_url, broker)
        if any(payload[key]["status"] != "passed" for key in ("scheduler_leases", "advisor_intake", "covered_call_buyback")):
            payload["status"] = "failed"
    except Exception as exc:
        payload = {
            "status": "failed",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    finally:
        try:
            if created_here:
                with admin_engine.connect() as connection:
                    connection.execute(
                        text(
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = :database_name AND pid <> pg_backend_pid()"
                        ),
                        {"database_name": database_name},
                    )
                    connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{database_name}"')
        finally:
            admin_engine.dispose()

    rendered = json.dumps(payload, indent=2, sort_keys=True)
    if args.json_output:
        output_path = Path(args.json_output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if payload.get("status") == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
