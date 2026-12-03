"""The shipped systemd units for the paper-track report refresh: weekdays 18:30
Chicago, replayed if missed, running the default environment."""

from __future__ import annotations

import configparser
from pathlib import Path

UNITS = Path(__file__).resolve().parents[1] / "deploy" / "systemd"


def _read(name: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]  # keep key case
    parser.read(UNITS / name)
    return parser


def test_timer_fires_weekdays_at_1830_chicago_and_replays_if_missed():
    timer = _read("qrl-paper-track.timer")["Timer"]
    assert timer["OnCalendar"] == "Mon..Fri 18:30 America/Chicago"
    assert timer["Persistent"] == "true"
    assert timer["Unit"] == "qrl-paper-track.service"


def test_service_runs_paper_track_in_default_env_once():
    service = _read("qrl-paper-track.service")["Service"]
    assert service["Type"] == "oneshot"
    assert service["ExecStart"].endswith("pixi run paper-track")
    assert "-e " not in service["ExecStart"]
