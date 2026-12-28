from abc import ABC, abstractmethod
from collections.abc import Collection, Iterator
from datetime import date, datetime

from stocks_tool.domain.bull_put_settlement import BullPutSettlement
from stocks_tool.domain.enums import (
    AccountSnapshotProvenance,
    BrokerName,
    ExecutionMode,
    JournalEntryType,
    MarketEventType,
    OrderStatus,
    ReconciliationStatus,
    SpreadStatus,
    StrategyProposalStatus,
    StrategyRunStatus,
)
from stocks_tool.domain.models import (
    AccountSnapshot,
    AddWatchlistItemRequest,
    BrokerAccount,
    CreateMarketEventRequest,
    PreOpenAssessmentRun,
    BullPutSpread,
    BullPutStrategyRuntimeState,
    CreateStrategyAuditEventRequest,
    CreateStrategyProposalRequest,
    CreateStrategyReviewRequest,
    CreateStrategyRunRequest,
    CreateStrategySignalRequest,
    Execution,
    CreateWatchlistRequest,
    CreateBrokerAccountRequest,
    CreateStrategyAdvisorRunRequest,
    JournalEntry,
    MarketEvent,
    Order,
    SchedulerJobRun,
    SchedulerTaskState,
    StrategyAdvisorRun,
    StrategyAuditEvent,
    StrategyProposal,
    StrategyReview,
    StrategyRun,
    StrategySignal,
    TradePlan,
    UpdateWatchlistItemRequest,
    UpdateWatchlistRequest,
    Watchlist,
)
from stocks_tool.domain.pagination import CursorPage


class ConcurrentSpreadUpdateError(RuntimeError):
    pass


class WatchlistItemConflictError(ValueError):
    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        super().__init__(f"Watchlist already contains symbol {symbol}.")


class TradePlanRepository(ABC):
    @abstractmethod
    def save_plan(self, plan: TradePlan) -> TradePlan:
        raise NotImplementedError

    @abstractmethod
    def get_plan(self, plan_id: str) -> TradePlan | None:
        raise NotImplementedError

    @abstractmethod
    def list_plans(self) -> list[TradePlan]:
        raise NotImplementedError


class WatchlistRepository(ABC):
    @abstractmethod
    def create_watchlist(self, request: CreateWatchlistRequest) -> Watchlist:
        raise NotImplementedError

    @abstractmethod
    def list_watchlists(self) -> list[Watchlist]:
        raise NotImplementedError

    @abstractmethod
    def get_watchlist(self, watchlist_id: str) -> Watchlist | None:
        raise NotImplementedError

    @abstractmethod
    def add_item(self, watchlist_id: str, request: AddWatchlistItemRequest) -> Watchlist | None:
        raise NotImplementedError

    @abstractmethod
    def update_watchlist(
        self,
        watchlist_id: str,
        request: UpdateWatchlistRequest,
    ) -> Watchlist | None:
        raise NotImplementedError

    @abstractmethod
    def update_item(
        self,
        watchlist_id: str,
        item_id: str,
        request: UpdateWatchlistItemRequest,
    ) -> Watchlist | None:
        raise NotImplementedError

    @abstractmethod
    def delete_item(self, watchlist_id: str, item_id: str) -> bool:
        raise NotImplementedError


class MarketEventRepository(ABC):
    @abstractmethod
    def create_event(self, request: CreateMarketEventRequest) -> MarketEvent:
        raise NotImplementedError

    def create_event_if_absent(
        self,
        request: CreateMarketEventRequest,
    ) -> tuple[MarketEvent, bool]:
        """Create an event atomically when the repository supports dedupe."""
        return self.create_event(request), True

    @abstractmethod
    def list_events(
        self,
        *,
        symbol: str | None = None,
        symbols: list[str] | None = None,
        event_type: MarketEventType | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = 100,
    ) -> list[MarketEvent]:
        raise NotImplementedError


class BrokerAccountRepository(ABC):
    @abstractmethod
    def create_broker_account(self, request: CreateBrokerAccountRequest) -> BrokerAccount:
        raise NotImplementedError

    @abstractmethod
    def list_broker_accounts(self) -> list[BrokerAccount]:
        raise NotImplementedError

    @abstractmethod
    def get_by_external_account_id(
        self,
        external_account_id: str,
    ) -> BrokerAccount | None:
        raise NotImplementedError

    @abstractmethod
    def update_account_sync_state(
        self,
        external_account_id: str,
        *,
        status: ReconciliationStatus,
        attempted_at: datetime | None = None,
        synced_at: datetime | None = None,
        error: str | None = None,
    ) -> BrokerAccount:
        raise NotImplementedError

    @abstractmethod
    def update_orders_sync_state(
        self,
        external_account_id: str,
        *,
        status: ReconciliationStatus,
        attempted_at: datetime | None = None,
        synced_at: datetime | None = None,
        error: str | None = None,
    ) -> BrokerAccount:
        raise NotImplementedError


class AccountSnapshotRepository(ABC):
    @abstractmethod
    def create_account_snapshot(
        self,
        snapshot: AccountSnapshot,
        *,
        provenance: AccountSnapshotProvenance,
    ) -> AccountSnapshot:
        raise NotImplementedError

    @abstractmethod
    def get_latest_account_snapshot(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        trusted_only: bool,
    ) -> AccountSnapshot | None:
        raise NotImplementedError

    @abstractmethod
    def list_account_snapshots(
        self,
        *,
        external_account_id: str | None = None,
        mode: ExecutionMode | None = None,
        trusted_only: bool = False,
    ) -> list[AccountSnapshot]:
        raise NotImplementedError


class OrderRepository(ABC):
    @abstractmethod
    def create_order(self, order: Order) -> Order:
        raise NotImplementedError

    @abstractmethod
    def get_order(self, order_id: str) -> Order | None:
        raise NotImplementedError

    @abstractmethod
    def get_by_external_order_id(
        self,
        external_order_id: str,
        *,
        broker: BrokerName,
        mode: ExecutionMode,
    ) -> Order | None:
        raise NotImplementedError

    @abstractmethod
    def list_orders(
        self,
        external_account_id: str | None = None,
        status: OrderStatus | None = None,
        *,
        broker: BrokerName | None = None,
        mode: ExecutionMode | None = None,
        symbol: str | None = None,
        symbols: Collection[str] | None = None,
        statuses: Collection[OrderStatus] | None = None,
        order_ids: Collection[str] | None = None,
        order_intent_ids: Collection[str] | None = None,
    ) -> list[Order]:
        raise NotImplementedError

    @abstractmethod
    def iter_orders(
        self,
        *,
        external_account_id: str | None = None,
        mode: ExecutionMode | None = None,
    ) -> Iterator[Order]:
        raise NotImplementedError

    @abstractmethod
    def iter_reservation_orders(
        self, *, external_account_id: str, mode: ExecutionMode, since: datetime,
    ) -> Iterator[tuple[Order, datetime]]:
        """Working orders and recent fills, with their last exposure change time."""
        raise NotImplementedError

    @abstractmethod
    def list_orders_page(
        self,
        *,
        external_account_id: str | None = None,
        status: OrderStatus | None = None,
        mode: ExecutionMode | None = None,
        symbol: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CursorPage[Order]:
        raise NotImplementedError

    @abstractmethod
    def has_working_orders(
        self,
        external_account_id: str,
        *,
        broker: BrokerName,
        mode: ExecutionMode,
        statuses: Collection[OrderStatus],
    ) -> bool:
        raise NotImplementedError

    @abstractmethod
    def update_order(self, order: Order) -> Order:
        raise NotImplementedError


class ExecutionRepository(ABC):
    @abstractmethod
    def get_execution(self, execution_id: str) -> Execution | None:
        raise NotImplementedError

    @abstractmethod
    def get_by_external_execution_id(self, external_execution_id: str) -> Execution | None:
        raise NotImplementedError

    @abstractmethod
    def list_executions(
        self,
        external_account_id: str | None = None,
        order_id: str | None = None,
        *,
        mode: ExecutionMode | None = None,
    ) -> list[Execution]:
        raise NotImplementedError

    @abstractmethod
    def list_executions_page(
        self,
        *,
        external_account_id: str | None = None,
        order_id: str | None = None,
        mode: ExecutionMode | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CursorPage[Execution]:
        raise NotImplementedError

    @abstractmethod
    def upsert_execution(self, execution: Execution) -> Execution:
        raise NotImplementedError


class JournalRepository(ABC):
    @abstractmethod
    def create_entry(self, entry: JournalEntry) -> JournalEntry:
        raise NotImplementedError

    @abstractmethod
    def list_entries(
        self,
        external_account_id: str | None = None,
        order_id: str | None = None,
        trade_plan_id: str | None = None,
        entry_type: JournalEntryType | None = None,
        *,
        mode: ExecutionMode | None = None,
    ) -> list[JournalEntry]:
        raise NotImplementedError

    @abstractmethod
    def list_entries_page(
        self,
        *,
        external_account_id: str | None = None,
        order_id: str | None = None,
        trade_plan_id: str | None = None,
        entry_type: JournalEntryType | None = None,
        mode: ExecutionMode | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CursorPage[JournalEntry]:
        raise NotImplementedError


class BullPutSpreadRepository(ABC):
    @abstractmethod
    def create_spread(self, spread: BullPutSpread) -> BullPutSpread:
        raise NotImplementedError

    @abstractmethod
    def get_spread(self, spread_id: str) -> BullPutSpread | None:
        raise NotImplementedError

    @abstractmethod
    def list_spreads(
        self,
        external_account_id: str | None = None,
        status: SpreadStatus | None = None,
        *,
        statuses: Collection[SpreadStatus] | None = None,
        mode: ExecutionMode | None = None,
        underlying_symbol: str | None = None,
    ) -> list[BullPutSpread]:
        raise NotImplementedError

    @abstractmethod
    def list_spreads_page(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CursorPage[BullPutSpread]:
        raise NotImplementedError

    @abstractmethod
    def list_working_spreads(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        active_statuses: Collection[SpreadStatus],
    ) -> list[BullPutSpread]:
        raise NotImplementedError

    @abstractmethod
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
        raise NotImplementedError

    @abstractmethod
    def get_oldest_closed_at(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
    ) -> datetime | None:
        raise NotImplementedError

    @abstractmethod
    def list_closed_spreads_since(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        closed_since: datetime,
    ) -> list[BullPutSpread]:
        raise NotImplementedError

    @abstractmethod
    def settle_close(self, settlement: BullPutSettlement) -> BullPutSpread:
        """Commit the versioned close, daily accounting and journal together."""
        raise NotImplementedError

    @abstractmethod
    def update_spread(
        self,
        spread: BullPutSpread,
        *,
        expected_version: int | None = None,
    ) -> BullPutSpread:
        raise NotImplementedError


class BullPutStrategyRuntimeRepository(ABC):
    @abstractmethod
    def get_runtime_state(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        strategy_id: str = "paper_bull_put_v1",
    ) -> BullPutStrategyRuntimeState | None:
        raise NotImplementedError

    @abstractmethod
    def lock_for_entry(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        strategy_id: str = "paper_bull_put_v1",
    ) -> BullPutStrategyRuntimeState | None:
        raise NotImplementedError

    @abstractmethod
    def upsert_runtime_state(
        self,
        state: BullPutStrategyRuntimeState,
    ) -> BullPutStrategyRuntimeState:
        raise NotImplementedError


class PreOpenAssessmentRunRepository(ABC):
    @abstractmethod
    def get_run(self, run_id: str) -> PreOpenAssessmentRun | None:
        raise NotImplementedError

    @abstractmethod
    def get_by_session_date(
        self,
        *,
        external_account_id: str,
        target_session_date: date,
        strategy_id: str = "pre_open_put_check_v1",
    ) -> PreOpenAssessmentRun | None:
        raise NotImplementedError

    @abstractmethod
    def list_runs(
        self,
        *,
        external_account_id: str | None = None,
        limit: int = 20,
    ) -> list[PreOpenAssessmentRun]:
        raise NotImplementedError

    @abstractmethod
    def timeline_runs(
        self, *, external_account_id: str, start: datetime, end: datetime,
        symbols: list[str], cursor_at: datetime | None, cursor_id: str | None, limit: int,
    ) -> list[PreOpenAssessmentRun]:
        raise NotImplementedError

    @abstractmethod
    def upsert_run(
        self,
        run: PreOpenAssessmentRun,
    ) -> PreOpenAssessmentRun:
        raise NotImplementedError


class SchedulerJobRunRepository(ABC):
    @abstractmethod
    def create_run(
        self, run: SchedulerJobRun, *, update_task_state: bool = True, lease_owner: str | None = None,
    ) -> SchedulerJobRun:
        raise NotImplementedError

    @abstractmethod
    def list_runs(
        self,
        *,
        external_account_id: str | None = None,
        job_key: str | None = None,
        limit: int = 50,
    ) -> list[SchedulerJobRun]:
        raise NotImplementedError


class SchedulerTaskStateRepository(ABC):
    @abstractmethod
    def get_state(
        self,
        *,
        external_account_id: str | None,
        job_key: str,
    ) -> SchedulerTaskState | None:
        raise NotImplementedError

    @abstractmethod
    def list_states(
        self,
        *,
        external_account_id: str | None = None,
        job_key: str | None = None,
        limit: int = 100,
    ) -> list[SchedulerTaskState]:
        raise NotImplementedError

    @abstractmethod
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
        raise NotImplementedError

    @abstractmethod
    def renew_lease(
        self, *, external_account_id: str, job_key: str, lease_owner: str,
        now: datetime, lease_expires_at: datetime,
    ) -> bool:
        raise NotImplementedError

    @abstractmethod
    def release_lease(
        self,
        *,
        external_account_id: str | None,
        job_key: str,
        lease_owner: str,
    ) -> SchedulerTaskState | None:
        raise NotImplementedError

    @abstractmethod
    def upsert_from_run(self, run: SchedulerJobRun) -> SchedulerTaskState:
        raise NotImplementedError


class StrategyAuditEventRepository(ABC):
    @abstractmethod
    def create_event(self, request: CreateStrategyAuditEventRequest) -> StrategyAuditEvent:
        raise NotImplementedError

    @abstractmethod
    def list_events(
        self,
        *,
        external_account_id: str | None = None,
        mode: str | None = None,
        source: str | None = None,
        strategy: str | None = None,
        action: str | None = None,
        warning_only: bool = False,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[StrategyAuditEvent]:
        raise NotImplementedError


class StrategyExperimentRepository(ABC):
    @abstractmethod
    def create_proposal(self, request: CreateStrategyProposalRequest) -> StrategyProposal:
        raise NotImplementedError

    @abstractmethod
    def get_proposal(self, proposal_id: str) -> StrategyProposal | None:
        raise NotImplementedError

    @abstractmethod
    def update_proposal_status(
        self,
        proposal_id: str,
        *,
        status: StrategyProposalStatus,
        approved_at: datetime | None = None,
        rejected_at: datetime | None = None,
    ) -> StrategyProposal:
        raise NotImplementedError

    @abstractmethod
    def list_proposals(
        self,
        *,
        external_account_id: str | None = None,
        strategy_id: str | None = None,
        status: StrategyProposalStatus | None = None,
        statuses: Collection[StrategyProposalStatus] | None = None,
        mode: ExecutionMode | None = None,
        symbol: str | None = None,
        symbols: Collection[str] | None = None,
        proposal_ids: Collection[str] | None = None,
        proposed_actions: Collection[str] | None = None,
        limit: int | None = 20,
    ) -> list[StrategyProposal]:
        raise NotImplementedError

    @abstractmethod
    def iter_proposals(
        self,
        *,
        external_account_id: str | None = None,
        strategy_id: str | None = None,
        status: StrategyProposalStatus | None = None,
        mode: ExecutionMode | None = None,
    ) -> Iterator[StrategyProposal]:
        raise NotImplementedError

    @abstractmethod
    def create_run(self, request: CreateStrategyRunRequest) -> StrategyRun:
        raise NotImplementedError

    @abstractmethod
    def list_runs(
        self,
        *,
        external_account_id: str | None = None,
        strategy_id: str | None = None,
        status: StrategyRunStatus | None = None,
        statuses: Collection[StrategyRunStatus] | None = None,
        mode: ExecutionMode | None = None,
        symbol: str | None = None,
        order_id: str | None = None,
        proposal_id: str | None = None,
        proposal_ids: Collection[str] | None = None,
        run_types: Collection[str] | None = None,
        limit: int | None = 20,
    ) -> list[StrategyRun]:
        raise NotImplementedError

    @abstractmethod
    def get_latest_run_for_proposal(
        self,
        *,
        proposal_id: str,
        strategy_id: str,
        run_types: set[str],
    ) -> StrategyRun | None:
        raise NotImplementedError

    @abstractmethod
    def list_latest_runs_by_proposal(
        self,
        *,
        external_account_id: str | None = None,
        strategy_id: str | None = None,
        mode: ExecutionMode | None = None,
        run_types: Collection[str],
        proposal_ids: Collection[str] | None = None,
    ) -> list[StrategyRun]:
        raise NotImplementedError

    @abstractmethod
    def list_runs_for_order_ids(
        self,
        *,
        external_account_id: str,
        strategy_id: str,
        mode: ExecutionMode,
        order_ids: Collection[str],
    ) -> list[StrategyRun]:
        raise NotImplementedError

    @abstractmethod
    def get_covered_call_activity_aggregate(
        self,
        *,
        external_account_id: str | None = None,
        mode: ExecutionMode | None = None,
    ) -> dict[str, object]:
        raise NotImplementedError

    @abstractmethod
    def iter_runs(
        self,
        *,
        external_account_id: str | None = None,
        strategy_id: str | None = None,
        mode: ExecutionMode | None = None,
        order_id: str | None = None,
        proposal_ids: Collection[str] | None = None,
    ) -> Iterator[StrategyRun]:
        raise NotImplementedError

    @abstractmethod
    def create_signal(self, request: CreateStrategySignalRequest) -> StrategySignal:
        raise NotImplementedError

    @abstractmethod
    def list_signals(
        self,
        *,
        external_account_id: str | None = None,
        strategy_id: str | None = None,
        mode: ExecutionMode | None = None,
        run_id: str | None = None,
        proposal_id: str | None = None,
        limit: int | None = 20,
    ) -> list[StrategySignal]:
        raise NotImplementedError

    @abstractmethod
    def iter_signals(
        self,
        *,
        external_account_id: str | None = None,
        strategy_id: str | None = None,
        mode: ExecutionMode | None = None,
        run_id: str | None = None,
        proposal_id: str | None = None,
    ) -> Iterator[StrategySignal]:
        raise NotImplementedError

    @abstractmethod
    def list_signals_for_run_or_order_ids(
        self,
        *,
        external_account_id: str,
        strategy_id: str,
        mode: ExecutionMode,
        run_ids: Collection[str],
        order_ids: Collection[str],
    ) -> list[StrategySignal]:
        raise NotImplementedError

    @abstractmethod
    def create_review(self, request: CreateStrategyReviewRequest) -> StrategyReview:
        raise NotImplementedError

    @abstractmethod
    def list_reviews(
        self,
        *,
        external_account_id: str | None = None,
        strategy_id: str | None = None,
        mode: ExecutionMode | None = None,
        limit: int | None = 20,
    ) -> list[StrategyReview]:
        raise NotImplementedError

    @abstractmethod
    def create_advisor_run(self, request: CreateStrategyAdvisorRunRequest) -> StrategyAdvisorRun:
        raise NotImplementedError

    @abstractmethod
    def record_advisor_intake(
        self,
        *,
        external_account_id: str,
        source: str,
        mode: ExecutionMode,
        advisor_run_id: str | None,
        proposal_requests: list[CreateStrategyProposalRequest],
        review_requests: list[CreateStrategyReviewRequest],
        response_payload: dict,
        recorded_at: datetime,
    ) -> tuple[list[StrategyProposal], list[StrategyReview], StrategyAdvisorRun | None]:
        raise NotImplementedError

    @abstractmethod
    def mark_advisor_run_recorded(
        self,
        advisor_run_id: str,
        *,
        recorded_at: datetime,
        proposal_count: int,
        review_count: int,
        response_payload: dict | None = None,
    ) -> StrategyAdvisorRun:
        raise NotImplementedError

    @abstractmethod
    def list_advisor_runs(
        self,
        *,
        external_account_id: str | None = None,
        source: str | None = None,
        mode: ExecutionMode | None = None,
        limit: int = 20,
    ) -> list[StrategyAdvisorRun]:
        raise NotImplementedError
