from __future__ import annotations

import hashlib
import json
import logging
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable
from zoneinfo import ZoneInfo

from stocks_tool.application.services.covered_call.candidate import (
    annualize_income_yield as compute_annualized_income_yield,
    build_candidate as build_covered_call_candidate,
    build_risk_summary as build_covered_call_risk_summary,
    days_to_expiration as compute_days_to_expiration,
    monitor_action as compute_monitor_action,
    proposal_confidence as compute_proposal_confidence,
    quote_mid as compute_quote_mid,
    safe_pct as compute_safe_pct,
)
from stocks_tool.application.services.covered_call.order_lifecycle import (
    build_order_request as build_covered_call_order_request,
    latest_runs_by_proposal as covered_call_latest_runs_by_proposal,
    normalize_symbol as normalize_covered_call_symbol,
    optional_decimal as optional_covered_call_decimal,
    order_filled as covered_call_order_filled,
    order_timing_payload as covered_call_order_timing_payload,
    reference_time as covered_call_reference_time,
    roll_order_ids_from_run as covered_call_roll_order_ids_from_run,
    validate_close_order as validate_covered_call_close_order,
    validate_open_sell_order as validate_covered_call_open_sell_order,
    validate_roll_buyback_order as validate_covered_call_roll_buyback_order,
    validate_roll_sell_order as validate_covered_call_roll_sell_order,
)
from stocks_tool.application.services.covered_call.lifecycle import (
    CloseAuthorization,
    ContinueRollAuthorization,
    ContinueSellAuthorization,
    CoveredCallLifecycle,
    CoveredCallLifecycleOrderGateway,
    CoveredCallLifecycleRecorderImpl,
    OpenAuthorization,
    RollAuthorization,
)
from stocks_tool.application.services.covered_call.policy import (
    ADVISOR_SOURCES,
    assert_order_execution_policy,
)
from stocks_tool.application.services.orders import (
    OrderService,
    TradingIntentConflictError,
    TradingIntentOutcomeUnknownError,
    TradingIntentRejectedError,
)
from stocks_tool.application.services.order_authorization import (
    OrderAuthorizationError,
    OrderAuthorizationService,
)
from stocks_tool.application.services.option_snapshot_planner import ranked_otm_call_symbols
from stocks_tool.core.config import Settings
from stocks_tool.domain.enums import (
    AssetType,
    BrokerName,
    ExecutionMode,
    MarketEventSeverity,
    OptionRight,
    OrderSide,
    OrderStatus,
    RiskStatus,
    StrategyProposalStatus,
    StrategyRunStatus,
    StrategySignalType,
    TradingIntentState,
    TradingOperation,
)
from stocks_tool.domain.models import (
    AccountSnapshot,
    CloseCoveredCallProposalRequest,
    ContinueCoveredCallRollRequest,
    CoveredCallCandidate,
    CoveredCallCloseResult,
    CoveredCallExecutionResult,
    CoveredCallMonitorResult,
    CoveredCallPreviewResult,
    CoveredCallProposalResult,
    CoveredCallRollExecutionResult,
    CoveredCallRollProposalResult,
    CoveredCallRiskSummary,
    CreateCoveredCallRollProposalRequest,
    CreateOrderRequest,
    CreateStrategyAuditEventRequest,
    CreateStrategyProposalRequest,
    CreateStrategyRunRequest,
    CreateStrategySignalRequest,
    ExecuteCoveredCallProposalRequest,
    ExecuteCoveredCallRollProposalRequest,
    OptionChainEntry,
    Order,
    OptionMarketSnapshot,
    PositionSnapshot,
    StrategyProposal,
    TradingActionContext,
)
from stocks_tool.domain.option_symbols import (
    parse_us_option_symbol,
    same_day_expiring_option_positions,
)
from stocks_tool.domain.strategies.common import (
    is_timestamp_fresh as shared_is_timestamp_fresh,
    passes_top_of_book as shared_passes_top_of_book,
    select_nearest_expiration as shared_select_nearest_expiration,
)
from stocks_tool.domain.strategies.covered_call import (
    CoveredCallRules,
    is_covered_call_quote_candidate,
)
from stocks_tool.ports.repository import (
    AccountSnapshotRepository,
    BrokerAccountRepository,
    MarketEventRepository,
    StrategyExperimentRepository,
    StrategyAuditEventRepository,
)
from stocks_tool.ports.broker_gateway import BrokerMarketDataGateway


logger = logging.getLogger(__name__)


class _CoveredCallLifecyclePolicy:
    """Typed policy seam used by the lifecycle orchestrator."""

    def __init__(
        self,
        *,
        assert_execution_policy: Callable[[StrategyProposal, str, set[str], bool], None],
        authorization_clock: Callable[[], datetime],
        current_candidate: Callable[[StrategyProposal, str], CoveredCallCandidate],
        assert_no_same_day: Callable[[str, ExecutionMode, datetime], None],
        assert_no_unresolved: Callable[[str, ExecutionMode, str | None], None],
        refresh_candidate: Callable[
            [CoveredCallCandidate, str, ExecutionMode, datetime], CoveredCallCandidate
        ],
        ensure_current_snapshot: Callable[[str, ExecutionMode, datetime], None],
        ensure_covered: Callable[[str, CoveredCallCandidate, ExecutionMode, set[str]], None],
        current_mark: Callable[[CoveredCallCandidate, ExecutionMode], Decimal | None],
        parse_roll_payload: Callable[[dict, str], tuple[CoveredCallCandidate, CoveredCallCandidate]],
        validate_roll_provenance: Callable[[StrategyProposal, str, str | None], None],
        validate_roll_buyback: Callable[[Order, StrategyProposal, CoveredCallCandidate], None],
        validate_roll_sell: Callable[[Order, StrategyProposal, CoveredCallCandidate], None],
        refresh_order: Callable[[str], Order],
    ) -> None:
        self.assert_execution_policy = assert_execution_policy
        self.authorization_clock = authorization_clock
        self.current_candidate = current_candidate
        self.assert_no_same_day = assert_no_same_day
        self.assert_no_unresolved = assert_no_unresolved
        self.refresh_candidate = refresh_candidate
        self.ensure_current_snapshot = ensure_current_snapshot
        self.ensure_covered = ensure_covered
        self.current_mark = current_mark
        self.parse_roll_payload = parse_roll_payload
        self.validate_roll_provenance = validate_roll_provenance
        self.validate_roll_buyback = validate_roll_buyback
        self.validate_roll_sell = validate_roll_sell
        self.refresh_order = refresh_order

    def _check_expiry(self, proposal: StrategyProposal) -> None:
        expiry = proposal.expires_at
        if expiry is not None:
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if expiry <= self.authorization_clock():
                raise ValueError(f"Strategy proposal '{proposal.id}' has expired.")

    def authorize_open(
        self,
        *,
        proposal: StrategyProposal,
        request: ExecuteCoveredCallProposalRequest,
        parent_action_intent_id: str | None,
    ) -> OpenAuthorization:
        self._check_expiry(proposal)
        if proposal.status != StrategyProposalStatus.APPROVED:
            raise ValueError(f"Strategy proposal '{proposal.id}' must be approved before execution.")
        if proposal.candidate_payload is None:
            raise ValueError(f"Strategy proposal '{proposal.id}' has no covered call candidate payload.")
        self.assert_execution_policy(
            proposal,
            "execute_covered_call",
            {"local_position_covered", "liquidity_filter", "manual_approval_required"},
            True,
        )
        candidate = self.current_candidate(proposal, proposal.id)
        evaluated_at = self.authorization_clock()
        self.ensure_current_snapshot(proposal.external_account_id, proposal.mode, evaluated_at)
        self.assert_no_same_day(proposal.external_account_id, proposal.mode, datetime.now(timezone.utc))
        self.assert_no_unresolved(proposal.external_account_id, proposal.mode, parent_action_intent_id)
        candidate = self.refresh_candidate(
            candidate,
            proposal.external_account_id,
            proposal.mode,
            evaluated_at,
        )
        self.ensure_covered(
            proposal.external_account_id,
            candidate,
            proposal.mode,
            {proposal.id},
        )
        # Candidate/quote refresh can take long enough for the account
        # snapshot evidence to expire. Recheck immediately before returning
        # the opening authorization; this is a local evidence read and does
        # not trigger a second broker account sync.
        self.ensure_current_snapshot(proposal.external_account_id, proposal.mode, self.authorization_clock())
        self._check_expiry(proposal)
        limit_price = request.limit_price or candidate.call_bid
        if limit_price <= Decimal("0"):
            raise ValueError(f"Strategy proposal '{proposal.id}' has no positive limit price.")
        return OpenAuthorization(candidate=candidate, limit_price=limit_price)

    def authorize_close(
        self,
        *,
        proposal: StrategyProposal,
        request: CloseCoveredCallProposalRequest,
    ) -> CloseAuthorization:
        if proposal.status != StrategyProposalStatus.EXECUTED:
            raise ValueError(f"Strategy proposal '{proposal.id}' must be executed before close.")
        if proposal.candidate_payload is None:
            raise ValueError(f"Strategy proposal '{proposal.id}' has no covered call candidate payload.")
        self.assert_execution_policy(proposal, "close_covered_call", set(), False)
        candidate = self.current_candidate(proposal, proposal.id)
        limit_price = request.limit_price or self.current_mark(candidate, proposal.mode)
        if limit_price is None or limit_price <= Decimal("0"):
            raise ValueError(f"Strategy proposal '{proposal.id}' has no positive close limit price.")
        return CloseAuthorization(candidate=candidate, limit_price=limit_price)

    def authorize_roll(
        self,
        *,
        proposal: StrategyProposal,
        request: ExecuteCoveredCallRollProposalRequest,
    ) -> RollAuthorization:
        self._check_expiry(proposal)
        if proposal.status != StrategyProposalStatus.APPROVED:
            raise ValueError(f"Strategy proposal '{proposal.id}' must be approved before roll execution.")
        if proposal.candidate_payload is None:
            raise ValueError(f"Strategy proposal '{proposal.id}' has no covered call roll payload.")
        self.assert_execution_policy(
            proposal,
            "execute_covered_call_roll",
            {
                "current_call_identified",
                "local_position_covered",
                "roll_out_candidate",
                "liquidity_filter",
                "manual_approval_required",
            },
            True,
        )
        roll_from, roll_to = self.parse_roll_payload(proposal.candidate_payload, proposal.id)
        buyback_limit = request.buyback_limit_price or self.current_mark(roll_from, proposal.mode)
        if buyback_limit is None or buyback_limit <= Decimal("0"):
            raise ValueError(f"Strategy proposal '{proposal.id}' has no positive roll buyback limit price.")
        self._check_expiry(proposal)
        sell_limit = request.sell_limit_price or roll_to.call_bid
        return RollAuthorization(
            roll_from=roll_from,
            roll_to=roll_to,
            buyback_limit=buyback_limit,
            sell_limit=sell_limit,
        )

    def authorize_roll_sell(
        self,
        *,
        proposal: StrategyProposal,
        request: ExecuteCoveredCallRollProposalRequest,
        roll_from: CoveredCallCandidate,
        roll_to: CoveredCallCandidate,
        buyback_order: Order,
        proposed_sell_limit: Decimal,
    ) -> ContinueSellAuthorization:
        del buyback_order
        self._check_expiry(proposal)
        try:
            self.ensure_current_snapshot(
                proposal.external_account_id,
                proposal.mode,
                self.authorization_clock(),
            )
            self.assert_no_same_day(proposal.external_account_id, proposal.mode, datetime.now(timezone.utc))
            roll_to = self.refresh_candidate(
                roll_to,
                proposal.external_account_id,
                proposal.mode,
                self.authorization_clock(),
            )
            self.ensure_covered(
                proposal.external_account_id,
                roll_to,
                proposal.mode,
                {proposal.id, str(proposal.candidate_payload.get("source_proposal_id") or "")},
            )
            self.ensure_current_snapshot(
                proposal.external_account_id,
                proposal.mode,
                self.authorization_clock(),
            )
            self._check_expiry(proposal)
            sell_limit = request.sell_limit_price or proposed_sell_limit
            if sell_limit <= Decimal("0"):
                raise ValueError(f"Strategy proposal '{proposal.id}' has no positive roll sell limit price.")
        except (LookupError, PermissionError, RuntimeError, ValueError):
            raise
        del roll_from
        return ContinueSellAuthorization(sell_order=None, roll_to=roll_to, sell_limit=sell_limit)

    def authorize_continue_preflight(
        self,
        *,
        proposal: StrategyProposal,
        request: ContinueCoveredCallRollRequest,
    ) -> ContinueRollAuthorization:
        if proposal.status != StrategyProposalStatus.APPROVED:
            raise ValueError(f"Strategy proposal '{proposal.id}' must stay approved while a roll buyback is pending.")
        if proposal.candidate_payload is None:
            raise ValueError(f"Strategy proposal '{proposal.id}' has no covered call roll payload.")
        self.assert_execution_policy(
            proposal,
            "continue_covered_call_roll",
            {
                "current_call_identified",
                "local_position_covered",
                "roll_out_candidate",
                "liquidity_filter",
                "manual_approval_required",
            },
            True,
        )
        roll_from, roll_to = self.parse_roll_payload(proposal.candidate_payload, proposal.id)
        self.validate_roll_provenance(proposal, request.buyback_order_id, request.sell_order_id)
        buyback_order = self.refresh_order(request.buyback_order_id)
        self.validate_roll_buyback(buyback_order, proposal, roll_from)
        return ContinueRollAuthorization(roll_from=roll_from, roll_to=roll_to, buyback_order=buyback_order)

    def authorize_continue_sell(
        self,
        *,
        proposal: StrategyProposal,
        request: ContinueCoveredCallRollRequest,
        roll_from: CoveredCallCandidate,
        roll_to: CoveredCallCandidate,
    ) -> ContinueSellAuthorization:
        if request.sell_order_id:
            sell_order = self.refresh_order(request.sell_order_id)
            self.validate_roll_sell(sell_order, proposal, roll_to)
            return ContinueSellAuthorization(sell_order=sell_order, roll_to=roll_to, sell_limit=None)
        self._check_expiry(proposal)
        self.ensure_current_snapshot(
            proposal.external_account_id,
            proposal.mode,
            self.authorization_clock(),
        )
        self.assert_no_same_day(proposal.external_account_id, proposal.mode, datetime.now(timezone.utc))
        roll_to = self.refresh_candidate(
            roll_to,
            proposal.external_account_id,
            proposal.mode,
            self.authorization_clock(),
        )
        self.ensure_covered(
            proposal.external_account_id,
            roll_to,
            proposal.mode,
            {proposal.id, str(proposal.candidate_payload.get("source_proposal_id") or "")},
        )
        self.ensure_current_snapshot(
            proposal.external_account_id,
            proposal.mode,
            self.authorization_clock(),
        )
        self._check_expiry(proposal)
        sell_limit = request.sell_limit_price or roll_to.call_bid
        if sell_limit <= Decimal("0"):
            raise ValueError(f"Strategy proposal '{proposal.id}' has no positive roll sell limit price.")
        del roll_from
        return ContinueSellAuthorization(sell_order=None, roll_to=roll_to, sell_limit=sell_limit)


class CoveredCallStrategyService:
    strategy_id = "covered_call_v1"
    open_proposal_actions = {"sell_covered_call", "roll_covered_call"}
    advisor_sources = ADVISOR_SOURCES

    def __init__(
        self,
        *,
        settings: Settings,
        broker_accounts: BrokerAccountRepository,
        account_snapshots: AccountSnapshotRepository,
        experiments: StrategyExperimentRepository,
        longbridge_adapter: BrokerMarketDataGateway,
        order_service: OrderService | None = None,
        order_authorization: OrderAuthorizationService | None = None,
        market_events: MarketEventRepository | None = None,
        audit_events: StrategyAuditEventRepository | None = None,
        authorization_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.broker_accounts = broker_accounts
        self.account_snapshots = account_snapshots
        self.experiments = experiments
        self.longbridge_adapter = longbridge_adapter
        self.order_service = order_service
        self.order_authorization = order_authorization
        self.market_events = market_events
        self.audit_events = audit_events
        self.authorization_clock = authorization_clock or (lambda: datetime.now(timezone.utc))
        self.new_york = ZoneInfo("America/New_York")
        self.lifecycle = CoveredCallLifecycle(
            policy=_CoveredCallLifecyclePolicy(
                assert_execution_policy=lambda proposal, action, required_checks, require_manual_approval: self._assert_order_execution_policy(
                    proposal=proposal,
                    action=action,
                    required_checks=required_checks,
                    require_manual_approval=require_manual_approval,
                ),
                authorization_clock=self.authorization_clock,
                current_candidate=lambda proposal, proposal_id: self._current_short_call_candidate(
                    proposal,
                    proposal_id=proposal_id,
                ),
                assert_no_same_day=lambda external_account_id, mode, as_of: self._assert_no_same_day_expiring_option_positions(
                    external_account_id=external_account_id,
                    mode=mode,
                    as_of=as_of,
                ),
                assert_no_unresolved=lambda external_account_id, mode, exclude_action_intent_id: self._assert_no_unresolved_entry_intents(
                    external_account_id=external_account_id,
                    mode=mode,
                    exclude_action_intent_id=exclude_action_intent_id,
                ),
                refresh_candidate=lambda candidate, external_account_id, mode, evaluated_at: self._refresh_entry_authorization_candidate(
                    candidate=candidate,
                    external_account_id=external_account_id,
                    mode=mode,
                    evaluated_at=evaluated_at,
                ),
                ensure_current_snapshot=lambda external_account_id, mode, evaluated_at: self._ensure_current_account_snapshot(
                    external_account_id=external_account_id,
                    mode=mode,
                    evaluated_at=evaluated_at,
                ),
                ensure_covered=lambda external_account_id, candidate, mode, excluded_proposal_ids: self._ensure_latest_position_still_covers(
                    external_account_id=external_account_id,
                    candidate=candidate,
                    mode=mode,
                    excluded_proposal_ids=excluded_proposal_ids,
                ),
                current_mark=lambda candidate, mode: self._current_call_mark(candidate=candidate, mode=mode),
                parse_roll_payload=lambda payload, proposal_id: self._parse_roll_payload(
                    payload,
                    proposal_id=proposal_id,
                ),
                validate_roll_provenance=lambda proposal, buyback_order_id, sell_order_id: self._validate_roll_order_provenance(
                    proposal=proposal,
                    buyback_order_id=buyback_order_id,
                    sell_order_id=sell_order_id,
                ),
                validate_roll_buyback=lambda order, proposal, roll_from: self._validate_roll_buyback_order(
                    buyback_order=order,
                    proposal=proposal,
                    roll_from=roll_from,
                ),
                validate_roll_sell=lambda order, proposal, roll_to: self._validate_roll_sell_order(
                    sell_order=order,
                    proposal=proposal,
                    roll_to=roll_to,
                ),
                refresh_order=lambda order_id: self.order_service.refresh_order(order_id),
            ),
            orders=CoveredCallLifecycleOrderGateway(
                order_service=order_service,
                strategy_id=self.strategy_id,
            ),
            recorder=CoveredCallLifecycleRecorderImpl(
                experiments=experiments,
                strategy_id=self.strategy_id,
                mark_roll_source_rolled=self._mark_roll_source_rolled,
            ),
            prebroker_phase=self._known_prebroker_phase,
            mark_child_failure=self._mark_public_action_for_child_failure,
            mark_persistence_failure=self._mark_public_action_unknown,
        )

    def _prepare_public_action(
        self,
        *,
        proposal: StrategyProposal,
        idempotency_key: str | None,
        action: str,
        request_payload: dict,
    ) -> tuple[str | None, dict | None]:
        if idempotency_key is None:
            return None, None
        canonical_payload = {
            "action": action,
            "proposal_id": proposal.id,
            "request": request_payload,
        }
        request_hash = hashlib.sha256(
            json.dumps(
                canonical_payload,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        prepared = self.order_service.prepare_trade_action(
            external_account_id=proposal.external_account_id,
            broker=BrokerName.LONGBRIDGE,
            mode=proposal.mode,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            action_context=TradingActionContext(
                action=action,
                strategy_id=self.strategy_id,
                entity_id=proposal.id,
            ),
            request_payload=canonical_payload,
        )
        parent = prepared.intent
        if not prepared.created:
            if parent.state == TradingIntentState.PERSISTED and parent.response_payload:
                return parent.id, parent.response_payload
            if parent.state in {
                TradingIntentState.REJECTED,
                TradingIntentState.RESOLVED_NO_ORDER,
            }:
                raise TradingIntentRejectedError(parent.id, parent.last_error)
            raise TradingIntentOutcomeUnknownError(parent.id)
        try:
            self.order_service.mark_trade_action_submitting(parent.id)
        except Exception as exc:
            self._mark_public_action_unknown(parent.id, exc)
            raise TradingIntentOutcomeUnknownError(parent.id) from exc
        return parent.id, None

    def _complete_public_action(self, parent_action_intent_id: str | None, result):
        if parent_action_intent_id is None:
            return result
        response_payload = result.model_dump(mode="json")
        try:
            self.order_service.complete_trade_action(
                parent_action_intent_id,
                response_payload,
            )
        except Exception as exc:
            current = self.order_service.get_trade_action(parent_action_intent_id)
            if (
                current is not None
                and current.state == TradingIntentState.PERSISTED
                and current.response_payload
            ):
                return type(result).model_validate(current.response_payload)
            self._mark_public_action_unknown(parent_action_intent_id, exc)
            raise TradingIntentOutcomeUnknownError(parent_action_intent_id) from exc
        return result

    @contextmanager
    def _known_prebroker_phase(self, parent_action_intent_id: str | None):
        try:
            yield
        except Exception as exc:
            if parent_action_intent_id is not None:
                self._mark_public_action_rejected(parent_action_intent_id, exc)
            raise

    def _mark_public_action_for_child_failure(
        self,
        parent_action_intent_id: str | None,
        exc: Exception,
    ) -> None:
        if parent_action_intent_id is None:
            return
        if isinstance(
            exc,
            (
                TradingIntentRejectedError,
                TradingIntentConflictError,
                LookupError,
                PermissionError,
                ValueError,
                NotImplementedError,
            ),
        ):
            self._mark_public_action_rejected(parent_action_intent_id, exc)
            return
        self._mark_public_action_unknown(parent_action_intent_id, exc)

    def _persist_after_child(
        self,
        parent_action_intent_id: str | None,
        callback,
        *args,
        **kwargs,
    ):
        try:
            return callback(*args, **kwargs)
        except Exception as exc:
            if parent_action_intent_id is not None:
                self._mark_public_action_unknown(parent_action_intent_id, exc)
            raise

    def _mark_public_action_unknown(self, parent_action_intent_id: str | None, exc: Exception) -> None:
        if parent_action_intent_id is None:
            return
        try:
            self.order_service.mark_trade_action_unknown(parent_action_intent_id, str(exc))
        except Exception:
            logger.exception("Failed to mark Covered Call parent action '%s' unknown.", parent_action_intent_id)

    def _mark_public_action_rejected(self, parent_action_intent_id: str, exc: Exception) -> None:
        try:
            self.order_service.mark_trade_action_rejected(parent_action_intent_id, str(exc))
        except Exception:
            logger.exception("Failed to mark Covered Call parent action '%s' rejected.", parent_action_intent_id)

    def preview(
        self,
        *,
        external_account_id: str,
        symbol: str | None = None,
        mode: ExecutionMode = ExecutionMode.PAPER,
        as_of: datetime | None = None,
    ) -> CoveredCallPreviewResult:
        evaluated_at = self._reference_time(as_of)
        self._ensure_account(external_account_id)
        account_snapshot = self._get_latest_account_snapshot(external_account_id, mode=mode)
        position = self._select_position(account_snapshot, symbol=symbol)
        if position is None:
            return CoveredCallPreviewResult(
                external_account_id=external_account_id,
                mode=mode,
                evaluated_at=evaluated_at,
                eligible=False,
                symbol=self._normalize_symbol(symbol) if symbol else None,
                reasons=[
                    "No stock or ETF position with at least 100 shares was found in the latest local account snapshot."
                ],
            )

        normalized_symbol = position.symbol.strip().upper()
        share_quantity = int(position.quantity)
        if share_quantity < self.settings.covered_call_strategy.min_shares:
            return CoveredCallPreviewResult(
                external_account_id=external_account_id,
                mode=mode,
                evaluated_at=evaluated_at,
                eligible=False,
                symbol=normalized_symbol,
                reasons=[
                    f"{normalized_symbol} has {position.quantity} shares; covered calls require at least 100 shares."
                ],
            )

        underlying_quote = self.longbridge_adapter.get_quote(symbol=normalized_symbol, mode=mode)
        expiry_date = self._select_expiration(
            self.longbridge_adapter.list_option_expiry_dates(symbol=normalized_symbol, mode=mode),
            evaluated_at,
        )
        if expiry_date is None:
            return CoveredCallPreviewResult(
                external_account_id=external_account_id,
                mode=mode,
                evaluated_at=evaluated_at,
                eligible=False,
                symbol=normalized_symbol,
                reasons=["No covered-call expiration was available inside the configured DTE window."],
            )

        chain = self.longbridge_adapter.list_option_chain(
            symbol=normalized_symbol,
            expiry_date=expiry_date,
            mode=mode,
        )
        call_symbols = self._call_symbols_for_snapshot(
            chain=chain,
            underlying_price=underlying_quote.last_done,
        )
        if not call_symbols:
            return CoveredCallPreviewResult(
                external_account_id=external_account_id,
                mode=mode,
                evaluated_at=evaluated_at,
                eligible=False,
                symbol=normalized_symbol,
                selected_expiration_date=expiry_date,
                days_to_expiration=self._days_to_expiration(expiry_date, evaluated_at),
                reasons=["The selected option chain did not include standard call contracts."],
            )

        option_quotes = self.longbridge_adapter.get_option_market_snapshots(
            symbols=call_symbols,
            mode=mode,
        )
        candidate_quote = self._select_call_quote(
            quotes=option_quotes,
            underlying_price=underlying_quote.last_done,
            evaluated_at=evaluated_at,
            mode=mode,
        )
        if candidate_quote is None:
            return CoveredCallPreviewResult(
                external_account_id=external_account_id,
                mode=mode,
                evaluated_at=evaluated_at,
                eligible=False,
                symbol=normalized_symbol,
                selected_expiration_date=expiry_date,
                days_to_expiration=self._days_to_expiration(expiry_date, evaluated_at),
                reasons=[
                    "No liquid out-of-the-money call passed the configured delta, OI, volume, and bid/ask filters."
                ],
            )

        contracts = min(
            share_quantity // 100,
            self.settings.covered_call_strategy.max_contracts_per_symbol,
        )
        candidate = self._build_candidate(
            position=position,
            quote=candidate_quote,
            underlying_price=underlying_quote.last_done,
            contracts=contracts,
            evaluated_at=evaluated_at,
        )
        risk = self._build_risk_summary(position=position, candidate=candidate)
        event_warnings = self._event_warnings(
            symbol=normalized_symbol,
            evaluated_at=evaluated_at,
        )
        if event_warnings:
            risk = risk.model_copy(
                update={
                    "status": RiskStatus.WARN,
                    "warnings": [*risk.warnings, *event_warnings],
                }
            )
        return CoveredCallPreviewResult(
            external_account_id=external_account_id,
            mode=mode,
            evaluated_at=evaluated_at,
            eligible=risk.status != RiskStatus.BLOCK,
            symbol=normalized_symbol,
            selected_expiration_date=expiry_date,
            days_to_expiration=candidate.days_to_expiration,
            warnings=risk.warnings,
            candidate=candidate,
            risk=risk,
        )

    def create_proposal(
        self,
        *,
        external_account_id: str,
        symbol: str | None = None,
        mode: ExecutionMode = ExecutionMode.PAPER,
        as_of: datetime | None = None,
    ) -> CoveredCallProposalResult:
        preview = self.preview(
            external_account_id=external_account_id,
            symbol=symbol,
            mode=mode,
            as_of=as_of,
        )
        run = self.experiments.create_run(
            CreateStrategyRunRequest(
                strategy_id=self.strategy_id,
                external_account_id=external_account_id,
                mode=mode,
                run_type="proposal_preview",
                status=StrategyRunStatus.EXECUTED if preview.eligible else StrategyRunStatus.SKIPPED,
                symbol=preview.symbol,
                summary=(
                    f"Covered call proposal candidate found for {preview.symbol}."
                    if preview.eligible
                    else "Covered call proposal scan did not find an eligible candidate."
                ),
                reason="; ".join(preview.reasons) if preview.reasons else None,
                started_at=preview.evaluated_at,
                completed_at=datetime.now(timezone.utc),
                metrics_payload=preview.model_dump(mode="json"),
            )
        )
        signal = self.experiments.create_signal(
            CreateStrategySignalRequest(
                strategy_id=self.strategy_id,
                external_account_id=external_account_id,
                mode=mode,
                signal_type=StrategySignalType.CANDIDATE if preview.eligible else StrategySignalType.RISK_CHECK,
                symbol=preview.symbol,
                run_id=run.id,
                strength=self._signal_strength(preview),
                summary=(
                    f"Covered call candidate: sell {preview.candidate.call_symbol}."
                    if preview.candidate is not None
                    else "Covered call candidate blocked by readiness filters."
                ),
                detail="; ".join([*preview.reasons, *preview.warnings]) or None,
                source="covered_call_v1",
                signal_payload=preview.model_dump(mode="json"),
                emitted_at=preview.evaluated_at,
            )
        )
        if not preview.eligible or preview.candidate is None or preview.risk is None:
            return CoveredCallProposalResult(preview=preview, run=run, signal=signal)

        existing_proposal = self._find_active_open_proposal(
            external_account_id=external_account_id,
            mode=mode,
            symbol=preview.symbol,
        )
        if existing_proposal is not None:
            duplicate_reason = (
                f"Active covered call proposal {existing_proposal.id} already exists for {preview.symbol}."
            )
            duplicate_run = self.experiments.create_run(
                CreateStrategyRunRequest(
                    strategy_id=self.strategy_id,
                    external_account_id=external_account_id,
                    mode=mode,
                    run_type="proposal_preview",
                    status=StrategyRunStatus.SKIPPED,
                    symbol=preview.symbol,
                    proposal_id=existing_proposal.id,
                    started_at=preview.evaluated_at,
                    completed_at=datetime.now(timezone.utc),
                    summary="Covered call proposal scan skipped an active duplicate.",
                    reason=duplicate_reason,
                    metrics_payload={
                        **preview.model_dump(mode="json"),
                        "existing_proposal_id": existing_proposal.id,
                    },
                )
            )
            duplicate_signal = self.experiments.create_signal(
                CreateStrategySignalRequest(
                    strategy_id=self.strategy_id,
                    external_account_id=external_account_id,
                    mode=mode,
                    signal_type=StrategySignalType.RISK_CHECK,
                    symbol=preview.symbol,
                    run_id=duplicate_run.id,
                    proposal_id=existing_proposal.id,
                    strength=Decimal("0"),
                    summary="Covered call proposal skipped because an active proposal already exists.",
                    detail=duplicate_reason,
                    source="covered_call_v1",
                    signal_payload={
                        "existing_proposal_id": existing_proposal.id,
                        "symbol": preview.symbol,
                    },
                    emitted_at=preview.evaluated_at,
                )
            )
            return CoveredCallProposalResult(
                preview=preview,
                proposal=existing_proposal,
                run=duplicate_run,
                signal=duplicate_signal,
            )

        proposal = self.experiments.create_proposal(
            CreateStrategyProposalRequest(
                strategy_id=self.strategy_id,
                external_account_id=external_account_id,
                mode=mode,
                symbol=preview.symbol,
                title=f"Sell covered call on {preview.symbol}",
                proposed_action="sell_covered_call",
                thesis="Harvest option premium against an existing 100-share lot without adding naked short-call exposure.",
                rationale=self._proposal_rationale(preview),
                confidence=self._proposal_confidence(preview),
                expected_max_loss=preview.risk.max_loss_if_zero,
                expected_max_profit=preview.risk.max_assignment_profit,
                approval_required=True,
                source="covered_call_v1",
                source_run_id=run.id,
                candidate_payload=preview.candidate.model_dump(mode="json"),
                risk_payload=preview.risk.model_dump(mode="json"),
                checks=[
                    "local_position_covered",
                    "otm_call",
                    "delta_window",
                    "liquidity_filter",
                    "manual_approval_required",
                ],
            )
        )
        return CoveredCallProposalResult(
            preview=preview,
            proposal=proposal,
            run=run,
            signal=signal,
        )

    def execute_approved_proposal(
        self,
        proposal_id: str,
        request: ExecuteCoveredCallProposalRequest,
        *,
        idempotency_key: str | None = None,
    ) -> CoveredCallExecutionResult:
        if self.order_service is None:
            raise RuntimeError("Covered call execution requires an order service.")
        proposal = self.experiments.get_proposal(proposal_id)
        if proposal is None:
            raise LookupError(f"Strategy proposal '{proposal_id}' was not found.")
        if proposal.strategy_id != self.strategy_id:
            raise ValueError(f"Strategy proposal '{proposal_id}' is not a covered call proposal.")
        if proposal.proposed_action != "sell_covered_call":
            raise ValueError(f"Strategy proposal '{proposal_id}' is not a covered call sell proposal.")
        parent_action_intent_id, replay_payload = self._prepare_public_action(
            proposal=proposal,
            idempotency_key=idempotency_key,
            action="covered_call_execute",
            request_payload=request.model_dump(mode="json"),
        )
        if replay_payload is not None:
            replay = CoveredCallExecutionResult.model_validate(replay_payload)
            replay.order = replay.order.model_copy(update={"idempotent_replayed": True})
            return replay
        result = self.lifecycle.execute_open(
            proposal=proposal,
            request=request,
            parent_action_intent_id=parent_action_intent_id,
        )
        return self._complete_public_action(parent_action_intent_id, result)

    def close_proposal(
        self,
        proposal_id: str,
        request: CloseCoveredCallProposalRequest,
        *,
        idempotency_key: str | None = None,
    ) -> CoveredCallCloseResult:
        if self.order_service is None:
            raise RuntimeError("Covered call close requires an order service.")
        proposal = self.experiments.get_proposal(proposal_id)
        if proposal is None:
            raise LookupError(f"Strategy proposal '{proposal_id}' was not found.")
        if proposal.strategy_id != self.strategy_id:
            raise ValueError(f"Strategy proposal '{proposal_id}' is not a covered call proposal.")
        parent_action_intent_id, replay_payload = self._prepare_public_action(
            proposal=proposal,
            idempotency_key=idempotency_key,
            action="covered_call_close",
            request_payload=request.model_dump(mode="json"),
        )
        if replay_payload is not None:
            replay = CoveredCallCloseResult.model_validate(replay_payload)
            replay.order = replay.order.model_copy(update={"idempotent_replayed": True})
            return replay
        result = self.lifecycle.close(
            proposal=proposal,
            request=request,
            parent_action_intent_id=parent_action_intent_id,
        )
        return self._complete_public_action(parent_action_intent_id, result)

    def create_roll_proposal(
        self,
        proposal_id: str,
        request: CreateCoveredCallRollProposalRequest,
    ) -> CoveredCallRollProposalResult:
        proposal = self.experiments.get_proposal(proposal_id)
        if proposal is None:
            raise LookupError(f"Strategy proposal '{proposal_id}' was not found.")
        if proposal.strategy_id != self.strategy_id:
            raise ValueError(f"Strategy proposal '{proposal_id}' is not a covered call proposal.")
        if proposal.status != StrategyProposalStatus.EXECUTED:
            raise ValueError(f"Strategy proposal '{proposal_id}' must be executed before roll proposal.")
        if proposal.candidate_payload is None:
            raise ValueError(f"Strategy proposal '{proposal_id}' does not include a covered call candidate payload.")

        active_rolls = self.experiments.list_proposals(
            external_account_id=proposal.external_account_id, mode=proposal.mode,
            strategy_id=self.strategy_id, symbol=proposal.symbol,
            proposed_actions={"roll_covered_call"},
            statuses={StrategyProposalStatus.PENDING, StrategyProposalStatus.APPROVED},
            limit=None,
        )
        if any((row.candidate_payload or {}).get("source_proposal_id") == proposal.id for row in active_rolls):
            raise ValueError("This covered call already has an active roll proposal.")

        current_candidate = self._current_short_call_candidate(proposal, proposal_id=proposal_id)
        current_monitor = self.monitor_proposal(
            proposal_id,
            as_of=request.as_of,
            record_signal=False,
        )
        next_preview = self._preview_roll_candidate(
            external_account_id=proposal.external_account_id,
            symbol=current_candidate.underlying_symbol,
            mode=proposal.mode,
            current_candidate=current_candidate,
            as_of=request.as_of,
            min_new_expiration_date=request.min_new_expiration_date,
        )
        now = datetime.now(timezone.utc)
        run = self.experiments.create_run(
            CreateStrategyRunRequest(
                strategy_id=self.strategy_id,
                external_account_id=proposal.external_account_id,
                mode=proposal.mode,
                run_type="roll_proposal_preview",
                status=StrategyRunStatus.EXECUTED if next_preview.eligible else StrategyRunStatus.SKIPPED,
                symbol=proposal.symbol,
                proposal_id=proposal.id,
                started_at=next_preview.evaluated_at,
                completed_at=now,
                summary=(
                    f"Covered call roll candidate found for {current_candidate.underlying_symbol}."
                    if next_preview.eligible
                    else "Covered call roll scan did not find an eligible next call."
                ),
                reason="; ".join(next_preview.reasons) if next_preview.reasons else None,
                metrics_payload={
                    "current_monitor": current_monitor.model_dump(mode="json", exclude={"signal"}),
                    "next_preview": next_preview.model_dump(mode="json"),
                    "source_proposal_id": proposal.id,
                },
            )
        )
        signal = self.experiments.create_signal(
            CreateStrategySignalRequest(
                strategy_id=self.strategy_id,
                external_account_id=proposal.external_account_id,
                mode=proposal.mode,
                signal_type=StrategySignalType.CANDIDATE if next_preview.eligible else StrategySignalType.RISK_CHECK,
                symbol=proposal.symbol,
                run_id=run.id,
                proposal_id=proposal.id,
                strength=self._signal_strength(next_preview),
                summary=(
                    f"Covered call roll candidate: buy back {current_candidate.call_symbol} and sell "
                    f"{next_preview.candidate.call_symbol}."
                    if next_preview.candidate is not None
                    else "Covered call roll candidate blocked by readiness filters."
                ),
                detail="; ".join([*next_preview.reasons, *next_preview.warnings]) or None,
                source="covered_call_v1",
                signal_payload={
                    "current_monitor": current_monitor.model_dump(mode="json", exclude={"signal"}),
                    "next_preview": next_preview.model_dump(mode="json"),
                    "source_proposal_id": proposal.id,
                },
                emitted_at=next_preview.evaluated_at,
            )
        )
        if not next_preview.eligible or next_preview.candidate is None or next_preview.risk is None:
            return CoveredCallRollProposalResult(
                current_monitor=current_monitor,
                next_preview=next_preview,
                run=run,
                signal=signal,
            )

        roll_proposal = self.experiments.create_proposal(
            CreateStrategyProposalRequest(
                strategy_id=self.strategy_id,
                external_account_id=proposal.external_account_id,
                mode=proposal.mode,
                symbol=current_candidate.underlying_symbol,
                title=f"Roll covered call on {current_candidate.underlying_symbol}",
                proposed_action="roll_covered_call",
                thesis=(
                    "Buy back the current short call and sell a later out-of-the-money call while keeping "
                    "the position covered."
                ),
                rationale=self._roll_proposal_rationale(
                    current_candidate=current_candidate,
                    current_monitor=current_monitor,
                    next_preview=next_preview,
                ),
                confidence=self._proposal_confidence(next_preview),
                expected_max_loss=next_preview.risk.max_loss_if_zero,
                expected_max_profit=next_preview.risk.max_assignment_profit,
                approval_required=True,
                source="covered_call_v1",
                source_run_id=run.id,
                candidate_payload={
                    "roll_from": current_candidate.model_dump(mode="json"),
                    "roll_to": next_preview.candidate.model_dump(mode="json"),
                    "source_proposal_id": proposal.id,
                },
                risk_payload={
                    "next_risk": next_preview.risk.model_dump(mode="json"),
                    "current_monitor": current_monitor.model_dump(mode="json", exclude={"signal"}),
                    "estimated_buyback_debit": (
                        str(current_monitor.estimated_buyback_debit)
                        if current_monitor.estimated_buyback_debit is not None
                        else None
                    ),
                    "estimated_open_pnl": (
                        str(current_monitor.estimated_open_pnl)
                        if current_monitor.estimated_open_pnl is not None
                        else None
                    ),
                },
                checks=[
                    "current_call_identified",
                    "local_position_covered",
                    "roll_out_candidate",
                    "liquidity_filter",
                    "manual_approval_required",
                ],
            )
        )
        return CoveredCallRollProposalResult(
            current_monitor=current_monitor,
            next_preview=next_preview,
            proposal=roll_proposal,
            run=run,
            signal=signal,
        )

    def _require_roll_source(self, proposal: StrategyProposal) -> None:
        payload = proposal.candidate_payload or {}
        source_id = payload.get("source_proposal_id")
        source = self.experiments.get_proposal(source_id) if isinstance(source_id, str) else None
        if (
            source is None
            or source.id == proposal.id
            or source.status != StrategyProposalStatus.EXECUTED
            or source.external_account_id != proposal.external_account_id
            or source.mode != proposal.mode
            or source.strategy_id != self.strategy_id
            or source.symbol != proposal.symbol
        ):
            raise ValueError("Covered Call roll requires an executed source in the same account and mode.")
        current = self._current_short_call_candidate(source, proposal_id=source.id)
        roll_from, roll_to = self._parse_roll_payload(payload, proposal_id=proposal.id)
        if (
            current.call_symbol != roll_from.call_symbol
            or current.underlying_symbol != roll_from.underlying_symbol
            or current.underlying_symbol != roll_to.underlying_symbol
            or current.expiration_date != roll_from.expiration_date
            or current.call_strike != roll_from.call_strike
            or current.contracts != roll_from.contracts
        ):
            raise ValueError("Covered Call buyback contract or quantity does not match the source position.")

    def execute_approved_roll_proposal(
        self,
        proposal_id: str,
        request: ExecuteCoveredCallRollProposalRequest,
        *,
        idempotency_key: str | None = None,
    ) -> CoveredCallRollExecutionResult:
        if self.order_service is None:
            raise RuntimeError("Covered call roll execution requires an order service.")
        proposal = self.experiments.get_proposal(proposal_id)
        if proposal is None:
            raise LookupError(f"Strategy proposal '{proposal_id}' was not found.")
        if proposal.strategy_id != self.strategy_id or proposal.proposed_action != "roll_covered_call":
            raise ValueError(f"Strategy proposal '{proposal_id}' is not a covered call roll proposal.")
        parent_action_intent_id, replay_payload = self._prepare_public_action(
            proposal=proposal,
            idempotency_key=idempotency_key,
            action="covered_call_roll_execute",
            request_payload=request.model_dump(mode="json"),
        )
        if replay_payload is not None:
            replay = CoveredCallRollExecutionResult.model_validate(replay_payload)
            replay.buyback_order = replay.buyback_order.model_copy(update={"idempotent_replayed": True})
            if replay.sell_order is not None:
                replay.sell_order = replay.sell_order.model_copy(update={"idempotent_replayed": True})
            return replay
        with self._known_prebroker_phase(parent_action_intent_id):
            self._require_roll_source(proposal)
            self._assert_no_unresolved_entry_intents(
                external_account_id=proposal.external_account_id,
                mode=proposal.mode,
                exclude_action_intent_id=parent_action_intent_id,
            )
        result = self.lifecycle.execute_roll(
            proposal=proposal,
            request=request,
            parent_action_intent_id=parent_action_intent_id,
        )
        return self._complete_public_action(parent_action_intent_id, result)

    def continue_roll_proposal(
        self,
        proposal_id: str,
        request: ContinueCoveredCallRollRequest,
        *,
        idempotency_key: str | None = None,
    ) -> CoveredCallRollExecutionResult:
        if self.order_service is None:
            raise RuntimeError("Covered call roll continuation requires an order service.")
        proposal = self.experiments.get_proposal(proposal_id)
        if proposal is None:
            raise LookupError(f"Strategy proposal '{proposal_id}' was not found.")
        if proposal.strategy_id != self.strategy_id or proposal.proposed_action != "roll_covered_call":
            raise ValueError(f"Strategy proposal '{proposal_id}' is not a covered call roll proposal.")
        parent_action_intent_id, replay_payload = self._prepare_public_action(
            proposal=proposal,
            idempotency_key=idempotency_key,
            action="covered_call_roll_continue",
            request_payload=request.model_dump(mode="json"),
        )
        if replay_payload is not None:
            replay = CoveredCallRollExecutionResult.model_validate(replay_payload)
            replay.buyback_order = replay.buyback_order.model_copy(update={"idempotent_replayed": True})
            if replay.sell_order is not None:
                replay.sell_order = replay.sell_order.model_copy(update={"idempotent_replayed": True})
            return replay
        result = self.lifecycle.continue_roll(
            proposal=proposal,
            request=request,
            parent_action_intent_id=parent_action_intent_id,
        )
        return self._complete_public_action(parent_action_intent_id, result)

    def reconcile_pending_lifecycle(
        self,
        *,
        external_account_id: str,
        as_of: datetime | None = None,
        mode: ExecutionMode = ExecutionMode.PAPER,
        idempotency_key: str | None = None,
    ) -> dict[str, int]:
        if self.order_service is None:
            raise RuntimeError("Covered call lifecycle reconciliation requires an order service.")
        evaluated_at = self._reference_time(as_of)
        active_proposals = self.experiments.list_proposals(
            external_account_id=external_account_id,
            strategy_id=self.strategy_id,
            statuses=(
                StrategyProposalStatus.PENDING,
                StrategyProposalStatus.APPROVED,
                StrategyProposalStatus.EXECUTED,
            ),
            mode=mode,
            limit=None,
        )
        active_proposal_ids = {proposal.id for proposal in active_proposals}
        runs = self.experiments.list_latest_runs_by_proposal(
            external_account_id=external_account_id,
            strategy_id=self.strategy_id,
            mode=mode,
            proposal_ids=active_proposal_ids,
            run_types={
                "proposal_execution",
                "open_lifecycle_refresh",
                "proposal_close",
                "roll_execution",
                "roll_continuation",
            },
        )
        execution_runs = self._latest_runs_by_proposal(runs, {"proposal_execution", "open_lifecycle_refresh"})
        close_runs = self._latest_runs_by_proposal(runs, {"proposal_close"})
        roll_runs = self._latest_runs_by_proposal(runs, {"roll_execution", "roll_continuation"})
        result = {
            "sell_orders_refreshed": 0,
            "sell_orders_executed": 0,
            "close_orders_refreshed": 0,
            "closed_proposals": 0,
            "roll_buyback_orders_refreshed": 0,
            "roll_sell_orders_refreshed": 0,
            "roll_sell_orders_submitted": 0,
            "roll_sell_orders_waiting_confirmation": 0,
            "rolls_executed": 0,
        }

        for proposal in active_proposals:
            if proposal.status != StrategyProposalStatus.APPROVED:
                continue
            if proposal.proposed_action != "sell_covered_call":
                continue
            execution_run = execution_runs.get(proposal.id)
            if execution_run is None or not execution_run.order_id:
                continue
            candidate = self._current_short_call_candidate(proposal, proposal_id=proposal.id)
            sell_order = self.order_service.refresh_order(execution_run.order_id)
            self._validate_open_sell_order(
                sell_order=sell_order,
                proposal=proposal,
                candidate=candidate,
            )
            result["sell_orders_refreshed"] += 1
            self._record_open_lifecycle_run(
                proposal=proposal,
                sell_order=sell_order,
                candidate=candidate,
                evaluated_at=evaluated_at,
            )
            if self._order_filled(sell_order):
                self.experiments.update_proposal_status(
                    proposal.id,
                    status=StrategyProposalStatus.EXECUTED,
                )
                self._record_lifecycle_signal(
                    proposal=proposal,
                    summary=f"Covered call sell filled for {candidate.call_symbol}.",
                    detail=f"Sell order {sell_order.id} is filled.",
                    emitted_at=evaluated_at,
                )
                result["sell_orders_executed"] += 1

        for proposal in active_proposals:
            if proposal.status != StrategyProposalStatus.EXECUTED:
                continue
            if proposal.proposed_action not in self.open_proposal_actions:
                continue
            close_run = close_runs.get(proposal.id)
            if close_run is None or not close_run.order_id:
                continue
            candidate = self._current_short_call_candidate(proposal, proposal_id=proposal.id)
            close_order = self.order_service.refresh_order(close_run.order_id)
            self._validate_close_order(
                close_order=close_order,
                proposal=proposal,
                candidate=candidate,
            )
            result["close_orders_refreshed"] += 1
            if self._order_filled(close_order):
                self.experiments.update_proposal_status(
                    proposal.id,
                    status=StrategyProposalStatus.CLOSED,
                )
                self._record_lifecycle_signal(
                    proposal=proposal,
                    summary=f"Covered call close filled for {candidate.call_symbol}.",
                    detail=f"Close order {close_order.id} is filled.",
                    emitted_at=evaluated_at,
                )
                result["closed_proposals"] += 1

        for proposal in active_proposals:
            if proposal.status != StrategyProposalStatus.APPROVED:
                continue
            if proposal.proposed_action != "roll_covered_call" or proposal.candidate_payload is None:
                continue
            roll_run = roll_runs.get(proposal.id)
            if roll_run is None:
                continue
            roll_payload = roll_run.metrics_payload or {}
            buyback_order_id = roll_payload.get("buyback_order_id") or roll_run.order_id
            if not buyback_order_id:
                continue
            sell_order_id = roll_payload.get("sell_order_id")
            roll_from, roll_to = self._parse_roll_payload(proposal.candidate_payload, proposal_id=proposal.id)
            buyback_order = self.order_service.refresh_order(str(buyback_order_id))
            self._validate_roll_buyback_order(
                buyback_order=buyback_order,
                proposal=proposal,
                roll_from=roll_from,
            )
            result["roll_buyback_orders_refreshed"] += 1
            if not self._order_filled(buyback_order):
                continue

            sell_order = None
            if sell_order_id:
                sell_order = self.order_service.refresh_order(str(sell_order_id))
                self._validate_roll_sell_order(
                    sell_order=sell_order,
                    proposal=proposal,
                    roll_to=roll_to,
                )
                result["roll_sell_orders_refreshed"] += 1
            else:
                # Bulk reconciliation is deliberately read-only in P0. The
                # proposal-specific roll-continue action owns exact trade
                # confirmation and the idempotent sell-to-open submission.
                result["roll_sell_orders_waiting_confirmation"] += 1
                continue

            if self._order_filled(sell_order):
                self._mark_roll_source_rolled(proposal)
                self.experiments.update_proposal_status(
                    proposal.id,
                    status=StrategyProposalStatus.EXECUTED,
                )
                self._record_lifecycle_signal(
                    proposal=proposal,
                    summary=f"Covered call roll filled into {roll_to.call_symbol}.",
                    detail=f"Roll sell order {sell_order.id} is filled.",
                    emitted_at=evaluated_at,
                )
                result["rolls_executed"] += 1

        return result

    def monitor_proposal(
        self,
        proposal_id: str,
        *,
        as_of: datetime | None = None,
        record_signal: bool = True,
    ) -> CoveredCallMonitorResult:
        evaluated_at = self._reference_time(as_of)
        proposal = self.experiments.get_proposal(proposal_id)
        if proposal is None:
            raise LookupError(f"Strategy proposal '{proposal_id}' was not found.")
        if proposal.strategy_id != self.strategy_id:
            raise ValueError(f"Strategy proposal '{proposal_id}' is not a covered call proposal.")
        if proposal.proposed_action not in self.open_proposal_actions:
            raise ValueError(f"Strategy proposal '{proposal_id}' is not an open covered call proposal.")
        if proposal.status != StrategyProposalStatus.EXECUTED:
            raise ValueError(f"Strategy proposal '{proposal_id}' must be executed before monitoring.")
        if proposal.candidate_payload is None:
            raise ValueError(f"Strategy proposal '{proposal_id}' does not include a covered call candidate payload.")

        candidate = self._current_short_call_candidate(proposal, proposal_id=proposal_id)
        underlying_quote = self.longbridge_adapter.get_quote(
            symbol=candidate.underlying_symbol,
            mode=proposal.mode,
        )
        call_quotes = self.longbridge_adapter.get_option_market_snapshots(
            symbols=[candidate.call_symbol],
            mode=proposal.mode,
        )
        call_quote = call_quotes[0] if call_quotes else None
        if call_quote is not None:
            call_quote = self._with_top_of_book(call_quote, mode=proposal.mode)
        call_mark = self._quote_mid(call_quote) if call_quote is not None else None
        estimated_buyback_debit = (
            (call_mark * Decimal(candidate.covered_shares)).quantize(Decimal("0.01"))
            if call_mark is not None
            else None
        )
        estimated_open_pnl = (
            (candidate.premium_income - estimated_buyback_debit).quantize(Decimal("0.01"))
            if estimated_buyback_debit is not None
            else None
        )
        premium_capture_pct = self._safe_pct(estimated_open_pnl, candidate.premium_income)
        days_to_expiration = self._days_to_expiration(candidate.expiration_date, evaluated_at)
        action, reasons = self._covered_call_monitor_action(
            candidate=candidate,
            underlying_price=underlying_quote.last_done,
            premium_capture_pct=premium_capture_pct,
            days_to_expiration=days_to_expiration,
        )
        signal = None
        if record_signal:
            signal = self.experiments.create_signal(
                CreateStrategySignalRequest(
                    strategy_id=self.strategy_id,
                    external_account_id=proposal.external_account_id,
                    mode=proposal.mode,
                    signal_type=StrategySignalType.MONITOR,
                    symbol=proposal.symbol,
                    proposal_id=proposal.id,
                    summary=f"Covered call monitor action: {action}.",
                    detail="; ".join(reasons),
                    source="covered_call_v1",
                    signal_payload={
                        "proposal_id": proposal.id,
                        "underlying_price": str(underlying_quote.last_done),
                        "call_mark": str(call_mark) if call_mark is not None else None,
                        "estimated_open_pnl": str(estimated_open_pnl)
                        if estimated_open_pnl is not None
                        else None,
                        "premium_capture_pct": str(premium_capture_pct)
                        if premium_capture_pct is not None
                        else None,
                        "days_to_expiration": days_to_expiration,
                        "action": action,
                    },
                    emitted_at=evaluated_at,
                )
            )
        return CoveredCallMonitorResult(
            proposal_id=proposal.id,
            external_account_id=proposal.external_account_id,
            symbol=candidate.underlying_symbol,
            evaluated_at=evaluated_at,
            candidate=candidate,
            underlying_price=underlying_quote.last_done,
            call_mark=call_mark,
            estimated_buyback_debit=estimated_buyback_debit,
            estimated_open_pnl=estimated_open_pnl,
            premium_capture_pct=premium_capture_pct,
            days_to_expiration=days_to_expiration,
            action=action,
            reasons=reasons,
            signal=signal,
        )

    def _current_short_call_candidate(self, proposal, *, proposal_id: str) -> CoveredCallCandidate:
        if proposal.candidate_payload is None:
            raise ValueError(f"Strategy proposal '{proposal_id}' does not include a covered call candidate payload.")
        if proposal.proposed_action == "sell_covered_call":
            return CoveredCallCandidate.model_validate(proposal.candidate_payload)
        if proposal.proposed_action == "roll_covered_call":
            _, roll_to = self._parse_roll_payload(proposal.candidate_payload, proposal_id=proposal_id)
            return roll_to
        raise ValueError(f"Strategy proposal '{proposal_id}' is not an open covered call proposal.")

    def _find_active_open_proposal(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        symbol: str | None,
    ):
        if symbol is None:
            return None
        active_statuses = {
            StrategyProposalStatus.PENDING,
            StrategyProposalStatus.APPROVED,
            StrategyProposalStatus.EXECUTED,
        }
        proposals = self.experiments.list_proposals(
            external_account_id=external_account_id,
            strategy_id=self.strategy_id,
            mode=mode,
            symbol=symbol,
            statuses=active_statuses,
            proposed_actions=self.open_proposal_actions,
            limit=None,
        )
        for proposal in proposals:
            if proposal.symbol == symbol:
                return proposal
        return None

    def _mark_roll_source_rolled(self, proposal) -> None:
        if proposal.candidate_payload is None:
            return
        source_proposal_id = proposal.candidate_payload.get("source_proposal_id")
        if not source_proposal_id:
            return
        source_proposal = self.experiments.get_proposal(source_proposal_id)
        if source_proposal is None or source_proposal.status != StrategyProposalStatus.EXECUTED:
            return
        self.experiments.update_proposal_status(
            source_proposal.id,
            status=StrategyProposalStatus.ROLLED,
        )

    def _record_lifecycle_signal(
        self,
        *,
        proposal,
        summary: str,
        detail: str,
        emitted_at: datetime,
    ) -> None:
        self.experiments.create_signal(
            CreateStrategySignalRequest(
                strategy_id=self.strategy_id,
                external_account_id=proposal.external_account_id,
                mode=proposal.mode,
                signal_type=StrategySignalType.EXECUTION,
                symbol=proposal.symbol,
                proposal_id=proposal.id,
                summary=summary,
                detail=detail,
                source="covered_call_v1",
                emitted_at=emitted_at,
            )
        )

    @staticmethod
    def _order_timing_payload(order: Order, *, prefix: str = "order") -> dict[str, str | None]:
        return covered_call_order_timing_payload(order, prefix=prefix)

    def _record_open_lifecycle_run(
        self,
        *,
        proposal,
        sell_order: Order,
        candidate: CoveredCallCandidate,
        evaluated_at: datetime,
    ) -> None:
        sequence_status = "sell_filled" if self._order_filled(sell_order) else "sell_submitted_waiting_fill"
        reason = None if self._order_filled(sell_order) else (
            "Sell-to-open order is working; proposal stays approved until the short call is filled."
        )
        self.experiments.create_run(
            CreateStrategyRunRequest(
                strategy_id=self.strategy_id,
                external_account_id=proposal.external_account_id,
                mode=proposal.mode,
                run_type="open_lifecycle_refresh",
                status=StrategyRunStatus.EXECUTED,
                symbol=proposal.symbol,
                proposal_id=proposal.id,
                order_id=sell_order.id,
                started_at=evaluated_at,
                completed_at=evaluated_at,
                summary=f"Refreshed covered call sell order for {candidate.call_symbol}.",
                reason=reason,
                metrics_payload={
                    "proposal_id": proposal.id,
                    "order_id": sell_order.id,
                    "sequence_status": sequence_status,
                    "sell_status": sell_order.status.value,
                    **self._order_timing_payload(sell_order),
                    "candidate": candidate.model_dump(mode="json"),
                },
            )
        )

    def _record_roll_lifecycle_run(
        self,
        *,
        proposal,
        buyback_order: Order,
        sell_order: Order,
        roll_from: CoveredCallCandidate,
        roll_to: CoveredCallCandidate,
        sell_limit: Decimal,
        evaluated_at: datetime,
    ) -> None:
        sequence_status = (
            "roll_filled" if self._order_filled(sell_order) else "roll_sell_submitted_waiting_fill"
        )
        reason = None if self._order_filled(sell_order) else (
            "Sell-to-open order is working; roll stays pending until the new short call is filled."
        )
        run = self.experiments.create_run(
            CreateStrategyRunRequest(
                strategy_id=self.strategy_id,
                external_account_id=proposal.external_account_id,
                mode=proposal.mode,
                run_type="roll_continuation",
                status=StrategyRunStatus.EXECUTED,
                symbol=proposal.symbol,
                proposal_id=proposal.id,
                order_id=sell_order.id,
                started_at=evaluated_at,
                completed_at=evaluated_at,
                summary=f"Automatically continued covered call roll into {roll_to.call_symbol}.",
                reason=reason,
                metrics_payload={
                    "proposal_id": proposal.id,
                    "sequence_status": sequence_status,
                    "buyback_order_id": buyback_order.id,
                    "sell_order_id": sell_order.id,
                    "buyback_status": buyback_order.status.value,
                    "sell_status": sell_order.status.value,
                    **self._order_timing_payload(buyback_order, prefix="buyback_order"),
                    **self._order_timing_payload(sell_order, prefix="sell_order"),
                    "sell_limit_price": str(sell_limit),
                    "roll_from": roll_from.model_dump(mode="json"),
                    "roll_to": roll_to.model_dump(mode="json"),
                },
            )
        )
        self.experiments.create_signal(
            CreateStrategySignalRequest(
                strategy_id=self.strategy_id,
                external_account_id=proposal.external_account_id,
                mode=proposal.mode,
                signal_type=StrategySignalType.EXECUTION,
                symbol=proposal.symbol,
                run_id=run.id,
                proposal_id=proposal.id,
                summary=f"Covered call roll lifecycle submitted {roll_to.call_symbol}.",
                detail=reason,
                source="covered_call_v1",
                signal_payload={
                    "sequence_status": sequence_status,
                    "buyback_order_id": buyback_order.id,
                    "sell_order_id": sell_order.id,
                },
                emitted_at=evaluated_at,
            )
        )

    def _ensure_account(self, external_account_id: str) -> None:
        account = self.broker_accounts.get_by_external_account_id(external_account_id)
        if account is None or account.broker != BrokerName.LONGBRIDGE:
            raise LookupError(f"No local Longbridge broker account was found for '{external_account_id}'.")

    def _assert_order_execution_policy(
        self,
        *,
        proposal: StrategyProposal,
        action: str,
        required_checks: set[str],
        require_manual_approval: bool,
    ) -> None:
        assert_order_execution_policy(
            proposal=proposal,
            action=action,
            required_checks=required_checks,
            require_manual_approval=require_manual_approval,
            allow_live_trading=self.settings.allow_live_trading,
            advisor_sources=self.advisor_sources,
        )

    def _get_latest_account_snapshot(
        self,
        external_account_id: str,
        *,
        mode: ExecutionMode,
    ) -> AccountSnapshot:
        snapshot = self.account_snapshots.get_latest_account_snapshot(
            external_account_id=external_account_id,
            mode=mode,
            trusted_only=True,
        )
        if snapshot is None:
            raise LookupError(
                f"No local account snapshot was found for '{external_account_id}'. Run account sync first."
            )
        return snapshot

    def _ensure_current_account_snapshot(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        evaluated_at: datetime,
    ) -> None:
        if self.order_authorization is None:
            raise OrderAuthorizationError(
                "order_authorization_unavailable",
                "Opening broker authorization is unavailable; the Covered Call order was not submitted.",
            )
        self.order_authorization.require_current_account_snapshot(
            external_account_id=external_account_id,
            mode=mode,
            evaluated_at=evaluated_at,
        )

    def _select_position(
        self,
        account_snapshot: AccountSnapshot,
        *,
        symbol: str | None,
    ) -> PositionSnapshot | None:
        normalized_symbol = self._normalize_symbol(symbol) if symbol else None
        eligible_positions = [
            position
            for position in account_snapshot.positions
            if position.asset_type in {AssetType.STOCK, AssetType.ETF}
            and int(position.quantity) >= self.settings.covered_call_strategy.min_shares
        ]
        if normalized_symbol is not None:
            return next(
                (position for position in eligible_positions if position.symbol.upper() == normalized_symbol),
                None,
            )
        if not eligible_positions:
            return None
        return max(eligible_positions, key=lambda position: position.market_value)

    def _ensure_latest_position_still_covers(
        self,
        *,
        external_account_id: str,
        candidate: CoveredCallCandidate,
        mode: ExecutionMode,
        excluded_proposal_ids: set[str] | None = None,
    ) -> None:
        snapshot = self._get_latest_account_snapshot(external_account_id, mode=mode)
        position = next(
            (
                position
                for position in snapshot.positions
                if position.symbol.upper() == candidate.underlying_symbol.upper()
                and position.asset_type in {AssetType.STOCK, AssetType.ETF}
            ),
            None,
        )
        share_quantity = int(position.quantity) if position is not None else 0
        reserved_shares = self._reserved_covered_call_shares(
            external_account_id=external_account_id,
            mode=mode,
            underlying_symbol=candidate.underlying_symbol,
            excluded_proposal_ids=excluded_proposal_ids or set(),
        )
        available_shares = max(0, share_quantity - reserved_shares)
        if available_shares < candidate.covered_shares:
            raise ValueError(
                f"Latest local snapshot has only {available_shares} unreserved shares of "
                f"{candidate.underlying_symbol}; {candidate.covered_shares} are required."
            )

    def _reserved_covered_call_shares(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        underlying_symbol: str,
        excluded_proposal_ids: set[str],
    ) -> int:
        active_statuses = {
            StrategyProposalStatus.PENDING,
            StrategyProposalStatus.APPROVED,
            StrategyProposalStatus.EXECUTED,
        }
        reserved_shares = 0
        reserved_proposal_ids: set[str] = set()
        excluded_proposals = self.experiments.list_proposals(
            external_account_id=external_account_id,
            strategy_id=self.strategy_id,
            proposal_ids=excluded_proposal_ids,
            limit=None,
        )
        excluded_call_symbols: set[str] = set()
        for proposal in excluded_proposals:
            if not isinstance(proposal.candidate_payload, dict):
                continue
            try:
                if proposal.proposed_action == "sell_covered_call":
                    continue
                elif proposal.proposed_action == "roll_covered_call":
                    excluded_candidate, _ = self._parse_roll_payload(
                        proposal.candidate_payload,
                        proposal_id=proposal.id,
                    )
                else:
                    continue
                excluded_call_symbols.add(excluded_candidate.call_symbol.upper())
            except (TypeError, ValueError):
                return 2**31 - 1
        proposals = self.experiments.list_proposals(
            external_account_id=external_account_id,
            strategy_id=self.strategy_id,
            mode=mode,
            symbol=underlying_symbol,
            statuses=active_statuses,
            proposed_actions=self.open_proposal_actions,
            limit=None,
        )
        for proposal in proposals:
            if proposal.id in excluded_proposal_ids:
                continue
            if not isinstance(proposal.candidate_payload, dict):
                continue
            try:
                if proposal.proposed_action == "sell_covered_call":
                    active_candidate = CoveredCallCandidate.model_validate(proposal.candidate_payload)
                elif proposal.proposed_action == "roll_covered_call":
                    _, active_candidate = self._parse_roll_payload(
                        proposal.candidate_payload,
                        proposal_id=proposal.id,
                    )
                else:
                    continue
            except (TypeError, ValueError):
                # An unreadable active reservation is itself unsafe to ignore.
                return 2**31 - 1
            reserved_shares += active_candidate.covered_shares
            reserved_proposal_ids.add(proposal.id)

        linked_order_ids: set[str] = set()
        for run in self.experiments.list_runs(
            external_account_id=external_account_id,
            strategy_id=self.strategy_id,
            mode=mode,
            proposal_ids=reserved_proposal_ids,
            run_types={
                "proposal_execution",
                "open_lifecycle_refresh",
                "proposal_close",
                "roll_execution",
                "roll_continuation",
            },
            limit=None,
        ):
            if run.proposal_id not in reserved_proposal_ids:
                continue
            if run.order_id:
                linked_order_ids.add(str(run.order_id))
            metrics = run.metrics_payload if isinstance(run.metrics_payload, dict) else {}
            for key in ("order_id", "sell_order_id", "buyback_order_id"):
                if metrics.get(key):
                    linked_order_ids.add(str(metrics[key]))

        if self.order_service is not None:
            working_statuses = {
                OrderStatus.CREATED,
                OrderStatus.SUBMITTED,
                OrderStatus.PARTIALLY_FILLED,
            }
            local_orders = self.order_service.list_orders(
                external_account_id=external_account_id,
                mode=mode,
                statuses=working_statuses,
            )
            local_order_intent_ids = {
                order.order_intent_id for order in local_orders if order.order_intent_id is not None
            }
            for order in local_orders:
                if order.id in linked_order_ids:
                    continue
                if order.mode != mode or order.side != OrderSide.SELL or order.status not in working_statuses:
                    continue
                parsed_order_symbol = parse_us_option_symbol(order.symbol)
                option_underlying = (
                    order.option_contract.underlying_symbol
                    if order.option_contract is not None
                    else parsed_order_symbol.underlying_symbol
                    if parsed_order_symbol is not None
                    else None
                )
                option_right = (
                    order.option_contract.right.value.upper()
                    if order.option_contract is not None
                    else parsed_order_symbol.right
                    if parsed_order_symbol is not None
                    else None
                )
                if option_underlying is None or option_underlying.upper() != underlying_symbol.upper():
                    continue
                if option_right not in {"C", OptionRight.CALL.value.upper()}:
                    continue
                # A partial fill creates a short-call obligation while the remainder
                # can still fill, so reserve the full submitted contract quantity.
                reserved_shares += max(0, order.quantity) * 100

            unresolved_states = {
                TradingIntentState.PREPARED,
                TradingIntentState.SUBMITTING,
                TradingIntentState.BROKER_ACKNOWLEDGED,
                TradingIntentState.UNKNOWN,
            }
            for intent in self.order_service.list_trading_intents(
                external_account_id=external_account_id,
                mode=mode,
                states=unresolved_states,
                operation=TradingOperation.SUBMIT,
                limit=None,
            ):
                if intent.id in local_order_intent_ids:
                    continue
                if intent.operation != TradingOperation.SUBMIT or intent.state not in unresolved_states:
                    continue
                entity_root = (intent.entity_id or "").split(":", 1)[0]
                if intent.strategy_id == self.strategy_id and entity_root in reserved_proposal_ids:
                    continue
                payload = intent.request_payload if isinstance(intent.request_payload, dict) else {}
                option_contract = payload.get("option_contract")
                if payload.get("side") != OrderSide.SELL.value or not isinstance(option_contract, dict):
                    continue
                if str(option_contract.get("right") or "").lower() != OptionRight.CALL.value:
                    continue
                if str(option_contract.get("underlying_symbol") or "").upper() != underlying_symbol.upper():
                    continue
                try:
                    quantity = int(payload.get("quantity") or 0)
                except (TypeError, ValueError):
                    return 2**31 - 1
                reserved_shares += max(0, quantity) * 100

        snapshot = self._get_latest_account_snapshot(external_account_id, mode=mode)
        for position in snapshot.positions:
            if position.quantity >= 0 or position.symbol.upper() in excluded_call_symbols:
                continue
            parsed_position = parse_us_option_symbol(position.symbol)
            if (
                parsed_position is None
                or parsed_position.right != "C"
                or parsed_position.underlying_symbol.upper() != underlying_symbol.upper()
            ):
                continue
            # Conservative: a short position is a current share obligation even
            # when the broker imported it without an option asset type.
            reserved_shares += abs(int(position.quantity)) * 100
        return reserved_shares

    def _assert_no_unresolved_entry_intents(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        exclude_action_intent_id: str | None = None,
    ) -> None:
        if self.order_service is None:
            raise ValueError("Covered Call entry is blocked because the trading-intent ledger is unavailable.")
        try:
            has_unresolved = self.order_service.has_unresolved_intents(
                external_account_id,
                mode=mode,
                exclude_action_intent_id=exclude_action_intent_id,
            )
        except Exception as exc:
            raise ValueError(
                "Covered Call entry is blocked because unresolved trading-intent state could not be verified."
            ) from exc
        if has_unresolved:
            raise ValueError(
                "Covered Call entry is blocked while the account has an unresolved trading intent."
            )

    def _assert_no_same_day_expiring_option_positions(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        as_of: datetime,
    ) -> None:
        snapshot = self._get_latest_account_snapshot(external_account_id, mode=mode)
        positions = same_day_expiring_option_positions(snapshot, as_of=as_of)
        if not positions:
            return
        payload = {
            "severity": "critical",
            "manual_action_required": True,
            "positions": [
                {
                    "symbol": position.symbol,
                    "quantity": str(position.quantity),
                    "expiration_date": parsed.expiration_date.isoformat(),
                    "right": parsed.right,
                }
                for position, parsed in positions
            ],
        }
        if self.audit_events is not None:
            try:
                self.audit_events.create_event(
                    CreateStrategyAuditEventRequest(
                        emitted_at=as_of,
                        external_account_id=external_account_id,
                        mode=mode,
                        source=self.strategy_id,
                        strategy=self.strategy_id,
                        action="same_day_option_position_blocked_entry",
                        warning_code="same_day_option_position_requires_manual_action",
                        summary=(
                            "Critical manual action required for a non-zero option position "
                            "expiring today; Covered Call entry is blocked."
                        ),
                        payload=payload,
                    )
                )
            except Exception:
                logger.exception("Could not persist the same-day option position warning.")
        symbols = ", ".join(position.symbol for position, _ in positions)
        raise ValueError(
            "Covered Call entry is blocked because same-day expiring option positions require "
            f"manual action: {symbols}."
        )

    def _select_expiration(self, expiry_dates: list[date], evaluated_at: datetime) -> date | None:
        strategy = self.settings.covered_call_strategy
        return shared_select_nearest_expiration(
            expiry_dates,
            evaluated_at,
            min_dte=strategy.min_dte,
            max_dte=strategy.max_dte,
            market_timezone=self.new_york,
        )

    def _select_roll_expiration(
        self,
        expiry_dates: list[date],
        *,
        evaluated_at: datetime,
        current_expiration_date: date,
        min_new_expiration_date: date | None,
    ) -> date | None:
        strategy = self.settings.covered_call_strategy
        evaluated_date = evaluated_at.astimezone(self.new_york).date()
        lower_bound = min_new_expiration_date or (current_expiration_date + timedelta(days=1))
        candidates = [
            expiry_date
            for expiry_date in expiry_dates
            if expiry_date >= lower_bound
            and strategy.min_dte <= (expiry_date - evaluated_date).days <= strategy.max_dte
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda expiry_date: (expiry_date - evaluated_date).days)

    def _preview_roll_candidate(
        self,
        *,
        external_account_id: str,
        symbol: str,
        mode: ExecutionMode,
        current_candidate: CoveredCallCandidate,
        as_of: datetime | None,
        min_new_expiration_date: date | None,
    ) -> CoveredCallPreviewResult:
        evaluated_at = self._reference_time(as_of)
        self._ensure_account(external_account_id)
        account_snapshot = self._get_latest_account_snapshot(external_account_id, mode=mode)
        position = self._select_position(account_snapshot, symbol=symbol)
        normalized_symbol = self._normalize_symbol(symbol)
        if position is None:
            return CoveredCallPreviewResult(
                external_account_id=external_account_id,
                mode=mode,
                evaluated_at=evaluated_at,
                eligible=False,
                symbol=normalized_symbol,
                reasons=[
                    "No stock or ETF position with at least 100 shares was found for the current covered-call symbol."
                ],
            )

        share_quantity = int(position.quantity)
        if share_quantity < current_candidate.covered_shares:
            return CoveredCallPreviewResult(
                external_account_id=external_account_id,
                mode=mode,
                evaluated_at=evaluated_at,
                eligible=False,
                symbol=normalized_symbol,
                reasons=[
                    f"{normalized_symbol} has {position.quantity} shares; roll requires "
                    f"{current_candidate.covered_shares} covered shares."
                ],
            )

        underlying_quote = self.longbridge_adapter.get_quote(symbol=normalized_symbol, mode=mode)
        expiry_date = self._select_roll_expiration(
            self.longbridge_adapter.list_option_expiry_dates(symbol=normalized_symbol, mode=mode),
            evaluated_at=evaluated_at,
            current_expiration_date=current_candidate.expiration_date,
            min_new_expiration_date=min_new_expiration_date,
        )
        if expiry_date is None:
            return CoveredCallPreviewResult(
                external_account_id=external_account_id,
                mode=mode,
                evaluated_at=evaluated_at,
                eligible=False,
                symbol=normalized_symbol,
                reasons=["No later covered-call expiration was available inside the configured DTE window."],
            )

        chain = self.longbridge_adapter.list_option_chain(
            symbol=normalized_symbol,
            expiry_date=expiry_date,
            mode=mode,
        )
        call_symbols = self._call_symbols_for_snapshot(
            chain=chain,
            underlying_price=underlying_quote.last_done,
        )
        if not call_symbols:
            return CoveredCallPreviewResult(
                external_account_id=external_account_id,
                mode=mode,
                evaluated_at=evaluated_at,
                eligible=False,
                symbol=normalized_symbol,
                selected_expiration_date=expiry_date,
                days_to_expiration=self._days_to_expiration(expiry_date, evaluated_at),
                reasons=["The selected roll option chain did not include standard call contracts."],
            )

        option_quotes = self.longbridge_adapter.get_option_market_snapshots(
            symbols=call_symbols,
            mode=mode,
        )
        candidate_quote = self._select_call_quote(
            quotes=option_quotes,
            underlying_price=underlying_quote.last_done,
            evaluated_at=evaluated_at,
            mode=mode,
        )
        if candidate_quote is None:
            return CoveredCallPreviewResult(
                external_account_id=external_account_id,
                mode=mode,
                evaluated_at=evaluated_at,
                eligible=False,
                symbol=normalized_symbol,
                selected_expiration_date=expiry_date,
                days_to_expiration=self._days_to_expiration(expiry_date, evaluated_at),
                reasons=[
                    "No later out-of-the-money call passed the configured delta, OI, volume, and bid/ask filters."
                ],
            )

        contracts = min(
            current_candidate.contracts,
            share_quantity // 100,
            self.settings.covered_call_strategy.max_contracts_per_symbol,
        )
        candidate = self._build_candidate(
            position=position,
            quote=candidate_quote,
            underlying_price=underlying_quote.last_done,
            contracts=contracts,
            evaluated_at=evaluated_at,
        )
        risk = self._build_risk_summary(position=position, candidate=candidate)
        event_warnings = self._event_warnings(symbol=normalized_symbol, evaluated_at=evaluated_at)
        if event_warnings:
            risk = risk.model_copy(
                update={
                    "status": RiskStatus.WARN,
                    "warnings": [*risk.warnings, *event_warnings],
                }
            )
        return CoveredCallPreviewResult(
            external_account_id=external_account_id,
            mode=mode,
            evaluated_at=evaluated_at,
            eligible=risk.status != RiskStatus.BLOCK,
            symbol=normalized_symbol,
            selected_expiration_date=expiry_date,
            days_to_expiration=candidate.days_to_expiration,
            warnings=risk.warnings,
            candidate=candidate,
            risk=risk,
        )

    def _select_call_quote(
        self,
        *,
        quotes: list[OptionMarketSnapshot],
        underlying_price: Decimal,
        evaluated_at: datetime,
        mode: ExecutionMode,
    ) -> OptionMarketSnapshot | None:
        strategy = self.settings.covered_call_strategy
        rules = CoveredCallRules.from_settings(strategy)
        prelim = [
            quote
            for quote in quotes
            if is_covered_call_quote_candidate(
                quote,
                underlying_price=underlying_price,
                expiration=quote.expiration_date,
                evaluated_at=evaluated_at,
                rules=rules,
                check_liquidity=False,
            )
        ]
        ranked = sorted(
            prelim,
            key=lambda quote: (
                abs((quote.delta or Decimal("0")) - strategy.delta_target),
                abs(quote.strike - underlying_price),
                -(quote.open_interest or 0),
                -quote.volume,
            ),
        )
        for quote in ranked[:12]:
            enriched = self._with_top_of_book(quote, mode=mode)
            if self._passes_liquidity_filter(enriched):
                return enriched
        return None

    def _call_symbols_for_snapshot(
        self,
        *,
        chain: list[OptionChainEntry],
        underlying_price: Decimal,
    ) -> list[str]:
        strategy = self.settings.covered_call_strategy
        return ranked_otm_call_symbols(
            chain=chain,
            underlying_price=underlying_price,
            min_otm_pct=strategy.min_otm_pct,
            max_otm_pct=strategy.max_otm_pct,
            limit=80,
        )

    def _build_candidate(
        self,
        *,
        position: PositionSnapshot,
        quote: OptionMarketSnapshot,
        underlying_price: Decimal,
        contracts: int,
        evaluated_at: datetime,
    ) -> CoveredCallCandidate:
        return build_covered_call_candidate(
            position=position,
            quote=quote,
            underlying_price=underlying_price,
            contracts=contracts,
            evaluated_at=evaluated_at,
            market_timezone=self.new_york,
        )

    def _build_risk_summary(
        self,
        *,
        position: PositionSnapshot,
        candidate: CoveredCallCandidate,
    ) -> CoveredCallRiskSummary:
        return build_covered_call_risk_summary(
            position=position,
            candidate=candidate,
        )

    def _event_warnings(self, *, symbol: str, evaluated_at: datetime) -> list[str]:
        if self.market_events is None or self.settings.covered_call_strategy.event_blackout_days <= 0:
            return []
        window_end = evaluated_at + timedelta(days=self.settings.covered_call_strategy.event_blackout_days)
        events = self.market_events.list_events(
            start=evaluated_at,
            end=window_end,
            limit=50,
        )
        warnings: list[str] = []
        for event in events:
            if event.symbol is not None and event.symbol.upper() != symbol.upper():
                continue
            if event.severity not in {MarketEventSeverity.MEDIUM, MarketEventSeverity.HIGH}:
                continue
            event_scope = event.symbol or "market"
            warnings.append(
                f"{event_scope} has {event.severity.value} {event.event_type.value} event "
                f"'{event.title}' scheduled at {event.scheduled_at.isoformat()}."
            )
        return warnings

    def _with_top_of_book(
        self,
        quote: OptionMarketSnapshot,
        *,
        mode: ExecutionMode,
    ) -> OptionMarketSnapshot:
        if quote.bid is not None and quote.ask is not None:
            return quote
        bid, ask = self.longbridge_adapter.get_best_bid_ask(symbol=quote.symbol, mode=mode)
        return quote.model_copy(update={"bid": bid, "ask": ask})

    def _current_call_mark(
        self,
        *,
        candidate: CoveredCallCandidate,
        mode: ExecutionMode,
    ) -> Decimal | None:
        quotes = self.longbridge_adapter.get_option_market_snapshots(
            symbols=[candidate.call_symbol],
            mode=mode,
        )
        if not quotes:
            return None
        quote = self._with_top_of_book(quotes[0], mode=mode)
        return self._quote_mid(quote)

    def _refresh_entry_authorization_candidate(
        self,
        *,
        candidate: CoveredCallCandidate,
        external_account_id: str,
        mode: ExecutionMode,
        evaluated_at: datetime,
    ) -> CoveredCallCandidate:
        if evaluated_at.tzinfo is None:
            evaluated_at = evaluated_at.replace(tzinfo=timezone.utc)
        underlying = self.longbridge_adapter.get_quote(
            symbol=candidate.underlying_symbol,
            mode=mode,
        )
        if underlying.data_quality != "live" or underlying.warning_code is not None:
            raise ValueError("Cached underlying quote cannot authorize a covered call entry.")
        if not self._quote_timestamp_is_authorization_fresh(
            timestamp=underlying.timestamp,
            evaluated_at=evaluated_at,
        ):
            raise ValueError("Underlying quote is stale and cannot authorize a covered call entry.")

        quotes = self.longbridge_adapter.get_option_market_snapshots(
            symbols=[candidate.call_symbol],
            mode=mode,
        )
        quote = next((item for item in quotes if item.symbol == candidate.call_symbol), None)
        if quote is None:
            raise ValueError("Selected covered call contract could not be refreshed before execution.")
        if (
            quote.right != OptionRight.CALL
            or quote.underlying_symbol.upper() != candidate.underlying_symbol.upper()
            or quote.expiration_date != candidate.expiration_date
            or quote.strike != candidate.call_strike
        ):
            raise ValueError("Refreshed covered call contract does not match the approved candidate.")
        quote = self._with_top_of_book(quote, mode=mode)
        if not self._quote_timestamp_is_authorization_fresh(
            timestamp=quote.timestamp,
            evaluated_at=evaluated_at,
        ):
            raise ValueError("Selected covered call quote is stale and cannot authorize entry.")
        if not self._passes_liquidity_filter(quote):
            raise ValueError("Selected covered call no longer passes the execution liquidity filter.")

        snapshot = self._get_latest_account_snapshot(external_account_id, mode=mode)
        position = next(
            (
                item
                for item in snapshot.positions
                if item.symbol.upper() == candidate.underlying_symbol.upper()
                and item.asset_type in {AssetType.STOCK, AssetType.ETF}
            ),
            None,
        )
        if position is None:
            raise ValueError("Latest local snapshot no longer contains the covered underlying position.")
        return self._build_candidate(
            position=position,
            quote=quote,
            underlying_price=underlying.last_done,
            contracts=candidate.contracts,
            evaluated_at=evaluated_at,
        )

    def _quote_timestamp_is_authorization_fresh(
        self,
        *,
        timestamp: datetime,
        evaluated_at: datetime,
    ) -> bool:
        quote_time = timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=timezone.utc)
        reference_time = (
            evaluated_at
            if evaluated_at.tzinfo is not None
            else evaluated_at.replace(tzinfo=timezone.utc)
        )
        return shared_is_timestamp_fresh(
            quote_time,
            evaluated_at=reference_time,
            max_age_seconds=self.settings.covered_call_strategy.trade_authorization_max_quote_age_seconds,
        )

    def _covered_call_order_request(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        candidate: CoveredCallCandidate,
        side: OrderSide,
        limit_price: Decimal,
        remark: str,
    ) -> CreateOrderRequest:
        return build_covered_call_order_request(
            external_account_id=external_account_id,
            side=side,
            mode=mode,
            candidate=candidate,
            limit_price=limit_price,
            remark=remark,
        )

    def _parse_roll_payload(
        self,
        payload: dict,
        *,
        proposal_id: str,
    ) -> tuple[CoveredCallCandidate, CoveredCallCandidate]:
        roll_from = payload.get("roll_from")
        roll_to = payload.get("roll_to")
        if not isinstance(roll_from, dict) or not isinstance(roll_to, dict):
            raise ValueError(f"Strategy proposal '{proposal_id}' does not include roll_from / roll_to payloads.")
        return (
            CoveredCallCandidate.model_validate(roll_from),
            CoveredCallCandidate.model_validate(roll_to),
        )

    def _validate_roll_buyback_order(
        self,
        *,
        buyback_order: Order,
        proposal,
        roll_from: CoveredCallCandidate,
    ) -> None:
        validate_covered_call_roll_buyback_order(
            buyback_order=buyback_order,
            proposal=proposal,
            roll_from=roll_from,
        )

    def _validate_roll_order_provenance(
        self,
        *,
        proposal: StrategyProposal,
        buyback_order_id: str,
        sell_order_id: str | None,
    ) -> None:
        latest_roll_run = self.experiments.get_latest_run_for_proposal(
            proposal_id=proposal.id,
            strategy_id=self.strategy_id,
            run_types={"roll_execution", "roll_continuation"},
        )
        if latest_roll_run is None:
            raise ValueError(
                f"Covered call roll proposal '{proposal.id}' has no persisted lifecycle run "
                "to establish order provenance."
            )
        linked_buyback_order_id, linked_sell_order_id = covered_call_roll_order_ids_from_run(
            latest_roll_run
        )
        if linked_sell_order_id is not None and sell_order_id is None:
            raise ValueError(
                f"Covered call roll proposal '{proposal.id}' already has linked sell order "
                f"'{linked_sell_order_id}'; provide that order id for continuation."
            )
        if buyback_order_id != linked_buyback_order_id:
            raise ValueError(
                f"Buyback order '{buyback_order_id}' is not linked to covered call roll proposal "
                f"'{proposal.id}'."
            )
        if sell_order_id is not None and sell_order_id != linked_sell_order_id:
            raise ValueError(
                f"Sell order '{sell_order_id}' is not linked to covered call roll proposal "
                f"'{proposal.id}'."
            )

    def _validate_roll_sell_order(
        self,
        *,
        sell_order: Order,
        proposal,
        roll_to: CoveredCallCandidate,
    ) -> None:
        validate_covered_call_roll_sell_order(
            sell_order=sell_order,
            proposal=proposal,
            roll_to=roll_to,
        )

    def _validate_open_sell_order(
        self,
        *,
        sell_order: Order,
        proposal,
        candidate: CoveredCallCandidate,
    ) -> None:
        validate_covered_call_open_sell_order(
            sell_order=sell_order,
            proposal=proposal,
            candidate=candidate,
        )

    def _validate_close_order(
        self,
        *,
        close_order: Order,
        proposal,
        candidate: CoveredCallCandidate,
    ) -> None:
        validate_covered_call_close_order(
            close_order=close_order,
            proposal=proposal,
            candidate=candidate,
        )

    def _passes_liquidity_filter(self, quote: OptionMarketSnapshot) -> bool:
        strategy = self.settings.covered_call_strategy
        if quote.bid is None or quote.bid < strategy.min_bid:
            return False
        return shared_passes_top_of_book(
            quote,
            max_bid_ask_spread_pct=strategy.max_bid_ask_spread_pct,
        )

    def _is_option_quote_fresh(
        self,
        quote: OptionMarketSnapshot,
        *,
        evaluated_at: datetime,
    ) -> bool:
        return shared_is_timestamp_fresh(
            quote.timestamp,
            evaluated_at=evaluated_at,
            max_age_seconds=self.settings.covered_call_strategy.max_option_quote_age_seconds,
        )

    def _proposal_rationale(self, preview: CoveredCallPreviewResult) -> str:
        candidate = preview.candidate
        if candidate is None:
            return "Covered call filters did not produce a candidate."
        return (
            f"Sell {candidate.contracts} {candidate.call_symbol} against {candidate.covered_shares} existing "
            f"{candidate.underlying_symbol} shares. Bid premium is ${candidate.call_bid} with "
            f"{candidate.days_to_expiration} DTE and delta {candidate.delta}."
        )

    def _roll_proposal_rationale(
        self,
        *,
        current_candidate: CoveredCallCandidate,
        current_monitor: CoveredCallMonitorResult,
        next_preview: CoveredCallPreviewResult,
    ) -> str:
        next_candidate = next_preview.candidate
        if next_candidate is None:
            return "Covered call roll filters did not produce a next-call candidate."
        buyback = (
            f"${current_monitor.estimated_buyback_debit}"
            if current_monitor.estimated_buyback_debit is not None
            else "an unavailable buyback debit"
        )
        return (
            f"Buy back {current_candidate.contracts} {current_candidate.call_symbol} at an estimated {buyback}, "
            f"then sell {next_candidate.contracts} {next_candidate.call_symbol} for about "
            f"${next_candidate.premium_income} bid premium. Monitor action is {current_monitor.action}."
        )

    def _proposal_confidence(self, preview: CoveredCallPreviewResult) -> Decimal:
        return compute_proposal_confidence(preview)

    def _covered_call_monitor_action(
        self,
        *,
        candidate: CoveredCallCandidate,
        underlying_price: Decimal,
        premium_capture_pct: Decimal | None,
        days_to_expiration: int,
    ) -> tuple[str, list[str]]:
        return compute_monitor_action(
            candidate=candidate,
            underlying_price=underlying_price,
            premium_capture_pct=premium_capture_pct,
            days_to_expiration=days_to_expiration,
        )

    def _signal_strength(self, preview: CoveredCallPreviewResult) -> Decimal:
        if not preview.eligible or preview.candidate is None:
            return Decimal("0")
        if preview.risk and preview.risk.status == RiskStatus.PASS:
            return Decimal("0.35")
        return Decimal("0.20")

    def _days_to_expiration(self, expiry_date: date, evaluated_at: datetime) -> int:
        return compute_days_to_expiration(
            expiry_date=expiry_date,
            evaluated_at=evaluated_at,
            market_timezone=self.new_york,
        )

    @staticmethod
    def _quote_mid(quote: OptionMarketSnapshot) -> Decimal:
        return compute_quote_mid(quote)

    @staticmethod
    def _safe_pct(numerator: Decimal, denominator: Decimal) -> Decimal | None:
        return compute_safe_pct(numerator, denominator)

    def _annualize(
        self,
        income_yield: Decimal | None,
        expiration_date: date,
        evaluated_at: datetime,
    ) -> Decimal | None:
        return compute_annualized_income_yield(
            income_yield=income_yield,
            expiration_date=expiration_date,
            evaluated_at=evaluated_at,
            market_timezone=self.new_york,
        )

    @staticmethod
    def _order_filled(order: Order | None) -> bool:
        return covered_call_order_filled(order)

    @staticmethod
    def _latest_runs_by_proposal(runs: list[object], run_types: set[str]) -> dict[str, object]:
        return covered_call_latest_runs_by_proposal(runs, run_types)

    @staticmethod
    def _optional_decimal(value) -> Decimal | None:
        return optional_covered_call_decimal(value)

    @staticmethod
    def _reference_time(as_of: datetime | None) -> datetime:
        return covered_call_reference_time(as_of)

    @staticmethod
    def _normalize_symbol(symbol: str | None) -> str:
        return normalize_covered_call_symbol(symbol)
