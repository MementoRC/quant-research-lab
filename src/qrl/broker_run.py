"""Runs of the IB paper rebalancer (spec: docs/methodology/broker-rebalancer.md):
the evening run, the --flatten kill switch and --accept-positions. Every
input is injected (broker, market loader, risk limits, journal folder, clock)
so tests drive the runs with FakeBroker; `scripts/rebalance.py` only wires the
real objects.

Evening run order: Gate; health checks; weights and closes; session date;
(a) "no new session" (exit 0), (b) same-session rerun, (c) unknown
position; reconcile; size; submit; journal. "No new session" comes first so
late data on the evening after a submitted run exits 0, not as a rerun.
Every outcome other than a submitting run appends one `events.jsonl` line and
never writes a dated journal."""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn, cast

import pandas as pd

from qrl.broker import (
    Broker,
    FillSource,
    Holding,
    Order,
    Position,
    SubmittedOrder,
    to_positions,
)
from qrl.broker_config import BrokerConfig
from qrl.broker_gate import account_refusal, connection_refusal, gate, refusal_holdings
from qrl.broker_journal import (
    append_event,
    dated_path,
    expected_positions,
    fill_sync_lock,
    latest_baseline,
    order_records,
    reconcile,
    recorded_exec_ids,
    stamped_path,
    utc_iso,
    write_journal,
)
from qrl.broker_session import ny_date, session_date
from qrl.live_weights import Market
from qrl.rebalance import Plan, plan
from qrl.risk import RiskLimits


@dataclass(frozen=True)
class RunContext:
    cfg: BrokerConfig
    broker: Broker
    load_market: Callable[[date], Market]
    limits: RiskLimits
    root: Path
    now: Callable[[], datetime]


@dataclass(frozen=True)
class RunResult:
    status: str
    exit_code: int
    detail: str
    path: Path | None = None


class _HaltError(Exception):
    """Raised by `_halt` after its events line is written; carries the run's result."""

    def __init__(self, result: RunResult) -> None:
        super().__init__(result.detail)
        self.result = result


def _halt(
    ctx: RunContext, stamp: datetime, status: str, detail: str, *, exit_code: int = 1, **extra: Any
) -> NoReturn:
    """Append one events line and stop the run; never touches a dated journal."""
    append_event(
        ctx.root, {"recorded_at": utc_iso(stamp), "status": status, "detail": detail, **extra}
    )
    raise _HaltError(RunResult(status, exit_code, detail))


def _halt_gate(ctx: RunContext, stamp: datetime, refusal: str, holdings: list[Holding]) -> NoReturn:
    """A Gate refusal; a "not STK in USD" one also records the offending holdings."""
    offending = refusal_holdings(refusal, holdings)
    extra: dict[str, Any] = {"holdings": offending} if offending else {}
    _halt(ctx, stamp, "refused", refusal, **extra)


def _guarded(ctx: RunContext, body: Callable[[RunContext, datetime], RunResult]) -> RunResult:
    """Run `body`; a halt returns its result; any other exception (data
    download, broker call, a partial submit) is recorded as one "error"
    events line and exits 1, so cron always sees a status and a log line."""
    stamp = ctx.now()
    try:
        return body(ctx, stamp)
    except _HaltError as halt:
        return halt.result
    except Exception as exc:
        detail = repr(exc)
        append_event(ctx.root, {"recorded_at": utc_iso(stamp), "status": "error", "detail": detail})
        return RunResult("error", 1, detail)


def _cash(ctx: RunContext, stamp: datetime) -> float:
    """IB cash (TotalCashValue); an adapter that cannot read it raises LookupError: refuse."""
    try:
        return ctx.broker.cash()
    except LookupError as exc:
        _halt(ctx, stamp, "refused", f"cash unavailable: {exc}")


def _submit_each(
    broker: Broker, orders: list[Order], submitted: list[SubmittedOrder]
) -> tuple[str | None, BaseException | None]:
    """Submit one order at a time, appending what IB accepted to `submitted`,
    so a failure partway still tells us which orders went out. Catches
    BaseException (KeyboardInterrupt too) so the caller journals them before
    re-raising; returns the error text naming the failed order, and the
    exception. If IB accepts an order but `submit` raises before returning,
    that order is known only by its label in the error text."""
    label = ""
    try:
        for order in orders:
            label = f"{order.side} {order.symbol}"
            submitted.extend(broker.submit([order]))
    except BaseException as exc:
        return f"submit of {label} failed: {exc!r}", exc
    return None, None


def _healthy_market(ctx: RunContext, stamp: datetime, today: date) -> Market:
    market = ctx.load_market(today)
    if not market.health.ok:
        failed = "; ".join(
            f"{c.name}: {c.detail}" for c in market.health.checks if c.status != "ok"
        )
        _halt(ctx, stamp, "refused", f"health checks failed: {failed}")
    return market


def _session_checks(
    ctx: RunContext,
    stamp: datetime,
    session: date,
    held: Mapping[str, int],
    universe: pd.Index,
) -> None:
    today = ny_date(stamp)
    if session > today:
        detail = f"latest session {session} is after {today} (America/New_York): future bar or clock skew"
        _halt(ctx, stamp, "refused", detail)
    if session < today:
        detail = f"latest session {session} is before {today} (America/New_York)"
        _halt(ctx, stamp, "no new session", detail, exit_code=0)
    if dated_path(ctx.root, session).exists():
        _halt(ctx, stamp, "refused", f"session {session} already has a submitted journal (rerun)")
    outside = sorted(set(held) - set(universe))
    if outside:
        _halt(ctx, stamp, "refused", f"held symbol(s) outside the universe: {', '.join(outside)}")


def _session_weights(
    ctx: RunContext, stamp: datetime, combined: pd.DataFrame, session: date
) -> pd.Series:
    """The combined weights on the session date itself, never merely the last row."""
    day = pd.Timestamp(session)
    if day not in combined.index:
        _halt(ctx, stamp, "refused", f"no combined weights for session {session}")
    if combined.index[-1] > day:
        detail = f"combined weights run to {combined.index[-1].date()}, after session {session}"
        _halt(ctx, stamp, "refused", detail)
    return cast("pd.Series", combined.loc[day])


def _reconcile(ctx: RunContext, stamp: datetime, held: Mapping[str, int]) -> dict[str, str]:
    try:
        baseline = latest_baseline(ctx.root)
    except ValueError as exc:  # an unreadable journal: halt, never trade on a guess
        _halt(ctx, stamp, "refused", str(exc))
    if baseline is None:
        return {"status": "skipped", "reason": "no previous journal"}
    mismatches = reconcile(baseline["expected_positions"], held)
    if mismatches:
        detail = "positions differ from the previous journal; check, then run --accept-positions"
        _halt(
            ctx,
            stamp,
            "reconcile mismatch",
            detail,
            mismatches=mismatches,
            baseline=baseline["recorded_at"],
        )
    return {"status": "ok", "baseline": str(baseline["recorded_at"])}


def _trade(
    ctx: RunContext,
    stamp: datetime,
    session: date,
    weights: pd.Series,
    closes: pd.Series,
    positions: list[Position],
    reconciled: dict[str, str],
) -> RunResult:
    cash = _cash(ctx, stamp)
    result = plan(weights, closes, positions, cash, ctx.cfg, ctx.limits)
    if result.refusals:
        _halt(ctx, stamp, "refused", "; ".join(result.refusals))
    skipped = [asdict(s) for s in result.skipped]
    if not result.orders:
        detail = f"every delta is zero or inside the deadband ({len(skipped)} skipped)"
        if result.notes:
            detail += f"; {'; '.join(result.notes)}"
        _halt(ctx, stamp, "nothing to trade", detail, exit_code=0, skipped=skipped)
    held = {p.symbol: p.shares for p in positions if p.shares != 0}
    submitted: list[SubmittedOrder] = []
    submit_error, interrupt = _submit_each(ctx.broker, list(result.orders), submitted)
    path = dated_path(ctx.root, session)

    def record() -> dict[str, Any]:
        return _journal(
            ctx, stamp, session, weights, closes, cash, result, held, submitted, reconciled
        )

    # Only a run that submitted orders writes the dated journal. One whose journal
    # was not written does not block a same-session rerun by the dated file; only
    # the Gate's open-orders check and then reconcile against the older baseline
    # stand in the way.
    write = record if submitted else None
    _settle(ctx, stamp, path, write, submitted, submit_error, interrupt)
    return RunResult("submitted", 0, f"{len(submitted)} order(s) queued for the next open", path)


def _settle(
    ctx: RunContext,
    stamp: datetime,
    path: Path,
    record: Callable[[], dict[str, Any]] | None,
    submitted: list[SubmittedOrder],
    submit_error: str | None,
    interrupt: BaseException | None,
    extra: Mapping[str, Any] | None = None,
) -> None:
    """Journal what went out (when `record` is given), then turn any submit or
    journal failure into one "error" events line carrying the order records
    (and `extra`) and raise it (an interrupt is re-raised as itself). Returns
    only when all is well. Shared by the evening run and the flatten run."""
    problems = [submit_error] if submit_error else []
    if record is not None:
        try:
            write_journal(path, record() | {"submit_error": submit_error})
        except BaseException as exc:  # the orders are out; keep them traceable in events.jsonl
            problems.append(f"journal write failed: {exc!r}")
            if interrupt is None and not isinstance(exc, Exception):
                interrupt = exc  # an interrupt during the write; a first one wins
    if problems:
        detail = "; ".join(problems)
        _append_error(ctx, stamp, detail, submitted, extra)
        if interrupt is not None and not isinstance(interrupt, Exception):
            raise interrupt  # KeyboardInterrupt, SystemExit: propagate after journaling
        raise _HaltError(RunResult("error", 1, detail))


def _append_error(
    ctx: RunContext,
    stamp: datetime,
    detail: str,
    submitted: list[SubmittedOrder],
    extra: Mapping[str, Any] | None = None,
) -> None:
    """One "error" events line carrying the submitted order records (and any
    `extra` fields). If they cannot be written as strict JSON, fall back to
    their str(); if the line cannot be written at all, print the detail and
    orders to stderr. Never raises, so it cannot replace a pending
    KeyboardInterrupt."""
    try:
        record: dict[str, Any] = {
            "recorded_at": utc_iso(stamp),
            "status": "error",
            "detail": detail,
            **(extra or {}),
        }
        if submitted:
            record["orders"] = order_records(submitted)
        try:
            append_event(ctx.root, record)
        except (TypeError, ValueError):
            append_event(ctx.root, {**record, "orders": str(record.get("orders"))})
    except Exception as exc:  # last resort: the orders are out and must stay traceable
        print(f"events write failed ({exc!r}): {detail}; orders: {submitted}", file=sys.stderr)


def _journal(
    ctx: RunContext,
    stamp: datetime,
    session: date,
    weights: pd.Series,
    closes: pd.Series,
    cash: float,
    result: Plan,
    held: dict[str, int],
    submitted: list[SubmittedOrder],
    reconciled: dict[str, str],
) -> dict[str, Any]:
    """The dated journal: inputs, weights, equity, plan, pre-trade and expected
    positions, order ids and statuses (only the orders actually submitted)."""
    return {
        "kind": "rebalance",
        "recorded_at": utc_iso(stamp),
        "session_date": session.isoformat(),
        "inputs": {
            "account_id": ctx.cfg.account_id,
            "cash_buffer": ctx.cfg.cash_buffer,
            "deadband": ctx.cfg.deadband,
        },
        "weights": {str(s): float(w) for s, w in weights.items()},
        "closes": {str(s): float(c) for s, c in closes.items() if pd.notna(c)},
        "cash": cash,
        "equity": result.equity,
        "targets": dict(result.targets),
        "plan": {
            "orders": [asdict(o) for o in result.orders],
            "skipped": [asdict(s) for s in result.skipped],
            "notes": list(result.notes),
        },
        "pre_trade_positions": held,
        "submitted": order_records(submitted),
        "expected_positions": expected_positions(held, submitted),
        "reconcile": reconciled,
    }


def sync_fills(
    broker: FillSource, root: Path, now: datetime, lookback: timedelta = timedelta(days=7)
) -> int:
    """Journal IB executions since `now - lookback` as one "fill" event each,
    skipping exec ids already recorded. Read-only toward IB. Returns the number
    appended. `lookback` is an upper bound: IB's actual retention depends on
    gateway/TWS settings and may be the current day only, so sync every trading day."""
    return _sync_fills(broker, root, now, lookback)[0]


def _sync_fills(
    broker: FillSource, root: Path, now: datetime, lookback: timedelta = timedelta(days=7)
) -> tuple[int, int]:
    """`sync_fills` returning (appended, already recorded)."""
    fills = broker.fills(now - lookback)  # the slow IB call stays outside the lock
    count = skipped = 0
    with fill_sync_lock(root):
        known = recorded_exec_ids(root)
        for f in fills:
            if f.exec_id in known:
                skipped += 1
                continue
            known.add(f.exec_id)
            append_event(
                root,
                {
                    "recorded_at": utc_iso(now),
                    "status": "fill",
                    "exec_id": f.exec_id,
                    "order_id": f.order_id,
                    "perm_id": f.perm_id,
                    "symbol": f.symbol,
                    "side": f.side,
                    "qty": str(f.qty),
                    "price": str(f.price),
                    "filled_at": utc_iso(f.filled_at),
                    "fee": None if f.fee is None else str(f.fee),
                    "fee_currency": f.fee_currency,
                    "is_correction": f.is_correction,
                },
            )
            count += 1
    return count, skipped


def _fills_line(broker: object, new: int, already: int) -> str:
    """`fills: N new (...)` with what IB returned, when the broker reports it. Counts
    and masked account formats only, never an account id."""
    stats = getattr(broker, "last_fill_stats", None)
    if stats is None:
        return f"fills: {new} new"
    line = (
        f"fills: {new} new (IB returned {stats.raw}, "
        f"{stats.dropped_account} dropped by account filter, {already} already recorded)"
    )
    if stats.dropped_account and stats.dropped_formats:
        line += f"; dropped account formats: {', '.join(stats.dropped_formats)}"
    return line


def _try_sync_fills(ctx: RunContext, stamp: datetime) -> None:
    """Fill sync inside the evening run: never fatal, a failure is one warning.
    Always prints one line of counts to stderr, also when nothing is new."""
    if not hasattr(ctx.broker, "fills"):
        return
    try:
        new, already = _sync_fills(cast("FillSource", ctx.broker), ctx.root, stamp)
    except Exception as exc:
        append_event(
            ctx.root,
            {
                "recorded_at": utc_iso(stamp),
                "status": "warning",
                "detail": f"fill sync failed: {exc!r}",
            },
        )
        return
    # best effort: a broken stderr is not a sync failure and must not stop the run
    with contextlib.suppress(OSError, ValueError):
        print(_fills_line(ctx.broker, new, already), file=sys.stderr)


def fill_sync_run(ctx: RunContext) -> RunResult:
    """`--sync-fills`: journal executions only; errors become an "error" event."""

    def body(c: RunContext, stamp: datetime) -> RunResult:
        # Only the configured paper account's executions may enter this journal.
        refusal = connection_refusal(c.broker.account(), c.cfg)
        if refusal is not None:
            _halt(c, stamp, "refused", refusal)
        new, already = _sync_fills(cast("FillSource", c.broker), c.root, stamp)
        return RunResult("ok", 0, _fills_line(c.broker, new, already))

    return _guarded(ctx, body)


def _evening(ctx: RunContext, stamp: datetime) -> RunResult:
    refusal, holdings = gate(ctx.cfg, ctx.broker)
    if refusal is not None:
        _halt_gate(ctx, stamp, refusal, holdings)
    _try_sync_fills(ctx, stamp)
    market = _healthy_market(ctx, stamp, ny_date(stamp))
    positions = to_positions(holdings)
    held = {p.symbol: p.shares for p in positions if p.shares != 0}
    latest = market.combined.iloc[-1]  # only to pick the symbols that fix the session date
    session = session_date(market.close, set(held) | {str(s) for s, w in latest.items() if w > 0})
    _session_checks(ctx, stamp, session, held, market.combined.columns)
    weights = _session_weights(ctx, stamp, market.combined, session)
    reconciled = _reconcile(ctx, stamp, held)
    closes = cast("pd.Series", market.close.loc[pd.Timestamp(session)])
    return _trade(ctx, stamp, session, weights, closes, positions, reconciled)


def evening_run(ctx: RunContext) -> RunResult:
    """The daily evening run; see the module docstring for the order of steps."""
    return _guarded(ctx, _evening)


def _checked_holdings(ctx: RunContext, stamp: datetime) -> list[Holding]:
    """Kill switch and accept: only the paper check, the configured-account
    check and the USD/STK check (whole shares included, since orders and
    journals are whole shares). `enabled`, data, reconcile, universe, session
    and open-order checks are skipped."""
    info = ctx.broker.account()
    refusal = connection_refusal(info, ctx.cfg)
    holdings: list[Holding] = []
    if refusal is None:
        holdings = ctx.broker.holdings()
        refusal = account_refusal(info, holdings)
    if refusal is not None:
        _halt_gate(ctx, stamp, refusal, holdings)
    return holdings


def _whole(holdings: list[Holding]) -> dict[str, int]:
    return {p.symbol: p.shares for p in to_positions(holdings) if p.shares != 0}


def _flatten(ctx: RunContext, stamp: datetime) -> RunResult:
    holdings = _checked_holdings(ctx, stamp)
    shorts = sorted(h.symbol for h in holdings if h.quantity < 0)
    if shorts:
        _halt(ctx, stamp, "refused", f"short position(s), not flattened: {', '.join(shorts)}")
    held = _whole(holdings)
    submitted: list[SubmittedOrder] = []
    error: str | None = None
    interrupt: BaseException | None = None
    try:
        submitted.extend(ctx.broker.flatten())
    except BaseException as exc:  # the cancels or sells may be out; record, then re-raise
        error, interrupt = f"flatten failed: {exc!r}", exc
    path = stamped_path(ctx.root, "flatten", stamp)

    def record() -> dict[str, Any]:
        return {
            "kind": "flatten",
            "recorded_at": utc_iso(stamp),
            "pre_trade_positions": held,
            "submitted": order_records(submitted),
            "expected_positions": expected_positions(held, submitted),
        }

    # A failed flatten() leaves no known orders, so no journal is written: its
    # expected positions would be a false baseline or launder a mismatch. The
    # error event keeps the pre-trade positions; the next run's Gate (open
    # orders) or reconcile catches whatever went out.
    _settle(
        ctx,
        stamp,
        path,
        None if error else record,
        submitted,
        error,
        interrupt,
        {"pre_trade_positions": held},
    )
    detail = f"cancelled all open orders; {len(submitted)} sell order(s) queued"
    return RunResult("flattened", 0, detail, path)


def _accept(ctx: RunContext, stamp: datetime) -> RunResult:
    held = _whole(_checked_holdings(ctx, stamp))
    orders = ctx.broker.open_orders()
    if orders:  # queued orders would move the positions being accepted
        _halt(
            ctx,
            stamp,
            "refused",
            f"{len(orders)} open order(s); wait for them to fill or cancel",
        )
    path = stamped_path(ctx.root, "accept", stamp)
    # The audit trail of what this accept overrides; an unreadable journal raises
    # (ValueError) and the run ends as an error event, as in the evening run.
    baseline = latest_baseline(ctx.root)
    overridden = reconcile(baseline["expected_positions"], held) if baseline else []
    write_journal(
        path,
        {
            "kind": "accept",
            "recorded_at": utc_iso(stamp),
            "positions": held,
            "expected_positions": held,
            "previous_baseline": baseline["recorded_at"] if baseline else None,
            "overridden_mismatches": overridden,
        },
    )
    return RunResult("accepted", 0, f"IB positions accepted as expected: {held}", path)


def flatten_run(ctx: RunContext) -> RunResult:
    """Kill switch: cancel_all, then a DAY market SELL per long position
    (unknown symbols included). Works while `enabled` is false; a second
    call is idempotent. Refuses shorts."""
    return _guarded(ctx, _flatten)


def accept_positions_run(ctx: RunContext) -> RunResult:
    """After a reconcile mismatch: record IB's positions as the expected
    positions. Trades nothing."""
    return _guarded(ctx, _accept)
