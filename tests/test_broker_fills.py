"""Fill sync: executions journaled as "fill" events (read-only toward IB)."""

from __future__ import annotations

import importlib.util
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from test_broker_run import EVENING, _ctx, _events, _market

from qrl.broker import FakeBroker, Fill, FillStats, Holding, Order
from qrl.broker_config import BrokerConfig
from qrl.broker_journal import append_event, recorded_exec_ids
from qrl.broker_run import evening_run, sync_fills

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)


def _filled_broker() -> FakeBroker:
    broker = FakeBroker(
        cash_usd=100_000.0, record_fills=True, clock=lambda: NOW - timedelta(hours=1)
    )
    broker.submit([Order("QQQ", "BUY", 10), Order("GLD", "SELL", 2)])
    broker.fill_all({"QQQ": 500.0, "GLD": 200.0})
    return broker


def test_fake_broker_records_a_fill_per_executed_order():
    broker = _filled_broker()
    got = broker.fills(NOW - timedelta(days=1))
    assert [(f.symbol, f.side, f.qty, f.price) for f in got] == [
        ("QQQ", "BUY", Decimal(10), Decimal("500.0")),
        ("GLD", "SELL", Decimal(2), Decimal("200.0")),
    ]
    assert len({f.exec_id for f in got}) == 2
    assert broker.fills(NOW) == []


def test_sync_fills_appends_once_and_is_idempotent(tmp_path):
    broker = _filled_broker()
    assert sync_fills(broker, tmp_path, NOW) == 2
    assert sync_fills(broker, tmp_path, NOW) == 0
    events = _events(tmp_path)
    assert len(events) == 2
    assert {e["status"] for e in events} == {"fill"}
    assert recorded_exec_ids(tmp_path) == {f.exec_id for f in broker.executed}
    first = events[0]
    assert first["qty"] == "10"
    assert first["price"] == "500.0"
    assert first["fee"] is None
    assert first["recorded_at"] == "2026-11-05T12:00:00+00:00"
    assert first["filled_at"] == "2026-11-05T11:00:00+00:00"


def test_fill_events_carry_no_account_key(tmp_path):
    sync_fills(_filled_broker(), tmp_path, NOW)
    for event in _events(tmp_path):
        assert not any("account" in key for key in event)
        assert "DU123" not in json.dumps(event)


def test_fee_is_journaled_as_text(tmp_path):
    fill = Fill("e1", 1, 2, "QQQ", "BUY", Decimal(1), Decimal("5"), NOW, Decimal("0.35"), "USD")

    class Source:
        def fills(self, since):
            return [fill]

    assert sync_fills(Source(), tmp_path, NOW) == 1
    (event,) = _events(tmp_path)
    assert (event["fee"], event["fee_currency"]) == ("0.35", "USD")


def test_recorded_exec_ids_handles_missing_file_and_blank_lines(tmp_path):
    assert recorded_exec_ids(tmp_path) == set()
    append_event(tmp_path, {"status": "fill", "exec_id": "a"})
    append_event(tmp_path, {"status": "error", "exec_id": "b"})
    with (tmp_path / "events.jsonl").open("a") as fh:
        fh.write("\n\n")
    assert recorded_exec_ids(tmp_path) == {"a"}


def test_evening_run_records_fills(tmp_path):
    broker = FakeBroker(
        cash_usd=100_000.0, record_fills=True, clock=lambda: EVENING - timedelta(hours=2)
    )
    broker.submit([Order("QQQ", "BUY", 5)])
    broker.fill_all({"QQQ": 500.0})
    result = evening_run(_ctx(tmp_path, broker, _market()))
    assert result.exit_code == 0
    fills = [e for e in _events(tmp_path) if e["status"] == "fill"]
    assert [(e["symbol"], e["side"]) for e in fills] == [("QQQ", "BUY")]


class _FailingFills(FakeBroker):
    def fills(self, since):
        raise RuntimeError("no executions today")


def test_evening_run_continues_with_a_warning_when_fills_raise(tmp_path):
    broker = _FailingFills(cash_usd=100_000.0)
    result = evening_run(_ctx(tmp_path, broker, _market()))
    assert (result.status, result.exit_code) == ("submitted", 0)
    (event,) = _events(tmp_path)
    assert event["status"] == "warning"
    assert "fill sync failed" in event["detail"]
    assert "no executions today" in event["detail"]


def test_evening_run_works_with_a_broker_without_fills(tmp_path):
    class Plain:
        """Delegates to a FakeBroker but exposes no `fills`."""

        def __init__(self) -> None:
            self._inner = FakeBroker(cash_usd=100_000.0)

        def __getattr__(self, name):
            if name == "fills":
                raise AttributeError(name)
            return getattr(self._inner, name)

    result = evening_run(_ctx(tmp_path, Plain(), _market()))
    assert (result.status, result.exit_code) == ("submitted", 0)
    assert _events(tmp_path) == []


def _cli():
    spec = importlib.util.spec_from_file_location(
        "rebalance_cli_fills", ROOT / "scripts" / "rebalance.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_sync_fills_prints_the_count_and_writes_events(tmp_path, monkeypatch, capsys):
    cli = _cli()
    cfg = BrokerConfig(False, "127.0.0.1", 4002, 17, "DU123")  # disabled: sync still runs
    broker = FakeBroker(held=[Holding("QQQ", "STK", "USD", Decimal(1))], record_fills=True)
    broker.submit([Order("QQQ", "BUY", 3)])
    broker.fill_all({"QQQ": 400.0})
    monkeypatch.setattr(cli, "load_broker_config", lambda path: cfg)
    monkeypatch.setattr(cli, "_open_broker", lambda c: nullcontext(broker))
    assert cli.main(["--sync-fills", "--journal-dir", str(tmp_path)]) == 0
    assert "fills: 1 new" in capsys.readouterr().out
    assert [e["status"] for e in _events(tmp_path)] == ["fill"]
    assert cli.main(["--sync-fills", "--journal-dir", str(tmp_path)]) == 0
    assert "fills: 0 new" in capsys.readouterr().out


def test_cli_sync_fills_failure_is_an_error_event(tmp_path, monkeypatch, capsys):
    cli = _cli()
    cfg = BrokerConfig(True, "127.0.0.1", 4002, 17, "DU123")
    monkeypatch.setattr(cli, "load_broker_config", lambda path: cfg)
    monkeypatch.setattr(cli, "_open_broker", lambda c: nullcontext(_FailingFills()))
    assert cli.main(["--sync-fills", "--journal-dir", str(tmp_path)]) == 1
    assert _events(tmp_path)[-1]["status"] == "error"


def test_recorded_exec_ids_skips_a_torn_line(tmp_path):
    append_event(tmp_path, {"status": "fill", "exec_id": "a"})
    with (tmp_path / "events.jsonl").open("a") as fh:
        fh.write('{"status": "fill", "exec_i\n')
    append_event(tmp_path, {"status": "fill", "exec_id": "b"})
    assert recorded_exec_ids(tmp_path) == {"a", "b"}


def test_correction_flag_is_journaled(tmp_path):
    fill = Fill("e1.01", 1, 2, "QQQ", "BUY", Decimal(1), Decimal("5"), NOW, is_correction=True)

    class Source:
        def fills(self, since):
            return [fill]

    sync_fills(Source(), tmp_path, NOW)
    (event,) = _events(tmp_path)
    assert event["is_correction"] is True


def test_fill_sync_run_refuses_a_foreign_account(tmp_path):
    from qrl.broker_run import fill_sync_run

    cfg = BrokerConfig(True, "127.0.0.1", 4002, 17, "DU999")
    ctx = _ctx(tmp_path, _filled_broker(), _market())
    result = fill_sync_run(type(ctx)(**{**ctx.__dict__, "cfg": cfg}))
    assert (result.status, result.exit_code) == ("refused", 1)
    assert [e["status"] for e in _events(tmp_path)] == ["refused"]


class _StatsSource(FakeBroker):
    def __init__(self) -> None:
        super().__init__()
        self.last_fill_stats = FillStats(3, 2, ("DUR+7 digits",))

    def fills(self, since):
        return [Fill("e1", 1, 2, "QQQ", "BUY", Decimal(1), Decimal("5"), NOW)]


def test_sync_fills_line_has_counts_and_no_account_id(tmp_path, monkeypatch, capsys):
    cli = _cli()
    cfg = BrokerConfig(True, "127.0.0.1", 4002, 17, "DU123")
    monkeypatch.setattr(cli, "load_broker_config", lambda path: cfg)
    monkeypatch.setattr(cli, "_open_broker", lambda c: nullcontext(_StatsSource()))
    assert cli.main(["--sync-fills", "--journal-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "fills: 1 new (IB returned 3, 2 dropped by account filter, 0 already recorded)" in out
    assert "DUR+7 digits" in out
    assert "DU123" not in out


def test_evening_run_prints_fill_counts_to_stderr_even_when_zero(tmp_path, capsys):
    broker = FakeBroker(cash_usd=100_000.0)
    broker.last_fill_stats = FillStats(0, 0)
    evening_run(_ctx(tmp_path, broker, _market()))
    err = capsys.readouterr().err
    assert "fills: 0 new (IB returned 0, 0 dropped by account filter, 0 already recorded)" in err


def test_evening_run_survives_a_broken_stderr_without_a_warning(tmp_path, monkeypatch):
    import sys

    class BrokenStderr:
        def write(self, text):
            raise BrokenPipeError

        def flush(self):
            raise BrokenPipeError

    broker = FakeBroker(cash_usd=100_000.0)
    broker.last_fill_stats = FillStats(0, 0)
    monkeypatch.setattr(sys, "stderr", BrokenStderr())
    result = evening_run(_ctx(tmp_path, broker, _market()))
    assert (result.status, result.exit_code) == ("submitted", 0)
    assert not any("fill sync failed" in str(e.get("detail")) for e in _events(tmp_path))


def test_evening_run_survives_a_closed_stderr_without_a_warning(tmp_path, monkeypatch):
    import io
    import sys

    closed = io.StringIO()
    closed.close()  # print() to it raises ValueError: I/O operation on closed file
    broker = FakeBroker(cash_usd=100_000.0)
    broker.last_fill_stats = FillStats(0, 0)
    monkeypatch.setattr(sys, "stderr", closed)
    result = evening_run(_ctx(tmp_path, broker, _market()))
    assert (result.status, result.exit_code) == ("submitted", 0)
    assert not any("fill sync failed" in str(e.get("detail")) for e in _events(tmp_path))


def test_cli_sync_fills_needs_no_strategy_config(tmp_path, monkeypatch, capsys):
    cli = _cli()
    cfg = BrokerConfig(True, "127.0.0.1", 4002, 17, "DU123")

    def boom(*args, **kwargs):
        raise FileNotFoundError("profile missing")

    monkeypatch.setattr(cli, "load_broker_config", lambda path: cfg)
    monkeypatch.setattr(cli, "load_profile_with_hash", boom)
    monkeypatch.setattr(cli, "load_portfolio_config", boom)
    broker = FakeBroker(record_fills=True)  # real clock: the CLI syncs from the real now
    broker.submit([Order("QQQ", "BUY", 3)])
    broker.fill_all({"QQQ": 400.0})
    monkeypatch.setattr(cli, "_open_broker", lambda c: nullcontext(broker))
    assert cli.main(["--sync-fills", "--journal-dir", str(tmp_path)]) == 0
    assert "fills: 1 new" in capsys.readouterr().out


def test_sync_fills_is_mutually_exclusive_with_the_other_modes():
    with pytest.raises(SystemExit):
        _cli()._build_arg_parser().parse_args(["--sync-fills", "--flatten"])
