from collections.abc import Collection
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session

from stocks_tool.application.services.strategy_lifecycle import bull_put_lifecycle_summary
from stocks_tool.db.models import (
    BrokerAccountRecord, BullPutSpreadRecord, BullPutStrategyRuntimeRecord, JournalEntryRecord,
)
from stocks_tool.domain.bull_put_settlement import BullPutSettlement
from stocks_tool.repositories.sqlalchemy_bull_put_strategy_runtime_repository import (
    SQLAlchemyBullPutStrategyRuntimeRepository,
)
from stocks_tool.repositories.sqlalchemy_journal_repository import SQLAlchemyJournalRepository
from stocks_tool.domain.enums import BrokerName, ExecutionMode, SpreadStatus
from stocks_tool.domain.models import BullPutSpread
from stocks_tool.domain.pagination import (
    CursorPage,
    decode_cursor,
    encode_cursor,
    normalize_page_limit,
)
from stocks_tool.ports.repository import BullPutSpreadRepository, ConcurrentSpreadUpdateError


class SQLAlchemyBullPutSpreadRepository(BullPutSpreadRepository):
    def __init__(self, session: Session) -> None:
        self.session = session

    def create_spread(self, spread: BullPutSpread) -> BullPutSpread:
        record = BullPutSpreadRecord(id=spread.id)
        self.session.add(record)
        self._apply_spread(record, spread)
        record.version = spread.version
        self.session.commit()
        self.session.refresh(record)
        return self._to_domain(record)

    def get_spread(self, spread_id: str) -> BullPutSpread | None:
        record = self.session.get(BullPutSpreadRecord, spread_id)
        if record is None:
            return None
        return self._to_domain(record)

    def list_spreads(
        self,
        external_account_id: str | None = None,
        status: SpreadStatus | None = None,
        *,
        statuses: Collection[SpreadStatus] | None = None,
        mode: ExecutionMode | None = None,
        underlying_symbol: str | None = None,
    ) -> list[BullPutSpread]:
        query = select(BullPutSpreadRecord).order_by(
            BullPutSpreadRecord.created_at.desc(),
            BullPutSpreadRecord.id.desc(),
        )
        if external_account_id is not None:
            query = query.where(BullPutSpreadRecord.external_account_id == external_account_id)
        if status is not None:
            query = query.where(BullPutSpreadRecord.status == status.value)
        if statuses is not None:
            normalized_statuses = [item.value for item in statuses]
            if not normalized_statuses:
                return []
            query = query.where(BullPutSpreadRecord.status.in_(normalized_statuses))
        if mode is not None:
            query = query.where(BullPutSpreadRecord.execution_mode == mode.value)
        if underlying_symbol is not None:
            query = query.where(
                BullPutSpreadRecord.underlying_symbol == underlying_symbol.strip().upper()
            )
        try:
            records = self.session.execute(query).scalars().all()
            return [self._to_domain(record) for record in records]
        except Exception:
            self.session.rollback()
            raise

    def list_spreads_page(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CursorPage[BullPutSpread]:
        page_limit = normalize_page_limit(limit)
        scope = {
            "external_account_id": external_account_id,
            "mode": mode.value,
        }
        cursor_position: dict[str, object] | None = None
        if cursor is not None:
            cursor_position = decode_cursor(
                cursor,
                resource="bull_put_spreads",
                scope=scope,
            )

        query = (
            select(BullPutSpreadRecord.id)
            .where(
                BullPutSpreadRecord.external_account_id == external_account_id,
                BullPutSpreadRecord.execution_mode == mode.value,
            )
            .order_by(BullPutSpreadRecord.created_at.desc(), BullPutSpreadRecord.id.desc())
        )
        if cursor_position is not None:
            try:
                created_at = datetime.fromisoformat(str(cursor_position["created_at"]))
                spread_id = str(cursor_position["id"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("Invalid pagination cursor position.") from exc
            query = query.where(
                tuple_(BullPutSpreadRecord.created_at, BullPutSpreadRecord.id)
                < (created_at, spread_id)
            )

        try:
            record_ids = self.session.execute(query.limit(page_limit + 1)).scalars().all()
            has_more = len(record_ids) > page_limit
            record_ids = record_ids[:page_limit]
            if not record_ids:
                return CursorPage(items=[], next_cursor=None, has_more=False, limit=page_limit)
            records_by_id = {
                record.id: record
                for record in self.session.execute(
                    select(BullPutSpreadRecord).where(BullPutSpreadRecord.id.in_(record_ids))
                ).scalars().all()
            }
            records = [records_by_id[record_id] for record_id in record_ids]
            items = [self._to_domain(record) for record in records]
            next_cursor = None
            if has_more and records:
                last = records[-1]
                next_cursor = encode_cursor(
                    resource="bull_put_spreads",
                    scope=scope,
                    position={
                        "created_at": last.created_at.isoformat(),
                        "id": last.id,
                    },
                )
            return CursorPage(
                items=items,
                next_cursor=next_cursor,
                has_more=has_more,
                limit=page_limit,
            )
        except Exception:
            self.session.rollback()
            raise

    def list_working_spreads(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        active_statuses: Collection[SpreadStatus],
    ) -> list[BullPutSpread]:
        normalized_statuses = [status.value for status in active_statuses]
        if not normalized_statuses:
            status_predicate = False
        else:
            status_predicate = BullPutSpreadRecord.status.in_(normalized_statuses)
        query = (
            select(BullPutSpreadRecord)
            .where(
                BullPutSpreadRecord.external_account_id == external_account_id,
                BullPutSpreadRecord.execution_mode == mode.value,
                or_(status_predicate, BullPutSpreadRecord.manual_action_required.is_(True)),
            )
            .order_by(BullPutSpreadRecord.created_at.desc(), BullPutSpreadRecord.id.desc())
        )
        try:
            records = self.session.execute(query).scalars().all()
            return [self._to_domain(record) for record in records]
        except Exception:
            self.session.rollback()
            raise

    def count_spreads(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        statuses: Collection[SpreadStatus] | None = None,
        underlying_symbol: str | None = None,
        underlying_symbols: Collection[str] | None = None,
        manual_action_required: bool | None = None,
        closed_since: datetime | None = None,
        entry_attempt_start: datetime | None = None,
        entry_attempt_end: datetime | None = None,
    ) -> int:
        query = select(func.count(BullPutSpreadRecord.id)).where(
            BullPutSpreadRecord.external_account_id == external_account_id,
            BullPutSpreadRecord.execution_mode == mode.value,
        )
        if statuses is not None:
            values = [status.value for status in statuses]
            if not values:
                return 0
            query = query.where(BullPutSpreadRecord.status.in_(values))
        if underlying_symbol is not None:
            query = query.where(
                BullPutSpreadRecord.underlying_symbol == underlying_symbol.strip().upper()
            )
        if underlying_symbols is not None:
            values = [symbol.strip().upper() for symbol in underlying_symbols if symbol.strip()]
            if not values:
                return 0
            query = query.where(BullPutSpreadRecord.underlying_symbol.in_(values))
        if manual_action_required is not None:
            query = query.where(
                BullPutSpreadRecord.manual_action_required.is_(manual_action_required)
            )
        if closed_since is not None:
            query = query.where(BullPutSpreadRecord.closed_at > closed_since)
        entry_attempt_at = func.coalesce(
            BullPutSpreadRecord.entry_started_at,
            BullPutSpreadRecord.created_at,
        )
        if entry_attempt_start is not None:
            query = query.where(entry_attempt_at >= entry_attempt_start)
        if entry_attempt_end is not None:
            query = query.where(entry_attempt_at < entry_attempt_end)
        return int(self.session.execute(query).scalar_one() or 0)

    def get_oldest_closed_at(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
    ) -> datetime | None:
        return self.session.execute(
            select(func.min(BullPutSpreadRecord.closed_at)).where(
                BullPutSpreadRecord.external_account_id == external_account_id,
                BullPutSpreadRecord.execution_mode == mode.value,
                BullPutSpreadRecord.status == SpreadStatus.CLOSED.value,
                BullPutSpreadRecord.closed_at.is_not(None),
            )
        ).scalar_one_or_none()

    def list_closed_spreads_since(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        closed_since: datetime,
    ) -> list[BullPutSpread]:
        query = (
            select(BullPutSpreadRecord)
            .where(
                BullPutSpreadRecord.external_account_id == external_account_id,
                BullPutSpreadRecord.execution_mode == mode.value,
                BullPutSpreadRecord.status == SpreadStatus.CLOSED.value,
                BullPutSpreadRecord.closed_at >= closed_since,
            )
            .order_by(BullPutSpreadRecord.closed_at.desc(), BullPutSpreadRecord.id.desc())
        )
        return [self._to_domain(record) for record in self.session.execute(query).scalars().all()]

    def settle_close(self, settlement: BullPutSettlement) -> BullPutSpread:
        spread = settlement.spread
        if spread.status != SpreadStatus.CLOSED or spread.closed_at is None:
            raise ValueError("Only a confirmed close can be settled.")
        try:
            # Serialize all daily totals for this account, including first use
            # when there is no runtime row to lock yet.
            self.session.scalar(
                select(BrokerAccountRecord.id).where(
                    BrokerAccountRecord.external_account_id == spread.external_account_id,
                    BrokerAccountRecord.broker == spread.broker.value,
                ).with_for_update()
            )
            runtime = self.session.scalar(
                select(BullPutStrategyRuntimeRecord).where(
                    BullPutStrategyRuntimeRecord.external_account_id == spread.external_account_id,
                    BullPutStrategyRuntimeRecord.execution_mode == spread.mode.value,
                    BullPutStrategyRuntimeRecord.strategy_id == spread.strategy_id,
                ).with_for_update().execution_options(populate_existing=True)
            )
            record = self.session.scalar(
                select(BullPutSpreadRecord).where(
                    BullPutSpreadRecord.id == spread.id,
                    BullPutSpreadRecord.external_account_id == spread.external_account_id,
                    BullPutSpreadRecord.execution_mode == spread.mode.value,
                    BullPutSpreadRecord.version == spread.version,
                ).with_for_update().execution_options(populate_existing=True)
            )
            if record is None:
                raise ConcurrentSpreadUpdateError(f"Spread '{spread.id}' changed during settlement.")
            if record.status == SpreadStatus.CLOSED.value and (
                ((record.raw_payload or {}).get("close") or {}).get("settlement_status") != "awaiting_fills"
            ):
                self.session.rollback()
                return self._to_domain(record)
            runtime_repo = SQLAlchemyBullPutStrategyRuntimeRepository(self.session)
            current = runtime_repo._to_domain(runtime) if runtime is not None else None
            updated = settlement.apply_runtime(current)
            if runtime is None:
                runtime = BullPutStrategyRuntimeRecord(id=updated.id)
                self.session.add(runtime)
            with self.session.no_autoflush:
                runtime_repo._apply_state(runtime, updated)
                self._apply_spread(record, spread)
                record.version += 1
                journal = JournalEntryRecord(id=settlement.journal.id)
                SQLAlchemyJournalRepository._apply_entry(journal, settlement.journal)
                self.session.add(journal)
            self.session.commit()
            return self._to_domain(record)
        except Exception:
            self.session.rollback()
            raise

    def update_spread(
        self,
        spread: BullPutSpread,
        *,
        expected_version: int | None = None,
    ) -> BullPutSpread:
        query = select(BullPutSpreadRecord).where(BullPutSpreadRecord.id == spread.id)
        if expected_version is not None:
            query = query.where(BullPutSpreadRecord.version == expected_version)
        record = self.session.execute(query.with_for_update()).scalar_one_or_none()
        if record is None:
            if expected_version is not None and self.session.get(BullPutSpreadRecord, spread.id) is not None:
                raise ConcurrentSpreadUpdateError(
                    f"Bull put spread '{spread.id}' changed from expected version {expected_version}."
                )
            raise ValueError(f"Bull put spread '{spread.id}' was not found.")
        next_version = record.version + 1
        self._apply_spread(record, spread)
        record.version = next_version
        self.session.commit()
        return self.get_spread(record.id) or self._to_domain(record)

    @staticmethod
    def _resolve_broker_account_id(session: Session, spread: BullPutSpread) -> str | None:
        broker_account = session.execute(
            select(BrokerAccountRecord).where(
                BrokerAccountRecord.broker == spread.broker.value,
                BrokerAccountRecord.external_account_id == spread.external_account_id,
            )
        ).scalar_one_or_none()
        return broker_account.id if broker_account is not None else None

    def _apply_spread(self, record: BullPutSpreadRecord, spread: BullPutSpread) -> None:
        record.broker_account_id = self._resolve_broker_account_id(self.session, spread)
        record.broker = spread.broker.value
        record.external_account_id = spread.external_account_id
        record.strategy_id = spread.strategy_id
        record.execution_mode = spread.mode.value
        record.underlying_symbol = spread.underlying_symbol
        record.expiration_date = spread.expiration_date
        record.contracts = spread.contracts
        record.width = spread.width
        record.long_symbol = spread.long_symbol
        record.long_strike = spread.long_strike
        record.short_symbol = spread.short_symbol
        record.short_strike = spread.short_strike
        record.status = spread.status.value
        record.long_entry_order_id = spread.long_entry_order_id
        record.short_entry_order_id = spread.short_entry_order_id
        record.long_exit_order_id = spread.long_exit_order_id
        record.short_exit_order_id = spread.short_exit_order_id
        record.entry_long_price = spread.entry_long_price
        record.entry_short_price = spread.entry_short_price
        record.entry_net_credit = spread.entry_net_credit
        record.max_profit = spread.max_profit
        record.max_loss = spread.max_loss
        record.break_even = spread.break_even
        record.account_risk_pct = spread.account_risk_pct
        record.exit_reason = spread.exit_reason
        record.raw_payload = spread.raw_payload
        if spread.raw_payload is not None:
            lifecycle_summary = bull_put_lifecycle_summary(spread.raw_payload)
        else:
            lifecycle_summary = {
                "lifecycle_warning_code": spread.lifecycle_warning_code,
                "manual_action_required": spread.manual_action_required,
                "latest_monitor_should_close": spread.latest_monitor_should_close,
                "latest_close_order_status": spread.latest_close_order_status,
                "next_monitor_after": spread.next_monitor_after,
            }
        record.lifecycle_warning_code = lifecycle_summary["lifecycle_warning_code"]
        record.manual_action_required = bool(lifecycle_summary["manual_action_required"])
        record.latest_monitor_should_close = lifecycle_summary["latest_monitor_should_close"]
        record.latest_close_order_status = lifecycle_summary["latest_close_order_status"]
        record.next_monitor_after = lifecycle_summary["next_monitor_after"]
        record.entry_started_at = spread.entry_started_at
        record.opened_at = spread.opened_at
        record.closed_at = spread.closed_at
        record.last_synced_at = spread.last_synced_at

    @staticmethod
    def _to_domain(record: BullPutSpreadRecord) -> BullPutSpread:
        return BullPutSpread(
            id=record.id,
            strategy_id=record.strategy_id,
            broker=BrokerName(record.broker),
            external_account_id=record.external_account_id,
            mode=ExecutionMode(record.execution_mode),
            underlying_symbol=record.underlying_symbol,
            expiration_date=record.expiration_date,
            contracts=record.contracts,
            width=Decimal(record.width),
            long_symbol=record.long_symbol,
            long_strike=Decimal(record.long_strike),
            short_symbol=record.short_symbol,
            short_strike=Decimal(record.short_strike),
            status=SpreadStatus(record.status),
            version=record.version or 0,
            long_entry_order_id=record.long_entry_order_id,
            short_entry_order_id=record.short_entry_order_id,
            long_exit_order_id=record.long_exit_order_id,
            short_exit_order_id=record.short_exit_order_id,
            entry_long_price=Decimal(record.entry_long_price) if record.entry_long_price is not None else None,
            entry_short_price=Decimal(record.entry_short_price) if record.entry_short_price is not None else None,
            entry_net_credit=Decimal(record.entry_net_credit) if record.entry_net_credit is not None else None,
            max_profit=Decimal(record.max_profit) if record.max_profit is not None else None,
            max_loss=Decimal(record.max_loss) if record.max_loss is not None else None,
            break_even=Decimal(record.break_even) if record.break_even is not None else None,
            account_risk_pct=Decimal(record.account_risk_pct) if record.account_risk_pct is not None else None,
            exit_reason=record.exit_reason,
            lifecycle_warning_code=record.lifecycle_warning_code,
            manual_action_required=record.manual_action_required,
            latest_monitor_should_close=record.latest_monitor_should_close,
            latest_close_order_status=record.latest_close_order_status,
            next_monitor_after=record.next_monitor_after,
            raw_payload=record.raw_payload,
            entry_started_at=record.entry_started_at,
            opened_at=record.opened_at,
            closed_at=record.closed_at,
            last_synced_at=record.last_synced_at,
            created_at=record.created_at,
            updated_at=record.updated_at,
        )
