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


def test_fills_drops_other_accounts_and_flags_corrections():
    gw = _gateway()
    other = _event("x1", TradeType.BUY)
    other.account = "DU000"
    corrected = _event("e1.01", TradeType.BUY)
    corrected.is_correction = True
    gw.get_fills.return_value = [(other, None), (corrected, None)]
    with _connected(gw) as broker:
        got = broker.fills(datetime(2026, 10, 30, tzinfo=UTC))
    assert [(f.exec_id, f.is_correction) for f in got] == [("e1.01", True)]


def test_fills_records_raw_and_dropped_account_counts():
    gw = _gateway()
    other = _event("x1", TradeType.BUY)
    other.account = "DUR1234567"
    gw.get_fills.return_value = [(other, None), (_event("e1", TradeType.BUY), None)]
    with _connected(gw) as broker:
        assert broker.last_fill_stats is None
        got = broker.fills(datetime(2026, 10, 30, tzinfo=UTC))
        stats = broker.last_fill_stats
    assert len(got) == 1
    assert (stats.raw, stats.dropped_account) == (2, 1)
    assert stats.dropped_formats == ("DUR+7 digits",)


def test_mask_account_never_reveals_more_than_a_short_prefix():
    from qrl.broker_ib import _mask_account

    assert _mask_account("ABCDEFGH") == "<letters:8>"
    assert _mask_account("ABCDEFGH1234") == "<chars:12>"
    assert _mask_account("DUR1234567") == "DUR+7 digits"
    assert _mask_account("1234") == "<chars:4>"
    assert "DEF" not in _mask_account("abcdef12")
    assert _mask_account("AB-CD+12") == "<chars:8>"
    assert _mask_account("ABC.1234") == "<chars:8>"
    assert _mask_account("ABC\u00b2") == "<chars:4>"  # superscript two
    assert _mask_account("AB12\u00b2") == "<chars:5>"


def test_fills_drops_an_all_letter_account_without_echoing_it():
    gw = _gateway()
    other = _event("x1", TradeType.BUY)
    other.account = "ZZZZZZZZ"
    gw.get_fills.return_value = [(other, None)]
    with _connected(gw) as broker:
        broker.fills(datetime(2026, 10, 30, tzinfo=UTC))
        stats = broker.last_fill_stats
    assert stats.dropped_formats == ("<letters:8>",)


def test_failed_fills_call_clears_stale_stats():
    gw = _gateway()
    gw.get_fills.return_value = []
    with _connected(gw) as broker:
        broker.fills(datetime(2026, 10, 30, tzinfo=UTC))
        assert broker.last_fill_stats is not None
        gw.get_fills.side_effect = RuntimeError("boom")
        with pytest.raises(RuntimeError):
            broker.fills(datetime(2026, 10, 30, tzinfo=UTC))
        assert broker.last_fill_stats is None


def test_fills_records_zero_counts_for_no_events():
    gw = _gateway()
    gw.get_fills.return_value = []
    with _connected(gw) as broker:
        assert broker.fills(datetime(2026, 10, 30, tzinfo=UTC)) == []
        stats = broker.last_fill_stats
    assert (stats.raw, stats.dropped_account) == (0, 0)


def test_fills_times_out_instead_of_hanging(monkeypatch):
    import asyncio

    import qrl.broker_ib as ib

    async def never(since):
        await asyncio.sleep(60)

    gw = _gateway()
    gw.get_fills = never
    monkeypatch.setattr(ib, "_FILLS_TIMEOUT", 0.05)
    with _connected(gw) as broker, pytest.raises(asyncio.TimeoutError):
        broker.fills(datetime(2026, 10, 30, tzinfo=UTC))


def test_fills_rejects_a_tzinfo_without_an_offset():
    from datetime import tzinfo

    class NoOffset(tzinfo):
        def utcoffset(self, dt):
            return None

    gw = _gateway()
    with _connected(gw) as broker, pytest.raises(ValueError, match="timezone"):
        broker.fills(datetime(2026, 10, 30, tzinfo=NoOffset()))
    gw.get_fills.assert_not_called()


def test_fills_rejects_a_naive_since():
    gw = _gateway()
    with _connected(gw) as broker, pytest.raises(ValueError, match="timezone"):
        broker.fills(datetime(2026, 10, 30))
    gw.get_fills.assert_not_called()
