# Broker rebalancer: daily automatic trading of the combined portfolio on an IB paper account

Status: Implemented 2026-11-05 (PR #102); connector pinned at tag v0.7.0.
Implements PLAN.md milestone 3.4, amendment 2026-11-05.
The forward paper track (`config/paper.yaml`, `src/qrl/paper.py`) is
unaffected.

## Purpose

A daily, fully automatic rebalancer. It trades qrl's combined portfolio on an
Interactive Brokers PAPER account through hb-market-connector. The combined
portfolio is the one `scripts/daily_check.py` builds: the `portfolio.yaml`
core times the core share of `profile.yaml`'s `capital_split`. The sleeve is
currently empty, so its share stays cash.

## Not a test

Execution only. No strategy, metric, period, criteria or ledger rule changes,
and no locked file is edited. It adds no trials to any search run.

## Owner decisions (2026-11-05)

- Trade the combined portfolio.
- Fully automatic: no human confirm step.
- Evening run after the close. Orders are market-on-open (MOO: a MARKET
  order with time in force `OPG`, `outside_rth=False`), which IB holds for
  the next opening auction. This matches the engine's timing contract:
  weights from the close of day t execute at the open of day t+1. The
  connector sets no local cut-off; IB rejects a late MOO order. The
  exchanges' MOO cut-off is about 09:28 ET (an exchange rule, not stated
  by the connector), long after the 18:30 ET run.
- Market-on-open since hb-market-connector #180 landed (#184).
- Install the connector from a pinned git commit.
- Paper only.

## Components

- `src/qrl/broker.py`: the `Broker` Protocol, fully typed:
  - `account() -> AccountInfo`
  - `holdings() -> list[Holding]`
  - `cash() -> float`
  - `open_orders() -> list[OpenOrder]`
  - `submit(orders: list[Order]) -> list[SubmittedOrder]`
  - `flatten() -> list[SubmittedOrder]`

  Dataclasses: `AccountInfo(account_id, base_currency, paper, port)` (the
  connection spec's paper flag and port, for the paper check);
  `Holding(symbol, sec_type, currency, quantity: Decimal)` (a position as IB
  reports it, for the USD/STK/whole-share check); `Position(symbol, shares:
  int)`, built by `to_positions(holdings)` once the Gate has passed;
  `Order(symbol, side BUY/SELL, shares: int > 0)`; `OpenOrder(symbol, side,
  shares, order_id)`; `SubmittedOrder(order: Order, order_id: int, status:
  str)`. `FakeBroker` is an in-memory implementation for tests.
- `src/qrl/rebalance.py`: a pure planner,
  `plan(target_weights, closes, positions, cash, cfg, limits) -> Plan(orders,
  skipped with reasons, refusals)` (limits: the `config/profile.yaml` `risk:`
  caps, see Refusals). All sizing and safety rules live here.
  `scripts/` is not covered by `pytest --cov`, so logic stays in `src/qrl`.
- `src/qrl/broker_ib.py`: the IB adapter over
  `market_connector.exchanges.interactive_brokers.factory.build_ib_gateway(IbConnectionSpec(host,
  port, client_id, account_id, paper=True, fetch_all_open_orders=True))`. The
  connector is async-only (`await gateway.start()` / `stop()`,
  `get_positions`, `place_order(InstrumentRef(symbol, STOCK,
  quote_currency="USD"), HBOrder(order_type=MARKET, side, amount=Decimal,
  time_in_force=OPG, outside_rth=False))`, `cancel_order(handle)`,
  `cancel_all()`). `cash()` reads `get_account_summary("USD").total_cash_value`
  (#181, landed as #185). Open orders come from the sync
  `gateway.get_open_orders()`, after the adapter repeats the all-open-orders
  request itself (the connector only logs a failed sync at connect); a
  failure raises. `account()` reports IB's own facts: the connector echoes the
  configured account id in its summary, so the adapter reads IB's
  managed-accounts list (the connector's public `managed_accounts()`). An
  empty or unreadable list refuses the run. If the configured id is not in
  the list the first managed account is reported, so the Gate refuses as "not
  the configured account". `paper` is true only if the reported id and every
  managed account are DU-prefixed (a mixed live and paper login is refused).
  The adapter also refuses a live port or non-DU account in its own config.
  The adapter is a context manager holding one
  event loop and one connected gateway for the whole run; `__exit__` stops
  the gateway and closes the loop. It is importable only in the `broker` pixi environment (lazy import).
  `fills(since)` (a separate `FillSource` protocol, not part of `Broker`) calls
  only `gateway.get_fills(since)` (tz-aware `since`, naive raises ValueError)
  and maps each event and its optional fee to a `Fill`, dropping the account.
- `scripts/rebalance.py` and pixi tasks `rebalance` and `fill-sync` in
  environment `broker`. IO only.
- `config/broker.yaml` (new, not hash-locked, strictly validated, unknown keys
  rejected):

  | key | rule |
  |---|---|
  | `enabled` | bool |
  | `host` | string |
  | `port` | int |
  | `client_id` | int >= 0, fixed in the file |
  | `account_id` | string |
  | `cash_buffer` | default 0.01, in [0, 0.10] |
  | `deadband` | default 0.005 (of equity), in [0, 0.05] |

  The committed file keeps placeholders. The owner keeps real settings in a
  gitignored `config/broker.local.yaml`, same keys; when it exists the script
  and the live test read it instead of `config/broker.yaml`
  (`broker_config_path`).

## Delivery

Two parts. The first PR ships the broker protocol, `FakeBroker`, the planner,
the journal and reconcile logic, config loading and the script, all tested
against `FakeBroker`. The IB adapter and the `broker` pixi environment follow
in a second PR once the connector exposes TotalCashValue. The plan's first
task proves the dependency by reading the connector source at the pinned
commit for an account-summary / TotalCashValue accessor. If it is there, both
parts go in one PR. A gated live test confirms it later.

## Cash and equity

The connector's `get_balance("USD")` returns AvailableFunds. That is
margin-based, not cash. The adapter's `cash()` must return the USD
TotalCashValue. It comes from `get_account_summary("USD")` (hb-market-connector
#181, landed as #185); an unreported value refuses the run. The summary's
`currency` is the requested code ("BASE" when none is given), not the base
currency's name, so the base is taken to be USD exactly when the USD summary
has a NetLiquidation, which IB reports only in the base currency; otherwise
the run refuses. Never fall back to AvailableFunds.

Refuse when the account base currency is not USD, or when any position is not
STK or not USD.

## Universe

The universe is the columns of the combined weight frame: all core tickers
(both risk_on and risk_off) plus sleeve tickers. There is no CASH ticker;
unallocated weight simply stays as cash. A held universe symbol with weight 0
is fully exited. A held symbol outside the universe means refuse.

## Evening run

In order:

1. **Gate.** The first step after connecting to IB. It keeps only checks that
   need just the connection, in this order: (1) `enabled`; (2) the 3-part
   paper check, then the reported account must equal `account_id` in
   `config/broker.yaml`; (3) the account base currency is USD, every position
   is STK in USD, and every quantity is a whole number; (4) no open orders. Every
   refusal sends no orders, appends an events line and exits non-zero.
2. **Data and session.** Run the `qrl.health` daily checks. Build the
   combined weights frame and the closes, then compute the session date: the
   date of the latest bar for all held and non-zero-target symbols (not the
   wall-clock date). Only then, in order: (a) the "no new session" exit: if the
   session date is earlier than today's date in America/New_York, exit 0 with
   status "no new session": no reconcile, no orders; (b) the same-session
   rerun check (see Journal); (c) the unknown-position check (universe = the
   frame's columns). Checking "no new session" first means late data on the
   evening after a submitted run exits 0 instead of counting as a rerun. This
   covers weekends, holidays and late data. A stale symbol with a zero target
   that is not held is ignored (stated explicitly). The separate daily health
   check (one-business-day tolerance, exits non-zero) catches a persistent
   vendor lag, not the rebalancer. Data-dependent refusals (a missing or NaN
   close, NaN or negative weights, risk caps) are checked during sizing.
3. **Reconcile.** `expected = pre-trade positions + submitted deltas` from the
   previous journal. Reconcile runs at the start of the next evening's run,
   after the open fills. Positions must match exactly, symbol by symbol, in
   shares. The journal records each order's status as seen at submit time;
   rejected or cancelled orders count as delta 0 in `expected`. "Previous
   journal" is the file with the greatest `recorded_at` among submitted-run,
   flatten and accept files; never order by filename. If there is none, skip reconcile and say so in
   the journal; the unknown-position rule still applies.
   On a mismatch: record it, send no orders, exit non-zero. Trading stays
   halted until a human runs `rebalance --accept-positions`, which writes
   `reports/broker/<NY-date>-accept-<HHMMSS>.json`; its recorded IB positions
   become the expected positions. That run trades nothing, and refuses while
   any order is open ("N open order(s); wait for them to fill or cancel").
4. **Size.** Any held or non-zero-target symbol with a missing or NaN latest
   close: refuse the whole run. Never value it at 0.
   `equity = IB cash + sum(shares x our close)`. Cash is TotalCashValue (see
   above). `target_shares = floor(w x equity x (1 - cash_buffer) / close)` as
   a Python int.
5. **Orders.** `delta = target - held`. Skip if `|delta x close| < deadband x
   equity`, unless the target is 0 (full exits always go). There is no minimum
   order size beyond the deadband. Sells are listed before buys, but that is
   best effort only: queued market orders all hit the same open. Sells that
   the deadband skips leave shares unsold, so buys are capped: they are scaled
   down, rounding down, until their cost at our closes is no more than cash
   plus the surviving sells' proceeds minus the cash buffer (no cash after the
   buffer means no buys; sells are never touched, and the plan records a note).
   The buffer itself stays for open-versus-close price moves.
6. **Submit** market-on-open orders (MARKET, time in force `OPG`),
   `outside_rth=False`.
7. **Journal** to `reports/broker/<session-date>.json` (private, gitignored,
   never under `site/`): inputs, weights, equity, plan, pre-trade and expected
   positions, order ids and status, skips. Only a run that submits orders
   writes this dated file. Flatten and accept-positions keep their
   timestamped files. Every other outcome (refusals at any step, reconcile
   mismatches, "no new session") appends one line to
   `reports/broker/events.jsonl` and never writes or overwrites a dated
   journal, so a rerun of a session that already submitted cannot damage that
   session's journal. The same-session rerun refusal fires if the dated file
   exists. Every journal file and events line records `recorded_at` as a UTC
   ISO timestamp. Journal writes are atomic and never overwrite: a crash can
   leave a stray `.tmp` file but never a truncated journal. A journal that
   cannot be read (bad JSON, or a missing or naive `recorded_at`) halts the
   run with an error naming the file; it is never skipped.

### Fill sync

Right after the Gate passes, the evening run journals IB's executions
(`IbBroker.fills(since)`, backed by the connector's `get_fills`): one
`events.jsonl` line per new execution id, with `status` "fill", `exec_id`,
`order_id`, `perm_id`, `symbol`, `side`, `qty`, `price`, `filled_at` (UTC ISO),
`fee`, `fee_currency` (decimals as strings; fee may be null). No account id is
ever written. Execution ids already in `events.jsonl` are skipped, so the sync
is idempotent. It is read-only toward IB (no order is placed, modified or
cancelled) and never fatal: if it raises, the run appends a "warning" line
("fill sync failed: ...") and carries on. `pixi run -e broker fill-sync`
(`rebalance --sync-fills`) runs only the sync, prints "fills: N new" and needs
neither `enabled` nor the Gate.

#### Morning fill sync

On this IB Gateway setup, a probe on 2026-12-31 returned no executions from
earlier days; IB's retention depends on gateway/TWS settings. The evening run places market-on-open orders
that fill at about 08:30 Chicago the next morning, so the evening run's sync
cannot see them. The evening sync is kept but normally finds nothing. The
`qrl-fill-sync` timer runs `fill-sync` Monday to Friday at 09:00 America/Chicago,
after the open, and journals that day's open fills. A manual weekly sync is not
enough: on this gateway setup a missed fill was not returned the next day, so
recovery through the API cannot be relied on (retention depends on the
gateway/TWS settings). The timer has no automatic retry: if the 09:00 sync
fails (the unit shows failed), run `systemctl --user start qrl-fill-sync.service`
the same day, while IB still returns that day's executions. The service goes
through the shared lock. Manual retries should always use
`systemctl --user start qrl-fill-sync.service`, because the bare
`pixi run -e broker fill-sync` bypasses the lock and can collide with any other
broker command using the same IB client id.

Both `qrl-fill-sync.service` and `qrl-rebalance.service` run under
`flock -w 600 %t/qrl-ib.lock` so they never share the IB client id at once.
Both set `TimeoutStartSec` (fill sync 20 min, rebalance 2 h); both values include
the up-to-10-minute lock wait. For the scheduled
18:00 rebalance start, the lock is released before the 09:00 sync. After a late
start, fill sync waits up to 10 minutes for the lock (`flock -w 600`) and
otherwise fails that run; re-run it with the service once the rebalance is done.
If the rebalance is killed by its 2 h timeout during order submission, some
orders may already be live at IB without a journal entry. Before re-running the
rebalance, every order the killed run attempted must have a known final status in
IB (or TWS): filled, cancelled or rejected, with none pending. Reconcile fills
against positions. Otherwise a retry can duplicate an unresolved submission.
Re-copy the installed `qrl-rebalance.service` if it changed, then run
`systemctl --user daemon-reload`.

## Refusals (no orders sent)

- The connection is not paper. The paper check needs all of: `spec.paper` is
  True, the port is not 4001 or 7496, and the account id starts with "DU".
  The account the connection reports must also equal `account_id` in
  `config/broker.yaml`.
- The account base currency is not USD, or any position is not STK or not USD.
- The account holds a symbol outside the universe.
- Any open order exists for the account (the adapter sets
  `fetch_all_open_orders=True`). Never auto-cancel.
- The session's journal already records submitted orders, so a same-session
  rerun errors.
- Any held or non-zero-target symbol has a missing, NaN, infinite or
  non-positive latest close.
- A position quantity is not a whole number of shares, a symbol appears in two
  positions, or a position is short.
- Equity (IB cash plus held shares at our closes) is not a positive, finite
  number.
- The target weights fail the `qrl.risk` caps from `config/profile.yaml`
  `risk:` (long-only, gross <= 1.0; no leverage, per the owner decision). The
  planner builds a one-row combined frame and calls
  `qrl.risk.check_portfolio` with an empty sleeve. It also refuses explicitly
  on any NaN or negative weight, because `check_portfolio` passes NaN weights.
- `enabled: false`.

## Kill switch

`pixi run -e broker rebalance --flatten` (PLAN 3.4 kill switch).

- The only checks are the paper-only check and the USD/STK check. It works
  even when `enabled` is false and skips the data, reconcile, universe and
  session checks.
- It calls `cancel_all()` first, then sends one DAY market SELL for each long
  position (DAY, not MOO, so it also works during the session), unknown
  symbols included. Short positions mean refuse and report.
- It journals to `reports/broker/<NY-date>-flatten-<HHMMSS>.json`.
- A second `--flatten` is allowed and idempotent, because it calls
  `cancel_all()` first.
- Its queued sells leave open orders, so normal runs refuse until those fill.
  That is intended.
- The next normal run reconciles against the flatten's expected positions
  (all zero).

## Scheduling

Systemd user units in `deploy/systemd/` run `pixi run -e broker rebalance`
Monday to Friday at 18:00 America/Chicago (US close is 15:00 there). They are
installed and enabled on the owner's machine; `qrl-fill-sync` must be installed
and enabled the same way (below). `Persistent=false`, so a run missed while the
machine was off is not replayed later (a late replay could submit stale
orders). The kill switch `--flatten` is a manual command and is unaffected.

```
mkdir -p ~/.config/systemd/user
cp deploy/systemd/qrl-rebalance.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now qrl-rebalance.timer   # turn on
systemctl --user list-timers qrl-rebalance.timer    # next run
journalctl --user -u qrl-rebalance                  # logs of past runs
systemctl --user disable --now qrl-rebalance.timer  # turn off
```

The service assumes the repo at `~/PycharmProjects/quant-research-lab` and pixi
at `~/.pixi/bin/pixi`; edit the copies if either differs. A refusal or error
exits non-zero and shows as a failed unit; the journal under
`reports/broker/` has the detail.

A second pair, `qrl-paper-track.service` and `.timer`, runs `pixi run
paper-track` (default env, refreshes prices, writes the private
`reports/paper_track.json`) Monday to Friday at 18:30 America/Chicago, after the
rebalance, and is ordered `After=qrl-rebalance.service` so the two never refresh
the shared price cache at once. It uses `Persistent=true`: a missed refresh is
harmless to replay. Two prerequisites: the ledger must already hold the
`config/paper.yaml` pin (run `pixi run paper-track --pin` once, otherwise the
unit fails and the report stays stale), and user timers only fire while the
user manager runs, so run `loginctl enable-linger $USER` if the host is not
always logged in. Install it the same way:

```
cp deploy/systemd/qrl-paper-track.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now qrl-paper-track.timer
systemctl --user list-timers qrl-paper-track.timer
systemctl --user disable --now qrl-paper-track.timer
```

A third pair, `qrl-fill-sync.service` and `.timer`, runs the `fill-sync` task
in the `broker` env Monday to Friday at 09:00 America/Chicago (see Morning fill
sync). It uses `Persistent=true`: the sync is read-only and idempotent. Install it the
same way:

```
cp deploy/systemd/qrl-fill-sync.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now qrl-fill-sync.timer
systemctl --user list-timers qrl-fill-sync.timer
systemctl --user disable --now qrl-fill-sync.timer
```

## Packaging

A new pixi feature and environment `broker` with the pypi dependency
`hb-market-connector`, a standalone repo, from git
`https://github.com/MementoRC/hb-market-connector.git` (no subdirectory) at
the pinned tag v0.7.0, plus `ib_async>=2.1,<3` (the connector declares no
extra for it). The broker feature caps `python-tzdata` below 2026, because
`ib_async` 2.x caps `tzdata` below 2026; the other environments are not
affected. The default, dev and ci environments are unchanged; CI never
installs the connector. The connector requires Python >= 3.12 and pulls four
MementoRC git dependencies (hb-logger, hb-data-type-primitives,
hb-event-bus, hb-rate-limit).

## Testing

- Planner unit tests: flooring, buffer, deadband, full exits, sell-before-buy,
  NaN and negative weights, and each refusal.
- Config tests: defaults, ranges, unknown keys, types.
- The America/New_York date across a DST change and around midnight (session
  date vs wall clock).
- Each of the three paper-check parts failing on its own.
- A fractional position quantity refused; a non-USD base currency refused; a
  non-STK or non-USD position refused.
- The order of the Gate checks, and of the step 2 checks ("no new session",
  rerun, unknown position), including late data on the evening after a
  submitted run (exit 0, not a rerun).
- `events.jsonl` written on "no new session", and no dated journal touched.
- The reconcile baseline chosen by `recorded_at`, not filename.
- A test that importing `qrl.broker` or `qrl.rebalance` never imports
  `market_connector`.
- `FakeBroker` end-to-end evening run, including a reconcile mismatch and
  `--accept-positions`, a first run with no journal, "no new session", a
  rerun on the same date, open orders, and `--flatten`.
- Adapter tests with a mocked gateway (`AsyncMock`), including `fills()`
  mapping (fee absent, naive `since` refused) and that no order is placed or
  cancelled by it.
- Fill sync: `FakeBroker` records fills; `sync_fills` is idempotent; events
  carry no account key; the evening run records fills and continues with a
  "warning" event when the sync raises; `--sync-fills` prints the count.
- One live paper test, marked and skipped unless `IB_GATEWAY_HOST` is set.

## Known differences from the backtest

- Whole shares plus the cash buffer leave a small cash drag.
- The deadband lets weights drift where the engine rebalances exactly daily.
- MOO orders fill in the opening auction, close to the engine's open price
  but not identical to the data vendor's open.
- IB paper fills and commissions differ from the criteria `cost_bps`.
- IB cash may earn interest while the engine assumes 0%.
- Paper market data is delayed. It is not used for sizing; sizing uses our
  closes.

## Out of scope

- Live trading. It needs a future PLAN amendment and a code change.
- Sleeve candidates on IB.
- Enabling the schedule. See "Scheduling"; it ships off.
- hb-market-connector #182 (fractional shares). #180 and #181 landed (#184,
  #185). Fill history (`get_fills(since)`, #185) is journaled (see "Fill
  sync") but not used for reconcile, which stays position-based.

## Implementation notes (2026-11-05)

- Helpers: `qrl.live_weights` (combined weights, shared with
  `scripts/daily_check.py`), `qrl.broker_config`, `qrl.broker_session`,
  `qrl.broker_journal`, `qrl.broker_gate`, `qrl.broker_run`.
- A failing `qrl.health` report refuses the run (exit 1). A plan with no
  orders is "nothing to trade" (events line, exit 0). `--flatten` and
  `--accept-positions` also refuse fractional quantities.
- The rebalancer loads prices with `refresh=True`, like the paper track.
- `OrderHandle` has no symbol, side or quantity, so the IB adapter keeps its
  own order-id-to-order mapping; open orders it did not place are reported
  as UNKNOWN (the Gate only needs to know they exist).
