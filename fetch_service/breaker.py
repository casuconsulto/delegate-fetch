"""per-instance-per-source circuit breaker, pond pattern.

a wall failure increments the streak for (instance, source); at
the threshold the breaker opens for a pause that doubles per
opening up to a cap, then exactly one half-open probe is allowed
through. success resets everything. wall also excludes the
instance for the job that hit it, immediately, regardless of
threshold — exclusion is per-job, the breaker is per-source
memory across jobs.

defaults follow delegate's job pattern (5 / 30m / 4h) with a
lower wall threshold: a wall is a strong signal, not a blip.
"""

from __future__ import annotations

import time


class Breaker:
    def __init__(self, store, *, threshold=3, pause_secs=1800,
                 pause_cap_secs=14400, clock=time.time):
        self.store = store
        self.threshold = threshold
        self.pause_secs = pause_secs
        self.pause_cap_secs = pause_cap_secs
        self.clock = clock

    def _key(self, instance, source):
        return f"{instance}|{source}"

    def _state(self, instance, source):
        return self.store.get_breaker(self._key(instance, source)) or {
            "streak": 0, "pause_until": 0,
            "pause_secs": self.pause_secs, "probing": False}

    def view(self, instance, source):
        state = self._state(instance, source)
        now = self.clock()
        if state["pause_until"] > now:
            name = "walled"
        elif state["streak"] >= self.threshold:
            name = "probe"
        elif state["streak"] > 0:
            name = "suspect"
        else:
            name = "healthy"
        return {"instance": instance, "source": source, "state": name,
                "streak": state["streak"],
                "pause_until": state["pause_until"] or None}

    def allows(self, instance, source) -> bool:
        state = self._state(instance, source)
        if state["pause_until"] > self.clock():
            return False
        if state["streak"] >= self.threshold and state["probing"]:
            return False  # exactly one half-open probe
        return True

    def claim_probe(self, instance, source):
        state = self._state(instance, source)
        if state["streak"] >= self.threshold:
            state["probing"] = True
            self.store.put_breaker(self._key(instance, source), state)

    def record_wall(self, instance, source):
        state = self._state(instance, source)
        state["streak"] += 1
        state["probing"] = False
        if state["streak"] >= self.threshold:
            state["pause_until"] = self.clock() + state["pause_secs"]
            state["pause_secs"] = min(state["pause_secs"] * 2,
                                      self.pause_cap_secs)
        self.store.put_breaker(self._key(instance, source), state)
        return self.view(instance, source)

    def record_success(self, instance, source):
        self.store.put_breaker(self._key(instance, source), {
            "streak": 0, "pause_until": 0,
            "pause_secs": self.pause_secs, "probing": False})

    def record_other(self, instance, source):
        """permanent/transient: release a probe slot, keep streak."""
        state = self._state(instance, source)
        if state["probing"]:
            state["probing"] = False
            self.store.put_breaker(self._key(instance, source), state)

    def all_views(self):
        out = []
        for key in self.store.breaker_keys():
            instance, _, source = key.partition("|")
            out.append(self.view(instance, source))
        return out
