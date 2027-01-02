"""The shipped systemd units for the morning fill sync: weekdays 09:00 Chicago,
replayed if missed (read-only, idempotent), running the broker fill-sync task."""

from __future__ import annotations

import configparser
from pathlib import Path

UNITS = Path(__file__).resolve().parents[1] / "deploy" / "systemd"


def _read(name: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]  # keep key case
    parser.read(UNITS / name)
    return parser


def test_timer_fires_weekday_mornings_at_9_chicago_and_persists():
    parsed = _read("qrl-fill-sync.timer")
    timer = parsed["Timer"]
    assert timer["OnCalendar"] == "Mon..Fri *-*-* 09:00:00 America/Chicago"
    assert timer["Persistent"] == "true"
    assert timer["Unit"] == "qrl-fill-sync.service"
    assert parsed["Install"]["WantedBy"] == "timers.target"


def test_service_runs_the_broker_fill_sync_once():
    service = _read("qrl-fill-sync.service")["Service"]
    assert service["Type"] == "oneshot"
    assert service["TimeoutStartSec"] == "20min"
    assert service["ExecStart"].endswith("pixi run -e broker fill-sync")
    assert "rebalance" not in service["ExecStart"]


def test_fill_sync_and_rebalance_share_the_ib_lock():
    for name in ("qrl-fill-sync.service", "qrl-rebalance.service"):
        exec_start = _read(name)["Service"]["ExecStart"]
        assert exec_start.startswith("/usr/bin/flock -w 600 %t/qrl-ib.lock ")
        assert "pixi run -e broker" in exec_start
