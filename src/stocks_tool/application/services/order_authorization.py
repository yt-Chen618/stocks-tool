from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from stocks_tool.domain.enums import (
    AccountSnapshotProvenance,
    AssetType,
    ExecutionMode,
    OrderSide,
    OrderStatus,
    OrderType,
)
from stocks_tool.domain.models import (
    AccountSnapshot,
    CreateOrderRequest,
    Order,
    ReplaceOrderRequest,
    TradingActionContext,
)
from stocks_tool.domain.option_symbols import parse_us_option_symbol
from stocks_tool.ports.broker_gateway import BrokerMarketDataGateway
from stocks_tool.ports.repository import AccountSnapshotRepository, OrderRepository


DEFAULT_ACCOUNT_SNAPSHOT_MAX_AGE_SECONDS = 120
# Keep generic manual-entry authorization aligned with the documented
# architecture-wide 2% risk ceiling used by strategy risk checks.
DEFAULT_MANUAL_ENTRY_MAX_ACCOUNT_RISK_PCT = Decimal("0.02")
DEFAULT_MANUAL_ENTRY_MAX_QUOTE_AGE_SECONDS = 15
OPTION_CONTRACT_MULTIPLIER = Decimal("100")
ZERO_DTE_EXECUTION_DISABLED_CODE = "zero_dte_execution_disabled_pending_lifecycle"
ZERO_DTE_EXPIRED_CODE = "zero_dte_contract_expired"


@dataclass
class _Reservations:
    quantity: Decimal = Decimal(0)
    new_quantity: Decimal = Decimal(0)
    replaced_quantity: Decimal = Decimal(0)
    risk_notional: Decimal = Decimal(0)
    extra_cash: Decimal = Decimal(0)
    unbounded: bool = False


class OrderAuthorizationError(ValueError):
    """A deterministic, pre-broker order authorization failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class OrderActionClass:
    MANUAL_ENTRY = "manual_entry"
    STRATEGY_ENTRY = "strategy_entry"
    PROTECTIVE = "protective"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AccountSnapshotEvidence:
    snapshot: AccountSnapshot
    age_seconds: int
    mode: ExecutionMode


def classify_order_action(
    action_context: TradingActionContext | None,
) -> str:
    """Classify internal action metadata without relying on order side.

    BUY can mean either a new long entry or a short-leg close, and SELL can
    mean either a new short entry or a long-leg rollback.  The action/leg
    identity is therefore the only safe discriminator available at this seam.
    """

    action = (action_context.action if action_context is not None else "order_submit").strip().lower()
    leg = (action_context.leg if action_context is not None and action_context.leg else "").strip().lower()

    if action == "order_submit":
        return OrderActionClass.MANUAL_ENTRY
    if action in {"bull_put_entry", "covered_call_open"}:
        return OrderActionClass.STRATEGY_ENTRY
    if action == "covered_call_roll" and leg == "roll_sell_open":
        return OrderActionClass.STRATEGY_ENTRY
    if action in {
        "bull_put_exit",
        "bull_put_rollback",
        "bull_put_recover_close",
        "covered_call_close",
    }:
        return OrderActionClass.PROTECTIVE
    if action == "covered_call_roll" and leg == "roll_buyback":
        return OrderActionClass.PROTECTIVE
    return OrderActionClass.UNKNOWN


class OrderAuthorizationService:
    """Pre-broker evidence checks for manual entries and strategy opening legs.

    Existing strategy orchestrators remain authoritative for their own entry
    checks.  This service closes the generic manual-order gap and provides a
    reusable current-account-snapshot check for Covered Call opening legs.
    Protective/rollback actions deliberately do not use manual entry caps.
    """

    def __init__(
        self,
        *,
        account_snapshots: AccountSnapshotRepository,
        orders: OrderRepository,
        market_data: BrokerMarketDataGateway | None = None,
        max_snapshot_age_seconds: int = DEFAULT_ACCOUNT_SNAPSHOT_MAX_AGE_SECONDS,
        max_account_risk_pct: Decimal = DEFAULT_MANUAL_ENTRY_MAX_ACCOUNT_RISK_PCT,
        max_quote_age_seconds: int = DEFAULT_MANUAL_ENTRY_MAX_QUOTE_AGE_SECONDS,
        clock: Any | None = None,
    ) -> None:
        if max_snapshot_age_seconds < 1:
            raise ValueError("max_snapshot_age_seconds must be positive.")
        if max_account_risk_pct <= Decimal("0"):
            raise ValueError("max_account_risk_pct must be positive.")
        if max_quote_age_seconds < 1:
            raise ValueError("max_quote_age_seconds must be positive.")
        self.account_snapshots = account_snapshots
        self.orders = orders
        self.market_data = market_data
        self.max_snapshot_age_seconds = max_snapshot_age_seconds
        self.max_account_risk_pct = max_account_risk_pct
        self.max_quote_age_seconds = max_quote_age_seconds
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.new_york = ZoneInfo("America/New_York")

    def require_current_account_snapshot(
        self,
        *,
        external_account_id: str,
        mode: ExecutionMode,
        evaluated_at: datetime | None = None,
    ) -> AccountSnapshotEvidence:
        snapshot = self.account_snapshots.get_latest_account_snapshot(
            external_account_id=external_account_id,
            mode=mode,
            trusted_only=True,
        )
        if snapshot is None:
            raise OrderAuthorizationError(
                "account_snapshot_unavailable",
                "A current broker account snapshot is required before this order.",
            )
        if snapshot.account_id.strip() != external_account_id.strip():
            raise OrderAuthorizationError(
                "account_snapshot_account_mismatch",
                "The broker account snapshot does not belong to the selected account.",
            )
        age_seconds = self._snapshot_age(snapshot, self._as_utc(self.clock()))
        snapshot_mode = self._snapshot_mode(snapshot)
        if snapshot_mode is None:
            raise OrderAuthorizationError(
                "account_snapshot_mode_unknown",
                "The broker account snapshot has no trusted execution-mode provenance.",
            )
        if snapshot_mode != mode.value:
            raise OrderAuthorizationError(
                "account_snapshot_mode_mismatch",
                "The broker account snapshot does not belong to the selected execution mode.",
            )
        provenance = getattr(snapshot, "provenance", None)
        provenance_value = getattr(provenance, "value", provenance)
        if provenance_value != AccountSnapshotProvenance.BROKER_SYNC.value:
            raise OrderAuthorizationError(
                "account_snapshot_untrusted",
                "The account snapshot is not trusted broker-sync evidence.",
            )

        return AccountSnapshotEvidence(snapshot=snapshot, age_seconds=age_seconds, mode=mode)

    def _snapshot_age(self, snapshot: AccountSnapshot, reference: datetime) -> int:
        captured_at = self._as_utc(snapshot.captured_at)
        # The local authorization clock is authoritative.  A strategy
        # `as_of` value is research context and must not make old evidence look
        # current by moving the live authorization clock into the past.
        age = (reference - captured_at).total_seconds()
        if age < 0:
            raise OrderAuthorizationError(
                "account_snapshot_future",
                "The broker account snapshot timestamp is ahead of the local authorization clock.",
            )
        if age > self.max_snapshot_age_seconds:
            raise OrderAuthorizationError(
                "account_snapshot_stale",
                (
                    "The broker account snapshot is stale; refresh the selected paper account "
                    "before submitting this order."
                ),
            )
        return int(age)

    def authorize_manual_entry(
        self,
        *,
        request: CreateOrderRequest,
        replacing_order: Order | None = None,
        evaluated_at: datetime | None = None,
    ) -> AccountSnapshotEvidence:
        evidence = self.require_current_account_snapshot(
            external_account_id=request.external_account_id,
            mode=request.mode,
            evaluated_at=evaluated_at,
        )
        snapshot = evidence.snapshot

        parsed_option = parse_us_option_symbol(request.symbol)
        if parsed_option is not None and request.asset_type != AssetType.OPTION:
            raise OrderAuthorizationError(
                "manual_entry_asset_type_mismatch",
                "An option symbol must be submitted with option metadata.",
            )

        if request.asset_type == AssetType.OPTION:
            if request.option_contract is None:
                raise OrderAuthorizationError(
                    "manual_entry_option_contract_required",
                    "Manual option entry requires a concrete option contract.",
                )
            if parsed_option is None or not self._option_contract_matches(request, parsed_option):
                raise OrderAuthorizationError(
                    "manual_entry_option_contract_mismatch",
                    "Manual option entry contract metadata does not match the option symbol.",
                )

        reservations = self._reservations(snapshot, request, replacing_order)
        reducing = self._is_position_reducing(snapshot, request, reservations)
        self._validate_order_prices(request)
        if reducing:
            return evidence

        self._reject_expired_or_zero_dte_entry(request)

        if request.asset_type == AssetType.OPTION:
            if not snapshot.options_level:
                raise OrderAuthorizationError(
                    "manual_entry_options_approval_missing",
                    "Manual option entry requires account options approval.",
                )

        if snapshot.currency.strip().upper() != "USD" or not request.symbol.strip().upper().endswith(".US"):
            raise OrderAuthorizationError(
                "account_snapshot_currency_mismatch",
                "U.S. openings require current USD account values and a .US symbol.",
            )
        if snapshot.net_liquidation <= Decimal("0"):
            raise OrderAuthorizationError(
                "manual_entry_net_liquidation_unavailable",
                "Manual entry requires a positive account net liquidation value.",
            )
        if snapshot.buying_power <= Decimal("0"):
            raise OrderAuthorizationError(
                "manual_entry_buying_power_unavailable",
                "Manual entry requires positive account buying power.",
            )

        # Only LO and LIT have a price ceiling. A MIT trigger is not a ceiling.
        price = request.limit_price
        if price is None:
            raise OrderAuthorizationError(
                "manual_entry_unbounded_risk",
                "New exposure requires a positive executable limit price.",
            )

        if reservations.unbounded:
            raise OrderAuthorizationError(
                "manual_entry_reservation_unbounded",
                "An existing purchase has no verifiable price ceiling or fill price.",
            )
        authorized_at = self._require_current_entry_quote(request)
        age = self._snapshot_age(snapshot, authorized_at)
        self._reject_expired_or_zero_dte_entry(request, authorized_at)

        multiplier = OPTION_CONTRACT_MULTIPLIER if request.asset_type == AssetType.OPTION else Decimal("1")
        estimated_notional = price * Decimal(request.quantity) * multiplier
        available_buying_power = snapshot.buying_power - reservations.extra_cash
        if estimated_notional > available_buying_power:
            raise OrderAuthorizationError(
                "manual_entry_buying_power_exceeded",
                "Manual entry exceeds the current account buying power.",
            )
        risk_budget = (snapshot.net_liquidation * self.max_account_risk_pct) - reservations.risk_notional
        if estimated_notional > risk_budget:
            raise OrderAuthorizationError(
                "manual_entry_account_risk_exceeded",
                "Manual entry exceeds the configured account-risk budget.",
            )
        return AccountSnapshotEvidence(snapshot=snapshot, age_seconds=age, mode=request.mode)

    def require_short_call_buyback(self, request: CreateOrderRequest) -> None:
        """A BUY without a matching short can create a new long option position."""
        evidence = self.require_current_account_snapshot(
            external_account_id=request.external_account_id, mode=request.mode,
        )
        parsed = parse_us_option_symbol(request.symbol)
        if (
            request.side != OrderSide.BUY or request.asset_type != AssetType.OPTION
            or parsed is None or parsed.right != "C"
            or not self._option_contract_matches(request, parsed)
            or not self._is_position_reducing(
                evidence.snapshot, request, self._reservations(evidence.snapshot, request, None),
            )
        ):
            raise OrderAuthorizationError(
                "covered_call_short_unavailable",
                "Buyback requires the matching unreserved short call in a current account snapshot.",
            )

    def authorize_exposure_increasing_replace(
        self,
        *,
        order: Order,
        request: ReplaceOrderRequest,
        evaluated_at: datetime | None = None,
    ) -> AccountSnapshotEvidence:
        remaining = request.quantity - order.executed_quantity
        if remaining <= 0:
            raise OrderAuthorizationError(
                "manual_replace_no_remaining_quantity",
                "Replacement quantity must exceed the already executed quantity.",
            )
        replacement = CreateOrderRequest(
            external_account_id=order.external_account_id,
            broker=order.broker,
            symbol=order.symbol,
            asset_type=order.asset_type or AssetType.STOCK,
            side=order.side,
            quantity=remaining,
            order_type=order.order_type,
            time_in_force=order.time_in_force,
            mode=order.mode,
            limit_price=request.limit_price,
            stop_price=request.stop_price,
            option_contract=order.option_contract,
        )
        return self.authorize_manual_entry(
            request=replacement,
            replacing_order=order,
            evaluated_at=evaluated_at,
        )

    def _reservations(
        self, snapshot: AccountSnapshot, request: CreateOrderRequest, replacing: Order | None,
    ) -> _Reservations:
        reserved = _Reservations()
        since = self._as_utc(snapshot.captured_at)
        balance = (snapshot.raw_payload or {}).get("balance") or {}
        # Broker-sync buy_power already reflects freezes in place before the
        # read. Without a balance echo, conservatively count every working buy.
        net_of_freezes = isinstance(balance, dict) and balance.get("buy_power") is not None
        try:
            for order, changed_at in self.orders.iter_reservation_orders(
                external_account_id=request.external_account_id, mode=request.mode, since=since,
            ):
                if order.side != request.side:
                    continue
                recent = self._as_utc(changed_at) >= since
                filled = order.quantity if order.status == OrderStatus.FILLED else order.executed_quantity
                working = order.status in {OrderStatus.CREATED, OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED}
                remaining = max(0, order.quantity - filled) if working else 0
                replacing_this = replacing is not None and order.id == replacing.id
                if order.side == OrderSide.BUY:
                    self._reserve_purchase(
                        reserved, order, remaining=remaining, recent_fills=filled if recent else 0,
                        reflected=net_of_freezes and not recent, replacing=replacing_this,
                    )
                if replacing_this:
                    if not recent:
                        reserved.replaced_quantity = Decimal(remaining)
                    remaining = 0
                # For a partially filled order an older snapshot might include
                # some fills already. Reserve the full uncertain delta until sync.
                quantity = Decimal(remaining + (filled if recent else 0))
                if order.symbol.strip().upper() == request.symbol.strip().upper():
                    reserved.quantity += quantity
                    if recent:
                        reserved.new_quantity += quantity
        except Exception as exc:
            raise OrderAuthorizationError(
                "manual_entry_reservation_unavailable",
                "Working-order and fill evidence could not be verified.",
            ) from exc
        return reserved

    @staticmethod
    def _reserve_purchase(
        reserved: _Reservations, order: Order, *, remaining: int, recent_fills: int,
        reflected: bool, replacing: bool,
    ) -> None:
        multiplier = (
            OPTION_CONTRACT_MULTIPLIER
            if order.asset_type == AssetType.OPTION or parse_us_option_symbol(order.symbol)
            else Decimal(1)
        )
        limit = order.limit_price if order.order_type != OrderType.MARKET else None
        if recent_fills:
            price = order.executed_price or limit
            if price is None or price <= 0:
                reserved.unbounded = True
            else:
                filled_value = price * recent_fills * multiplier
                reserved.risk_notional += filled_value
                reserved.extra_cash += filled_value
        if not remaining:
            return
        if limit is None or limit <= 0:
            reserved.unbounded = True
            return
        open_value = remaining * limit * multiplier
        if replacing:
            if reflected:
                reserved.extra_cash -= open_value
            return
        reserved.risk_notional += open_value
        if not reflected:
            reserved.extra_cash += open_value

    def _is_position_reducing(
        self, snapshot: AccountSnapshot, request: CreateOrderRequest, reserved: _Reservations,
    ) -> bool:
        symbol = request.symbol.strip().upper()
        position = next(
            (item for item in snapshot.positions if item.symbol.strip().upper() == symbol),
            None,
        )
        if position is None:
            if request.side == OrderSide.SELL:
                raise OrderAuthorizationError(
                    "manual_entry_short_exposure_unbounded",
                    "Manual sell entry has no matching long position and would create unbounded exposure.",
                )
            return False

        quantity = Decimal(request.quantity)
        closing = (
            (request.side == OrderSide.SELL and position.quantity > 0)
            or (request.side == OrderSide.BUY and position.quantity < 0)
        )
        if closing:
            available = abs(position.quantity) - reserved.quantity
            broker_available = ((position.raw_payload or {}).get("position") or {}).get("available_quantity")
            if broker_available is not None:
                try:
                    capacity = Decimal(str(broker_available))
                    if not capacity.is_finite() or capacity * position.quantity < 0:
                        raise ValueError("Invalid available quantity.")
                except (ArithmeticError, ValueError) as exc:
                    raise OrderAuthorizationError(
                        "manual_entry_reservation_unavailable", "Invalid broker available quantity."
                    ) from exc
                available = min(available, abs(capacity) - reserved.new_quantity + reserved.replaced_quantity)
            if quantity <= available:
                return True
            if reserved.quantity > 0 or broker_available is not None:
                raise OrderAuthorizationError(
                    "manual_entry_position_reserved",
                    "Requested closing quantity exceeds the unreserved broker position.",
                )
        if request.side == OrderSide.SELL:
            raise OrderAuthorizationError(
                "manual_entry_short_exposure_unbounded",
                "Manual sell entry would increase short exposure without a bounded close position.",
            )
        return False

    @staticmethod
    def _validate_order_prices(request: CreateOrderRequest) -> None:
        limit, stop = request.limit_price, request.stop_price
        if (
            (limit is not None and limit <= 0)
            or (stop is not None and stop <= 0)
            or (request.order_type == OrderType.MARKET and limit is not None)
            or (request.order_type == OrderType.LIMIT and limit is None)
            or ((request.order_type == OrderType.STOP) != (stop is not None))
        ):
            raise OrderAuthorizationError(
                "manual_entry_invalid_price_fields",
                "Use a positive limit for limit orders, a trigger for stops, and no prices for market orders.",
            )

    def _require_current_entry_quote(self, request: CreateOrderRequest) -> datetime:
        if self.market_data is None:
            raise OrderAuthorizationError(
                "manual_entry_quote_unavailable",
                "Manual entry requires current broker quote evidence.",
            )
        try:
            if request.asset_type == AssetType.OPTION:
                quotes = self.market_data.get_option_market_snapshots(
                    symbols=[request.symbol],
                    mode=request.mode,
                )
                normalized_symbol = request.symbol.strip().upper()
                quote = next(
                    (item for item in quotes if item.symbol.strip().upper() == normalized_symbol),
                    None,
                )
                if quote is None:
                    raise LookupError("No current option quote was returned.")
                if quote.contract_multiplier != OPTION_CONTRACT_MULTIPLIER:
                    raise OrderAuthorizationError(
                        "manual_entry_option_multiplier_unsupported",
                        "Only a verified standard contract multiplier can authorize option entry.",
                    )
                timestamp = quote.timestamp
            else:
                quote = self.market_data.get_quote(symbol=request.symbol, mode=request.mode)
                if quote.symbol.strip().upper() != request.symbol.strip().upper():
                    raise LookupError("Quote does not match the requested security.")
                if quote.data_quality != "live" or quote.warning_code is not None:
                    raise LookupError("Broker quote evidence is cached or degraded.")
                timestamp = quote.timestamp
        except OrderAuthorizationError:
            raise
        except Exception as exc:
            raise OrderAuthorizationError(
                "manual_entry_quote_unavailable",
                "Manual entry requires current broker quote evidence.",
            ) from exc

        quote_time = self._as_utc(timestamp)
        reference = self._as_utc(self.clock())
        age = (reference - quote_time).total_seconds()
        if age < 0:
            raise OrderAuthorizationError(
                "manual_entry_quote_future",
                "Broker quote timestamp is ahead of the local authorization clock.",
            )
        if age > self.max_quote_age_seconds:
            raise OrderAuthorizationError(
                "manual_entry_quote_stale",
                "Broker quote evidence is stale for manual entry.",
            )
        return reference

    def _reject_expired_or_zero_dte_entry(
        self, request: CreateOrderRequest, reference: datetime | None = None,
    ) -> None:
        if request.option_contract is None:
            return
        today = self._as_utc(reference or self.clock()).astimezone(self.new_york).date()
        expiration = request.option_contract.expiration_date
        if expiration < today:
            raise OrderAuthorizationError(
                ZERO_DTE_EXPIRED_CODE,
                "Expired option contracts cannot be opened.",
            )
        if expiration == today:
            raise OrderAuthorizationError(
                ZERO_DTE_EXECUTION_DISABLED_CODE,
                "Zero-DTE execution remains disabled until expiry and assignment handling is implemented.",
            )

    @staticmethod
    def _option_contract_matches(request: CreateOrderRequest, parsed: Any) -> bool:
        contract = request.option_contract
        if contract is None:
            return False
        right = "C" if contract.right.value == "call" else "P"
        return (
            contract.underlying_symbol.strip().upper() == parsed.underlying_symbol
            and contract.expiration_date == parsed.expiration_date
            and contract.strike == parsed.strike
            and right == parsed.right
        )

    @staticmethod
    def _snapshot_mode(snapshot: AccountSnapshot) -> str | None:
        explicit_mode = getattr(snapshot, "mode", None)
        if explicit_mode is not None:
            value = getattr(explicit_mode, "value", explicit_mode)
            return str(value).strip().lower() or None
        return None

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def is_exposure_increasing_replace(order: Order, request: ReplaceOrderRequest, action_class: str) -> bool:
    """Return whether a replacement needs fresh entry authorization."""

    if action_class == OrderActionClass.PROTECTIVE:
        return False
    if action_class == OrderActionClass.UNKNOWN:
        return True
    if action_class in {OrderActionClass.MANUAL_ENTRY, OrderActionClass.STRATEGY_ENTRY}:
        return True
    if request.quantity > order.quantity:
        return True

    old_price = order.limit_price if order.limit_price is not None else order.stop_price
    new_price = request.limit_price if request.limit_price is not None else request.stop_price
    if old_price is None or new_price is None:
        return old_price != new_price
    if order.side == OrderSide.BUY:
        return new_price > old_price
    return False


def action_class_from_intent(intent: Any | None) -> str:
    if intent is None:
        return OrderActionClass.UNKNOWN
    return classify_order_action(
        TradingActionContext(
            action=str(getattr(intent, "action", "")),
            strategy_id=getattr(intent, "strategy_id", None),
            entity_id=getattr(intent, "entity_id", None),
            leg=getattr(intent, "leg", None),
        )
    )


__all__ = [
    "AccountSnapshotEvidence",
    "DEFAULT_ACCOUNT_SNAPSHOT_MAX_AGE_SECONDS",
    "DEFAULT_MANUAL_ENTRY_MAX_ACCOUNT_RISK_PCT",
    "DEFAULT_MANUAL_ENTRY_MAX_QUOTE_AGE_SECONDS",
    "ZERO_DTE_EXECUTION_DISABLED_CODE",
    "ZERO_DTE_EXPIRED_CODE",
    "OrderActionClass",
    "OrderAuthorizationError",
    "OrderAuthorizationService",
    "action_class_from_intent",
    "classify_order_action",
    "is_exposure_increasing_replace",
]
