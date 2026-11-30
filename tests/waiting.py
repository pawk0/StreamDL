"""Polling helpers that let tests wait for a state instead of sleeping a fixed time."""

import threading
import time
from typing import override

DEFAULT_TIMEOUT = 5.0


def wait_until(predicate, timeout: float = DEFAULT_TIMEOUT, message: str = "Condition was not reached") -> None:
    """Poll ``predicate`` until it is truthy; fail the test if ``timeout`` passes first."""
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"{message} within {timeout}s"
        time.sleep(0.01)


class PassCountingEvent(threading.Event):
    """Dispatcher wake event that counts ``wait()`` calls.

    The dispatcher waits once at the top of every pass, so each new wait marks the end of
    the previous pass. ``isolated_env`` installs this on the test's manager.
    """

    def __init__(self) -> None:
        super().__init__()
        self.waits = 0

    @override
    def wait(self, timeout: float | None = None) -> bool:
        self.waits += 1
        return super().wait(timeout)


def run_dispatch_pass(manager, timeout: float = DEFAULT_TIMEOUT) -> None:
    """Wake the dispatcher and block until a full pass that began after this call has ended.

    Afterwards the dispatcher has seen every settings change and freed slot made before the
    call, so a task that is still queued will stay queued. Use it before asserting that
    something did *not* start.
    """
    wake = manager._wake
    assert isinstance(wake, PassCountingEvent), "manager was not created by isolated_env"
    # The pass running now may have read stale settings; the one after it cannot have.
    target = wake.waits + 2
    deadline = time.monotonic() + timeout
    while wake.waits < target:
        assert time.monotonic() < deadline, f"Dispatcher did not complete a pass within {timeout}s"
        wake.set()
        time.sleep(0.002)
