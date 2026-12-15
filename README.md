# Quant Research Lab

A disciplined backtesting pipeline for systematic trading research, with a dashboard
that publishes itself to GitHub Pages after every market close.

The goal is not a magic strategy. It is a repeatable process: fixed rules, honest
tests, and a record of everything tried, so strategies can be found, checked, and
replaced as they stop working.

> This is a research and learning tool, not financial advice. Backtests do not predict
> future returns.

## How it works

```
 GitHub Actions (weekdays after the close)            GitHub Pages
 ┌─────────────────────────────────────────┐          ┌─────────────────────────┐
 │ 1. pytest: timing, costs, look-ahead    │          │ site/index.html         │
 │ 2. download prices (Yahoo Finance)      │  deploy  │ reads data/results.json │
 │ 3. run strategies + benchmarks          │ ───────▶ │ <you>.github.io/<repo>/ │
 │ 4. write site/data/results.json         │          └─────────────────────────┘
 └─────────────────────────────────────────┘
```

GitHub Pages only serves static files, so all Python runs in Actions. The site is plain
HTML and JavaScript and works on any device.

## Quick start (local)

```bash
pixi install -e dev
pixi run -e dev test
pixi run -e dev quality

pixi run build-site              # real data, cached in data/cache/
pixi run build-site --synthetic  # offline demo with random prices
pixi run -e dev serve            # open http://localhost:8000
```

Opening `site/index.html` directly from disk will not load the data; use the local server.

## Checking the reports

`pixi run docs-regen` rebuilds each rebuildable report in `research/` into a temp
directory and compares it with the committed file. It is local only (CI has no data
cache), read-only, and never touches the ledger. One line per report: **MATCH** means
identical, **DIFF** means different (a short diff is shown), **SKIP** means it is not
rebuilt (one-time or ledger-writing report, or a cache is missing; the reason is
printed), **ERROR** means the rebuild failed or a report is not listed. A DIFF means
the committed report no longer matches the code plus the current cache (data
revisions included). Exit code is 1 on any DIFF or ERROR.

## Publish to GitHub Pages

1. Create an empty repository on GitHub (the repo name becomes the URL path).
2. Push this project:
   ```bash
   git remote add origin https://github.com/<username>/<repo>.git
   git push -u origin main
   ```
3. In the repo, go to **Settings → Pages** and set **Source** to **GitHub Actions**.
4. Go to **Actions → Build and deploy dashboard → Run workflow**.
5. When it finishes, the dashboard is live at `https://<username>.github.io/<repo>/`.

After that it rebuilds on every push to `development` and every weekday at 22:30 UTC.

## Branches & CI

- `development` is the default/integration branch. Feature branches PR into `development`.
- Only `development` may PR into `main` (enforced by the CI **Branch Policy** job).
- CI (the `ci-framework` reusable workflow) runs on push and pull request to both `main`
  and `development`: lint, format, type-check, tests, and security checks via pixi.
- Pages deploys from `development` on every push to it and every weekday at 22:30 UTC.

## Project layout

```
config/criteria.yaml     Pass rules, periods, costs, benchmarks (locked: never edited during a research run)
config/strategies.yaml   Which strategies to run, with parameters
src/qrl/engine.py        Backtest engine: decide at close, trade next open, costs always on
src/qrl/metrics.py       CAGR, Sharpe, drawdown, turnover, exposure
src/qrl/periods.py       Research / validation / holdout split, holdout sealed by default
src/qrl/criteria.py      Loads criteria (with a hash) and evaluates pass/fail
src/qrl/checks.py        assert_causal(): catches strategies that peek at future data
src/qrl/strategies/      Strategy functions and the registry
scripts/build_site.py    Runs everything and writes the dashboard data
site/index.html          The dashboard
tests/                   Engine, strategy, and criteria tests
```

## The rules this project enforces

**Timing.** A strategy's weights for day t may use only data through day t's close.
The engine executes them at day t+1's open. A test perturbs targets and verifies no
earlier return changes.

**Costs.** Every unit of turnover is charged `bps_per_unit_turnover` from the criteria file.

**Criteria first.** `config/criteria.yaml` is written before testing. The dashboard shows
its hash, so edits are visible.

**Sealed holdout.** Code refuses to slice the holdout period unless explicitly unsealed.
Fixed baselines (like the benchmarks and the core trend rule) may show it, since
nothing was tuned on it. Searched strategies must not.

**No look-ahead.** Every registered strategy is tested with `assert_causal`, which
replaces the future with a crash and a boom and checks that past weights stay identical.

## Adding a strategy

1. Write a function in `src/qrl/strategies/` that takes `close` plus parameters and
   returns target weights (NaN during warm-up, long-only, rows sum to at most 1).
2. Register it in `src/qrl/strategies/__init__.py`.
3. Add example parameters in `tests/test_strategies.py` and run `pytest`.
4. Add it to `config/strategies.yaml`.

## Known limitations

- Weights are rebalanced to target daily and cash earns 0%.
- Yahoo Finance sometimes rate-limits GitHub's servers. If a scheduled build fails,
  rerun it; the last good dashboard stays online.
- GitHub disables scheduled workflows after 60 days without repository activity.
- A GitHub Pages site is public even if the repository is private. Never publish
  account balances, positions, or API keys to it. Broker keys belong in GitHub Secrets.
- Individual-stock baskets need point-in-time index membership to avoid survivorship
  bias. Free data does not provide this.

## Roadmap

Status as of 2026-12-14. `PLAN.md` has the full record.

- **Done:** Phase 1 (data, engine, criteria, sealing, core trend baseline, dashboard);
  Phase 2 milestones 2.0-2.5 (strategy templates, ledger of every test, search loop on
  the research period, validation); Phase 3.1 (risk sizing); the daily part of 3.2
  (health checks); Phase 4 milestones 1-5 (EDGAR factor sleeve).
- **Result so far:** no sleeve has passed validation. Runs 1-3, 6 and 7 accepted 0
  candidates. The macro overlay passed research but failed validation and the
  one-time 2023+ holdout (track closed; the holdout is now spent). The RSP sleeve
  (run 7) passed research but failed validation.
- **Blocked:** 2.6, 2.7, the rest of 3.2 (monthly, quarterly, kill-rule review) and 3.4
  (execution) wait until a sleeve passes validation.
- **Skipped:** 3.3 (news layer), by the owner.
- **Paper track:** started 2026-10-02. Reviews at 3, 6 and 12 months
  (`config/paper.yaml`); the 3-month review is due about 2027-01-02.
- **Since October:** withdrawal rules, staged entry and the dashboard (#79-#81); the
  income explorer (#83, #84) and history scenarios (#87-#90); the IB paper
  rebalancer (paper only) with its weekday evening schedule (#102, #107, #108; a
  scheduled run was verified 2026-12-04); a weekday paper-track report refresh
  (#112); IB fills recorded in the broker journal (#114).
- **Open:** reconciling positions from fills is not started; fractional shares wait on
  hb-market-connector #182; live trading needs a PLAN amendment. The RSP sleeve's
  written-spec review was completed 2026-10-15 (`docs/methodology/rsp-sleeve.md`).
