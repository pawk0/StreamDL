"""Request pacing and HTTP 429 cooldowns, shared by every download that requests a host.

Hosts that rate-limit by IP address (anti-bot services such as DDoS-Guard) count the requests
of every download from this machine together. Each download backing off on its own keeps the
block alive: its retries land while the others are still being refused. So the state here is
kept per host and shared by all workers and size probes. A 429 starts one cooldown for the
host; every request to it then waits until the cooldown ends.

A request can also name a group (the engine uses the task's provider). A 429 then holds the
group as well, until the host's cooldown has ended plus GROUP_HOLD_MARGIN_SECONDS, so optional
work for that group, such as size lookups for queued tasks, can stay out of the way while the
host is sensitive. The module knows nothing about providers: callers choose the delay and group.
"""

import email.utils
import logging
import math
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger("video_dl.ratelimit")

# Key in a YoutubeDL's params under which its RequestGate is stored (see server/patches/__init__.py).
REQUEST_GATE_PARAM = "streamdl_request_gate"

# Cooldown after a 429 without Retry-After: doubled for each 429 in a row, up to the maximum.
# Anti-bot blocks commonly last minutes, and requests sent during one can extend it.
COOLDOWN_BASE_SECONDS = 60.0
MAX_COOLDOWN_SECONDS = 600.0
# How long a group stays held after its host's cooldown ends: the resuming download's own
# requests reach the host first, instead of together with every deferred lookup.
GROUP_HOLD_MARGIN_SECONDS = 60.0
# How often a waiting request checks whether its task was cancelled or paused.
WAIT_POLL_SECONDS = 0.5

HTTP_TOO_MANY_REQUESTS = 429


def parse_retry_after(value: str | None, now: float | None = None) -> float | None:
    """Seconds a Retry-After header asks to wait (delta-seconds or an HTTP date), or None."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        return None
    return max(when.timestamp() - (time.time() if now is None else now), 0.0)


def request_host(url: str) -> str | None:
    """The host (and port, when given) a request goes to, lowercased; None when there is none."""
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not host:
        return None
    return f"{host}:{port}" if port else host


@dataclass
class _HostState:
    # Monotonic time the next paced request may start.
    next_request: float = 0.0
    cooldown_until: float = 0.0
    # 429s in a row, each one after the previous cooldown ended; reset by any other response
    # to a request sent after the cooldown.
    strikes: int = 0


class HostThrottle:
    """Per-host pacing and cooldowns. Thread-safe; nothing sleeps while holding the lock."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._hosts: dict[str, _HostState] = {}
        # Monotonic time until which each group is held (see the module docstring).
        self._group_holds: dict[str, float] = {}

    def _state(self, host: str) -> _HostState:
        return self._hosts.setdefault(host, _HostState())

    def wait_turn(
        self,
        host: str,
        delay: float,
        check: Callable[[], None],
        on_cooldown: Callable[[float | None], None] | None = None,
    ) -> None:
        """Block until a request to `host` may start, then claim the slot.

        Waits out the host's cooldown, then until `delay` seconds have passed since the last
        paced request to it. `check` runs before every sleep and stops the wait by raising.
        `on_cooldown` is told the seconds left while a cooldown holds the request, and None
        once it may go ahead.
        """
        held = False
        while True:
            check()
            with self._lock:
                state = self._state(host)
                now = self._clock()
                cooling = now < state.cooldown_until
                if cooling:
                    remaining = state.cooldown_until - now
                elif delay > 0 and now < state.next_request:
                    remaining = state.next_request - now
                else:
                    if delay > 0:
                        state.next_request = now + delay
                    break
            if cooling and on_cooldown is not None:
                held = True
                on_cooldown(remaining)
            self._sleep(min(remaining, WAIT_POLL_SECONDS))
        if held and on_cooldown is not None:
            on_cooldown(None)

    def rate_limited(self, host: str, retry_after: float | None, group: str | None = None) -> float | None:
        """Record a 429 from `host`; the length of the cooldown it starts, or None if one runs.

        A 429 that arrives during a cooldown was sent before it began (another download's
        request, or one sent at the same moment), so it neither restarts nor lengthens it.
        Either way `group`, when given, is held until the cooldown ends plus the margin.
        """
        with self._lock:
            state = self._state(host)
            now = self._clock()
            wait = None
            if now >= state.cooldown_until:
                state.strikes += 1
                doubling = COOLDOWN_BASE_SECONDS * 2 ** min(state.strikes - 1, 16)
                wait = max(0.0, min(doubling if retry_after is None else retry_after, MAX_COOLDOWN_SECONDS))
                state.cooldown_until = now + wait
            if group is not None:
                hold = state.cooldown_until + GROUP_HOLD_MARGIN_SECONDS
                self._group_holds[group] = max(self._group_holds.get(group, 0.0), hold)
            return wait

    def now(self) -> float:
        """The current time on the throttle's clock, as `succeeded` takes it."""
        return self._clock()

    def succeeded(self, host: str, sent_at: float | None = None) -> None:
        """Record a response other than 429: the next 429 starts over at the base cooldown.

        Only one to a request sent (`sent_at`, by default now) after the last cooldown ended
        shows that the host accepts requests again. One sent earlier was already on its way
        when the cooldown began, however late its response arrives, and changes nothing.
        """
        with self._lock:
            state = self._state(host)
            if (self._clock() if sent_at is None else sent_at) >= state.cooldown_until:
                state.strikes = 0

    def cooldown_remaining(self, host: str) -> float:
        """Seconds until requests to `host` may resume; 0 when it is not cooling down."""
        with self._lock:
            state = self._hosts.get(host)
            return max(state.cooldown_until - self._clock(), 0.0) if state else 0.0


    def group_held(self, group: str) -> bool:
        """Whether a host `group` requested answered 429 recently (see rate_limited)."""
        with self._lock:
            until = self._group_holds.get(group)
            if until is None:
                return False
            if self._clock() < until:
                return True
            del self._group_holds[group]
            return False


HOST_THROTTLE = HostThrottle()


def group_held(group: str | None) -> bool:
    """Whether the shared throttle holds `group`: one of its hosts answered 429 recently."""
    return group is not None and HOST_THROTTLE.group_held(group)


class RequestGate:
    """One task's requests through the shared throttle; stored in its yt-dlp params.

    `check` raises to stop a wait (a cancelled or paused task). `on_cooldown` shows the wait:
    it gets the seconds left from the moment a 429 is recorded, while the client may still be
    sleeping before its retry, and None once the task's next request may go ahead.
    A 429 also holds `group`, when given (see HostThrottle.group_held).
    """

    def __init__(
        self,
        label: str,
        delay: float,
        check: Callable[[], None],
        on_cooldown: Callable[[float | None], None] | None = None,
        throttle: HostThrottle | None = None,
        group: str | None = None,
    ) -> None:
        self.label = label
        self.group = group
        self.delay = max(delay, 0.0)
        self.check = check
        self.on_cooldown = on_cooldown
        self.throttle = throttle or HOST_THROTTLE
        # Whether on_cooldown was last told of a wait, so it is told once when the wait ends.
        self._showing = False
        self._show_lock = threading.Lock()

    def _show(self, remaining: float | None) -> None:
        """Pass a cooldown reading to on_cooldown; an end only when a wait was shown."""
        if self.on_cooldown is None:
            return
        # Held while calling, so fragment threads' readings cannot land out of order.
        with self._show_lock:
            if remaining is None and not self._showing:
                return
            self._showing = remaining is not None
            self.on_cooldown(remaining)

    def before(self, url: str) -> float:
        """Wait until a request to `url` may be sent; the time it is sent, for `after`."""
        host = request_host(url)
        if host is not None:
            self.throttle.wait_turn(host, self.delay, self.check, self._show)
        # The cooldown a 429 showed can end before the retry comes: clear it either way.
        self._show(None)
        return self.throttle.now()

    def after(
        self, url: str, status: int, retry_after: str | None = None, response_url: str | None = None,
        sent_at: float | None = None,
    ) -> None:
        """Record the HTTP status the request for `url`, sent at `sent_at`, ended with.

        yt-dlp follows redirects inside one request, so `response_url` (where it ended) can be
        on another host. A 429 then holds both hosts: the one that refused, which other
        downloads may request directly, and the one asked, whose requests lead there again.
        """
        hosts = list(dict.fromkeys(
            host for host in (request_host(url), request_host(response_url or url)) if host is not None
        ))
        if status != HTTP_TOO_MANY_REQUESTS:
            for host in hosts:
                self.throttle.succeeded(host, sent_at)
            return
        seconds = parse_retry_after(retry_after)
        note = "" if retry_after else " (no Retry-After)"
        refused_by = hosts[-1] if hosts else None
        for host in hosts:
            wait = self.throttle.rate_limited(host, seconds, self.group)
            if wait is None:
                continue
            if host == refused_by:
                logger.warning(
                    "Task %s: %s answered HTTP 429; pausing every request to it for %ds%s.",
                    self.label, host, math.ceil(wait), note,
                )
            else:
                logger.warning(
                    "Task %s: %s redirected to %s, which answered HTTP 429; pausing every request to %s for %ds%s.",
                    self.label, host, refused_by, host, math.ceil(wait), note,
                )
        # Show the wait now: the client usually sleeps before retrying, and only that retry
        # would reach wait_turn and show it.
        remaining = max((self.throttle.cooldown_remaining(host) for host in hosts), default=0.0)
        if remaining > 0:
            self._show(remaining)
