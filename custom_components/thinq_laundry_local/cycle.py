"""Decides when a load is finished. No Home Assistant imports.

The dryer goes cooling, off for a moment, end for half a minute, off. So "end" counts whatever came just before it, but
only once per load. If the end was missed while there was no connection, it is worked out afterwards.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from .protocol import COOLING, END, ERROR, INITIAL, PAUSE, POWER_OFF, RESERVED, RUNNING, WRINKLE_CARE, Status

FINISHED, FAILED = "finished", "failed"

WORKING = {
    RUNNING, COOLING, "detecting", "detergent_amount", "prewash", "rinsing", "spinning", "drying", "frozen_prevent_running",
}
DONE = {END, WRINKLE_CARE}  # Wrinkle Care tumbles a dry load now and then until somebody takes it out
IDLE = {POWER_OFF, INITIAL, RESERVED, "frozen_prevent_initial"}
HELD = {PAUSE, "rinse_hold", "frozen_prevent_pause"}

BLIP = 60  # seconds the dryer may seem off before it says that it is done
EARLY = 180  # seconds before the expected end from which a missed end counts as finished
STALE = 12 * 3600  # seconds after which nobody wants to hear about it any more


@dataclass
class Cycle:
    """The load in the machine."""

    loaded: bool = False  # it has been working and hasn't said how that ended
    due: float | None = None  # when it should be done; None while paused
    gap: bool = False  # the connection was lost since it was last seen working
    idle_since: float | None = None
    failing: bool = False

    def lost(self) -> None:
        """The connection is gone, or Home Assistant was restarted."""
        self.gap = self.loaded

    def feed(self, status: Status, now: float) -> str | None:
        """Take in a status. Returns FINISHED or FAILED when that has just become true."""
        state = status.state
        if state == ERROR:
            news = None if self.failing else FAILED
            self.failing = True
            return news
        if state in WORKING:
            self.loaded, self.due, self.gap = True, now + status.remaining * 60, False
            self.idle_since, self.failing = None, False
        elif state in HELD:
            self.due, self.gap, self.idle_since, self.failing = None, False, None, False
        elif state in DONE:
            blip_over = self.idle_since is not None and now - self.idle_since > BLIP
            finished = self.loaded and not blip_over
            self._clear()
            return FINISHED if finished else None
        elif state in IDLE:
            self.failing = False
            if not self.loaded:
                return None
            if self.gap:
                finished = self.due is not None and -EARLY <= now - self.due <= STALE
                if finished:
                    self._clear()
                    return FINISHED
                self.gap = False
            if self.idle_since is None:
                self.idle_since = now
            elif now - self.idle_since > BLIP:  # somebody switched it off
                self._clear()
        return None

    def _clear(self) -> None:
        self.loaded, self.due, self.gap, self.idle_since, self.failing = False, None, False, None, False

    def as_dict(self) -> dict[str, Any]:
        """For storage."""
        return asdict(self)

    @classmethod
    def restore(cls, data: dict[str, Any]) -> Cycle:
        """From storage, after a restart."""
        cycle = cls(**{key: data[key] for key in cls.__dataclass_fields__ if key in data})
        cycle.lost()
        return cycle
