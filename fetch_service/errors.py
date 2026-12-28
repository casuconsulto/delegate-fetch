"""failure taxonomy, adopted from pond via the delegate job pattern.

pond/delegate classes: environment / ordinary / terminal. fetch
names them for what they mean here:

- ``wall`` (pond environment): this instance cannot fetch this
  source right now — datacenter ip blocked, bot wall, rate wall,
  missing local tool. the job itself is fine. re-delegate to
  another instance without consuming an attempt, trip the
  per-instance-per-source circuit breaker, exclude that instance
  for this job.
- ``permanent`` (pond terminal): no instance will fix this —
  private/removed content, no captions, bad url, unknown kind,
  schema violation. fail immediately with the reason.
- ``transient`` (pond ordinary): worth another attempt — network
  blip, 5xx, timeout. consumes an attempt up to the cap.

kind adapters classify source errors into these shared classes;
core only routes on the class, never on source vocabulary.
"""

from __future__ import annotations

WALL = "wall"
PERMANENT = "permanent"
TRANSIENT = "transient"
FAILURE_CLASSES = (WALL, PERMANENT, TRANSIENT)

# pond/delegate names, for consumers that already speak them
POND_NAMES = {WALL: "environment", TRANSIENT: "ordinary",
              PERMANENT: "terminal"}


class FetchError(Exception):
    """a classified fetch failure. reason is plain and user-facing."""

    def __init__(self, failure_class: str, reason: str):
        if failure_class not in FAILURE_CLASSES:
            raise ValueError(f"bad failure class: {failure_class}")
        super().__init__(reason)
        self.failure_class = failure_class
        self.reason = str(reason)[:1000]

    def view(self) -> dict:
        return {"failure_class": self.failure_class,
                "pond_class": POND_NAMES[self.failure_class],
                "error": self.reason}


def wall(reason):
    return FetchError(WALL, reason)


def permanent(reason):
    return FetchError(PERMANENT, reason)


def transient(reason):
    return FetchError(TRANSIENT, reason)
