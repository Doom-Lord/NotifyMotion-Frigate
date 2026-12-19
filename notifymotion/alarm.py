# SPDX-License-Identifier: GPL-3.0-or-later
"""Whether a trigger plays (armed, muted, one at a time) and the once / twice / loop schedule. Pure. (From the Mac app.)"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

LOOP_GAP = 1.0


def next_play(mode: str, elapsed: float, plays: int, max_duration: float) -> float | None:
    """After play number `plays` ended: the gap before the next one, or None = done."""
    if mode == "twice":
        return LOOP_GAP if plays < 2 else None
    if mode == "loop":
        return LOOP_GAP if elapsed + LOOP_GAP < max_duration else None
    return None


@dataclass
class Snooze:
    until: datetime | None = None
    until_rearmed: bool = False

    def is_active(self, now: datetime) -> bool:
        return self.until_rearmed or (self.until is not None and now < self.until)


def decide(zone_id: str, armed: bool, snooze: Snooze, now: datetime, playing: set[str],
           one_alarm_at_a_time: bool) -> str:
    if not armed:
        return "disarmed"
    if snooze.is_active(now):
        return "muted"
    if zone_id in playing:
        return "already playing"
    if one_alarm_at_a_time and playing:
        return "another zone is playing"
    return "play"


