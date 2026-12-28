"""Broker mutations through real SQL ledger and in-memory execution evidence."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from stocks_tool.application.services.order_authorization import OrderAuthorizationError
from stocks_tool.db.base import Base
from stocks_tool.db.models import BrokerAccountRecord
from stocks_tool.domain.enums import (
    AccountSnapshotProvenance, AssetType, BrokerName, ExecutionMode,
    OrderSide, OrderStatus, OrderType, TradingIntentState,
)
from stocks_tool.domain.models import (
    AccountSnapshot, BrokerOrderSnapshot, CreateOrderRequest, PositionSnapshot,
    ReplaceOrderRequest, TradingActionContext,
)
from scripts.run_postgres_order_concurrency import CountingBroker, _service


@compiles(JSONB, "sqlite")
def compile_jsonb(_type, _compiler, **_kwargs):
    return "JSON"


ACCOUNT = "LBPT10087357"
URL = "sqlite+pysqlite:///:memory:"


def position(quantity, *, available=None):
    return PositionSnapshot(
        symbol="QQQ.US", asset_type=AssetType.ETF, quantity=quantity,
        average_cost=10, market_value=quantity * 10, unrealized_pnl=0,
        raw_payload={"position": {"available_quantity": available}} if available is not None else None,
    )


def sync(service, *, positions=(), buying_power=500, captured_at=None, **changes):
    snapshot = AccountSnapshot(
        broker=BrokerName.LONGBRIDGE, account_id=ACCOUNT, mode=ExecutionMode.PAPER,
        currency="USD", cash_balance=1000, net_liquidation=20000, buying_power=buying_power,
        positions=list(positions),
        captured_at=captured_at or (datetime.now(timezone.utc) - timedelta(seconds=3)),
        **changes,
    )
    service.order_authorization.account_snapshots.create_account_snapshot(
        snapshot, provenance=AccountSnapshotProvenance.BROKER_SYNC
    )


def buy(symbol="UNH.US", **changes):
    return CreateOrderRequest(
        external_account_id=ACCOUNT, symbol=symbol, side=OrderSide.BUY,
        quantity=1, order_type=OrderType.LIMIT, limit_price=321,
    ).model_copy(update=changes)


def ack(request, *, status=OrderStatus.SUBMITTED, filled=0):
    return BrokerOrderSnapshot(
        external_order_id=str(uuid4()), symbol=request.symbol, side=request.side,
        quantity=request.quantity, order_type=request.order_type,
        time_in_force=request.time_in_force, mode=request.mode, status=status,
        limit_price=request.limit_price, executed_quantity=filled,
        executed_price=request.limit_price if filled else None,
        submitted_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
    )


@pytest.fixture
def orders():
    engine = create_engine(URL)
    Base.metadata.create_all(engine)
    try:
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            session.add(BrokerAccountRecord(
                id="account", broker="longbridge", external_account_id=ACCOUNT, is_active=True
            ))
            session.commit()
            broker = Mock(spec=CountingBroker)
            broker.get_quote.side_effect = CountingBroker().get_quote
            broker.submit_order.side_effect = ack
            service = _service(session, URL, broker)
            sync(service)
            yield service
    finally:
        engine.dispose()


def test_unresolved_parent_alone_blocks_manual_submit_and_replace_but_not_replay(orders):
    first = orders.submit_order(buy(), idempotency_key="manual-order-0001")
    parent = orders.prepare_trade_action(
        external_account_id=ACCOUNT, broker=BrokerName.LONGBRIDGE, mode=ExecutionMode.PAPER,
        idempotency_key="bull-put-entry-001", request_hash="a"*64,
        action_context=TradingActionContext(action="bull_put_entry"), request_payload={},
    )
    orders.mark_trade_action_unknown(parent.intent.id, "incomplete action")
    assert orders.has_unresolved_intents(ACCOUNT)
    replay = orders.submit_order(buy(), idempotency_key="manual-order-0001")
    assert replay.idempotent_replayed
    assert replay.id == first.id
    with pytest.raises(OrderAuthorizationError) as submit:
        orders.submit_order(buy("MSFT.US"), idempotency_key="manual-order-0002")
    assert submit.value.code == "manual_entry_unresolved_intent"
    with pytest.raises(OrderAuthorizationError) as replace:
        orders.replace_order(first.id, ReplaceOrderRequest(quantity=1, limit_price=322),
                             idempotency_key="manual-replace-001")
    assert replace.value.code == "manual_entry_unresolved_intent"
    assert orders.longbridge_adapter.submit_order.call_count == 1
    assert orders.get_trade_action(parent.intent.id).state == TradingIntentState.UNKNOWN


@pytest.mark.parametrize("status", [
    OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED, OrderStatus.CANCELED,
])
def test_fills_after_snapshot_consume_sell_capacity_until_resync(orders, status):
    sync(orders, positions=[position(2)], captured_at=datetime.now(timezone.utc)-timedelta(seconds=2))
    sell = buy("QQQ.US", side=OrderSide.SELL, quantity=2)
    fills = 2 if status == OrderStatus.FILLED else 1
    orders.longbridge_adapter.submit_order.side_effect = lambda req: ack(req, status=status, filled=fills)
    first = orders.submit_order(sell, idempotency_key="manual-sell-00001")
    with pytest.raises(OrderAuthorizationError) as exc:
        orders.submit_order(sell, idempotency_key="manual-sell-00002")
    assert exc.value.code == "manual_entry_position_reserved"
    assert orders.submit_order(sell, idempotency_key="manual-sell-00001").id == first.id
    assert orders.longbridge_adapter.submit_order.call_count == 1
    # The new snapshot already includes the fills. Only unexecuted working quantities remain.
    sync(orders, positions=[position(2)], captured_at=datetime.now(timezone.utc))
    orders.submit_order(sell.model_copy(update={"quantity": 1}), idempotency_key="manual-sell-00003")
    assert orders.longbridge_adapter.submit_order.call_count == 2


def test_broker_available_position_caps_a_manual_sale(orders):
    sync(orders, positions=[position(100, available="5")], captured_at=datetime.now(timezone.utc))
    sell = buy("QQQ.US", side=OrderSide.SELL, quantity=6)
    with pytest.raises(OrderAuthorizationError):
        orders.submit_order(sell)
    orders.longbridge_adapter.submit_order.assert_not_called()


def test_cross_symbol_purchasing_power_and_replace_exclusion(orders):
    first = orders.submit_order(buy(), idempotency_key="buy-reservation-1")
    with pytest.raises(OrderAuthorizationError) as denied:
        orders.submit_order(buy("MSFT.US"), idempotency_key="buy-reservation-2")
    assert denied.value.code == "manual_entry_buying_power_exceeded"
    assert orders.longbridge_adapter.submit_order.call_count == 1
    # Replacing a working order does not reserve both its old and new size.
    orders.longbridge_adapter.replace_order = Mock(return_value=ack(buy(limit_price=Decimal("322"))).model_copy(
        update={"external_order_id": first.external_order_id}
    ))
    updated = orders.replace_order(first.id, ReplaceOrderRequest(quantity=1, limit_price=322))
    assert updated.limit_price == Decimal("322")
    orders.submit_order(buy("MSFT.US", limit_price=Decimal("50")))
    with pytest.raises(OrderAuthorizationError) as replace:
        orders.replace_order(first.id, ReplaceOrderRequest(quantity=1, limit_price=399))
    assert replace.value.code == "manual_entry_account_risk_exceeded"
    assert orders.longbridge_adapter.replace_order.call_count == 1


def test_existing_option_notional_uses_its_own_multiplier_and_mode(orders):
    from stocks_tool.domain.models import Order
    for mode in (ExecutionMode.PAPER, ExecutionMode.LIVE):
        orders.orders.create_order(Order(
            id=str(uuid4()), broker=BrokerName.LONGBRIDGE, external_account_id=ACCOUNT,
            symbol="QQQ270115C500000.US", asset_type=AssetType.OPTION, side=OrderSide.BUY,
            quantity=1, order_type=OrderType.LIMIT, time_in_force="day", mode=mode,
            status=OrderStatus.SUBMITTED, limit_price="1.25",
            created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
        ))
    with pytest.raises(OrderAuthorizationError) as denied:
        orders.submit_order(buy())
    assert denied.value.code == "manual_entry_account_risk_exceeded"
    orders.submit_order(buy(limit_price=Decimal("260")))


def test_cash_already_frozen_in_trusted_snapshot_is_not_reserved_twice(orders):
    orders.submit_order(buy(limit_price=Decimal("200")))
    sync(orders, buying_power=150, captured_at=datetime.now(timezone.utc),
         raw_payload={"balance": {"buy_power": "150"}})
    orders.submit_order(buy("MSFT.US", limit_price=Decimal("130")))
    with pytest.raises(OrderAuthorizationError) as denied:
        orders.submit_order(buy("SPY.US", limit_price=Decimal("25")))
    assert denied.value.code == "manual_entry_buying_power_exceeded"


def _seed_covered(orders):
    from stocks_tool.db.models import StrategyProposalRecord
    session = orders.orders.session
    for key in ("source", "roll-a", "roll-b"):
        session.add(StrategyProposalRecord(
            id=key, broker_account_id="account", external_account_id=ACCOUNT, execution_mode="paper",
            strategy_id="covered_call_v1", symbol="QQQ.US", title="Option", rationale="test",
            status="executed" if key == "source" else "approved",
            proposed_action="sell_covered_call" if key == "source" else "roll_covered_call",
            candidate_payload={"source_proposal_id": "source"} if key != "source" else {},
        ))
    session.commit()


def _buyback(orders, key, *, symbol="QQQ270115C500000.US"):
    from datetime import date
    from stocks_tool.domain.models import OptionContractRef
    close = key == "source"
    return orders.submit_order(
        buy(symbol, asset_type=AssetType.OPTION, limit_price=Decimal("1"),
            option_contract=OptionContractRef(
                underlying_symbol="QQQ.US", expiration_date=date(2027, 1, 15), strike=500, right="call"
            )),
        idempotency_key="covered-action-"+key,
        action_context=TradingActionContext(
            action="covered_call_close" if close else "covered_call_roll", strategy_id="covered_call_v1",
            entity_id=key, leg="short_call_close" if close else "roll_buyback",
        ),
    )


@pytest.mark.parametrize("key", ["source", "roll-a"])
def test_buyback_requires_current_short_contract(orders, key):
    _seed_covered(orders)
    with pytest.raises(OrderAuthorizationError) as caught:
        _buyback(orders, key)
    assert caught.value.code == "covered_call_short_unavailable"
    orders.longbridge_adapter.submit_order.assert_not_called()


@pytest.mark.parametrize("other", ["source", "roll-b"])
def test_buyback_claim_is_shared_between_roll_and_close_even_for_two_short_contracts(orders, other):
    _seed_covered(orders)
    sync(orders, positions=[position(-2).model_copy(update={
        "symbol": "QQQ270115C500000.US", "asset_type": AssetType.OPTION,
    })], captured_at=datetime.now(timezone.utc))
    first = _buyback(orders, "roll-a")
    assert _buyback(orders, "roll-a").id == first.id
    with pytest.raises(ValueError, match="buyback"):
        _buyback(orders, other)
    assert orders.longbridge_adapter.submit_order.call_count == 1


def test_action_lookup_by_key_only_matches_original_account_and_mode(orders):
    key = "ui:order-submit:local-lookup-0001"
    orders.submit_order(buy(), idempotency_key=key)
    assert orders.find_trade_action(external_account_id=ACCOUNT, mode=ExecutionMode.PAPER,
                                    idempotency_key=key).state == TradingIntentState.PERSISTED
    assert orders.find_trade_action(external_account_id="another", mode=ExecutionMode.PAPER, idempotency_key=key) is None
    assert orders.find_trade_action(external_account_id=ACCOUNT, mode=ExecutionMode.LIVE, idempotency_key=key) is None
    assert orders.longbridge_adapter.submit_order.call_count == 1


def test_refreshing_unchanged_fill_does_not_consume_capacity_again(orders):
    from stocks_tool.db.models import OrderRecord

    sync(orders, positions=[position(2, available="2")], captured_at=datetime.now(timezone.utc))
    sell = buy("QQQ.US", side=OrderSide.SELL)
    filled = ack(sell, status=OrderStatus.FILLED, filled=1)
    orders.longbridge_adapter.submit_order.side_effect = [filled, ack(sell, status=OrderStatus.FILLED, filled=1)]
    orders.longbridge_adapter.get_order = Mock(return_value=filled)
    first = orders.submit_order(sell)
    observed = datetime.now(timezone.utc)
    sync(orders, positions=[position(1, available="1")], captured_at=observed)
    orders.refresh_order(first.id)
    # SQLite's default update timestamp has second precision. Model the
    # sub-second PostgreSQL refresh without sleeping in this test.
    session = orders.orders.session
    session.get(OrderRecord, first.id).updated_at = observed + timedelta(microseconds=1)
    session.commit()
    second = orders.submit_order(sell)
    assert second.status == OrderStatus.FILLED
    assert orders.longbridge_adapter.submit_order.call_count == 2
