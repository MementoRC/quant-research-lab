"""IbBroker.fills against a mocked gateway: read-only executions feed."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

pytest.importorskip("market_connector")

from market_connector.orders import TradeType  # noqa: E402
from test_broker_ib import _connected, _gateway  # noqa: E402

from qrl.broker import Fill  # noqa: E402

WHEN = datetime(2026, 11, 4, 14, 31, tzinfo=UTC)


def _event(exec_id: str, side: TradeType) -> SimpleNamespace:
    return SimpleNamespace(
        exec_id=exec_id,
        order_id=7,
        perm_id=9001,
        con_id=1,
        symbol="QQQ",
        side=side,
        price=Decimal("500.25"),
        size=Decimal("10"),
        cum_qty=Decimal("10"),
        time=WHEN,
        account="DU123",
        is_correction=False,
        reconciled=True,
    )


def test_fills_maps_events_and_never_trades():
    gw = _gateway()
    fee = SimpleNamespace(exec_id="e1", order_id=7, fee=Decimal("0.35"), fee_currency="USD")
    gw.get_fills.return_value = [
        (_event("e1", TradeType.BUY), fee),
        (_event("e2", TradeType.SELL), None),
    ]
    since = datetime(2026, 10, 30, tzinfo=UTC)
    with _connected(gw) as broker:
        got = broker.fills(since)
    gw.get_fills.assert_awaited_once_with(since)
    assert got == [
        Fill(
            "e1",
            7,
            9001,
            "QQQ",
            "BUY",
            Decimal("10"),
            Decimal("500.25"),
            WHEN,
            Decimal("0.35"),
            "USD",
        ),
        Fill("e2", 7, 9001, "QQQ", "SELL", Decimal("10"), Decimal("500.25"), WHEN, None, None),
    ]
    assert not hasattr(got[0], "account")
    gw.place_order.assert_not_called()
    gw.cancel_all.assert_not_called()
    assert not any(c[0].startswith("cancel") for c in gw.method_calls)


def test_fills_rejects_a_naive_since():
    gw = _gateway()
    with _connected(gw) as broker, pytest.raises(ValueError, match="timezone"):
        broker.fills(datetime(2026, 10, 30))
    gw.get_fills.assert_not_called()
