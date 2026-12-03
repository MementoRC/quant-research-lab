"""The shipped systemd units for the paper-track report refresh: weekdays 18:30
Chicago, replayed if missed, running the default environment."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

UNITS = Path(__file__).resolve().parents[1] / "deploy" / "systemd"


def _read(name: str, section: str) -> dict[str, list[str]]:
    """Every value of every directive in one section, in file order.

    Keeps repeated directives (systemd honours all of them), so a duplicate
    OnCalendar or ExecStart cannot hide behind the last one.
    """
    out: dict[str, list[str]] = defaultdict(list)
    current = None
    for raw in (UNITS / name).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
        elif current == section and "=" in line:
            key, _, value = line.partition("=")
            out[key.strip()].append(value.strip())
    return dict(out)


def test_timer_fires_weekdays_at_1830_chicago_and_replays_if_missed():
    timer = _read("qrl-paper-track.timer", "Timer")
    assert timer["OnCalendar"] == ["Mon..Fri 18:30 America/Chicago"]
    assert timer["Persistent"] == ["true"]
    assert timer["Unit"] == ["qrl-paper-track.service"]


def test_service_runs_paper_track_in_default_env_once():
    service = _read("qrl-paper-track.service", "Service")
    assert service["Type"] == ["oneshot"]
    assert len(service["ExecStart"]) == 1
    assert service["ExecStart"][0].endswith("pixi run paper-track")
    assert "-e " not in service["ExecStart"][0]


def test_service_is_ordered_after_the_rebalance():
    unit = _read("qrl-paper-track.service", "Unit")
    assert "qrl-rebalance.service" in " ".join(unit["After"]).split()
