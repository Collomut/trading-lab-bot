"""Persistent rolling breakers for the V1 capital-preservation paper profile."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
MAX_DAY_LOSS = .025
MAX_PEAK_LOSS = .05       # Preserve V1's existing tighter peak limit.


@dataclass
class CapitalGuard:
    """Serializable fail-closed guards and a durable request to flatten paper positions."""

    observations: deque = field(default_factory=deque)
    peak: float = 0.0
    cooldown_until: int = 0
    daily_until: int = 0
    losses: int = 0
    peak_locked: bool = False
    flatten_pending: bool = False

    def observe(self, when: int, equity: float) -> None:
        if (type(when) is not int or when < 0 or not math.isfinite(equity) or equity <= 0
                or (self.observations and when <= self.observations[-1][0])):
            raise ValueError("Risk observations must be chronological, positive marked equity")
        while self.observations and when - self.observations[0][0] > DAY_MS:
            self.observations.popleft()
        self.observations.append((when, equity))
        self.peak = max(self.peak, equity)
        day_peak = max(value for _, value in self.observations)
        if 1 - equity / day_peak + 1e-12 >= MAX_DAY_LOSS and when >= self.daily_until:
            self.daily_until = when + DAY_MS
            self.flatten_pending = True
        if not self.peak_locked and 1 - equity / self.peak + 1e-12 >= MAX_PEAK_LOSS:
            self.peak_locked = True
            self.flatten_pending = True

    def closed_trade(self, when: int, net_pnl: float) -> None:
        if type(when) is not int or when < 0 or not math.isfinite(net_pnl):
            raise ValueError("Invalid realized trade outcome")
        self.losses = self.losses + 1 if net_pnl < 0 else 0
        if self.losses >= 3:
            self.cooldown_until = max(self.cooldown_until, when + 4 * HOUR_MS)
            self.losses = 0

    def allows_entry(self, when: int) -> bool:
        return (bool(self.observations) and self.observations[-1][0] <= when
                and when - self.observations[-1][0] <= HOUR_MS and not self.flatten_pending
                and not self.peak_locked and when >= max(self.daily_until, self.cooldown_until))

    def save(self, store) -> None:
        store.write_state("capital_preservation_guard_v1", {
            "observations": list(self.observations), "peak": self.peak,
            "cooldown_until": self.cooldown_until, "daily_until": self.daily_until,
            "losses": self.losses, "peak_locked": self.peak_locked,
            "flatten_pending": self.flatten_pending,
        })

    @classmethod
    def load(cls, store) -> CapitalGuard:
        data = store.read_state("capital_preservation_guard_v1")
        if data is None:
            return cls()
        peak = data["peak"]
        observations = data["observations"]
        if type(peak) not in (int, float) or not math.isfinite(peak) or peak < 0:
            raise ValueError("Invalid persisted peak")
        previous = -1
        for when, equity in observations:
            if type(when) is not int or when <= previous or not 0 < equity <= peak or not math.isfinite(equity):
                raise ValueError("Invalid persisted equity observation")
            previous = when
        for key in ("cooldown_until", "daily_until", "losses"):
            if type(data[key]) is not int or data[key] < 0:
                raise ValueError("Invalid persisted cooldown")
        if data["losses"] > 2 or any(type(data[key]) is not bool for key in ("peak_locked", "flatten_pending")):
            raise ValueError("Invalid persisted breaker state")
        return cls(deque(tuple(row) for row in observations), peak, data["cooldown_until"],
                   data["daily_until"], data["losses"], data["peak_locked"], data["flatten_pending"])
