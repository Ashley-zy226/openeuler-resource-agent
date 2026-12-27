"""200 ms windows. Attribute completed wakes once, by switch-in time."""

from math import isfinite

from .agent_v2 import Controller

PERIOD = 5_000_000
WIDTH = 40 * PERIOD


def observe(events, start, i, buf):
    end = start + i * WIDTH
    left = end - WIDTH
    waits = []
    crossed = 0
    prev = 0
    for a, b in events:
        if not prev <= a <= b:
            raise ValueError("invalid probe order")
        prev = b
        if left < b <= end:
            waits.append(b - a)
            crossed += a < left
    hi = i * 40
    done = hi
    while done:
        x = buf[done - 1]
        if x and start + (done - 1) * PERIOD + x <= end:
            break
        done -= 1
    seen = list(buf[hi - 40 : done]) if done > hi - 40 else []
    if any(x <= 0 for x in seen):
        raise ValueError("non-contiguous completions")
    # done is the cumulative prefix length, including earlier windows.
    # Late completions are evidence only, never counted as fresh releases.
    late = []
    for k in range(min(done, hi - 40) - 1, -1, -1):
        if start + k * PERIOD + buf[k] <= left:
            break
        late.append(buf[k])
    return (
        waits,
        seen,
        dict(
            completed=done,
            pending=hi - done,
            late_completions=list(reversed(late)),
            oldest_ns=(hi - done) * PERIOD,
            crossed=crossed,
            confirmed_misses=sum(x > PERIOD for x in seen),
        ),
    )


class Backlog(Controller):
    def reset(self, cooldown):
        super().reset(cooldown)
        self.partial = 0

    def step(self, busy, waits, latency):
        if (
            not isfinite(busy)
            or not 0 <= busy <= 2.5
            or any(not isfinite(x) or x < 0 for x in waits + latency)
        ):
            self.reset(5)
            return "invalid"
        if len(waits) >= 20 and len(latency) >= 38:
            self.partial = 0
            return super().step(busy, waits, latency)
        # Require actual probe activity and completed misses, never infer
        # overload from a silent probe or a pending request alone.
        if (
            not waits
            or busy < 1.35
            or len(latency) < 20
            or sum(x > PERIOD for x in latency) < 5
        ):
            self.reset(5)
            return "missing"
        if self.active:
            self.partial += 1
            if self.partial > 2:
                self.reset(5)
                return "coverage_timeout"
            self.low = self.bad = 0
            self.history.clear()
            return "backlog_hold"
        reason = super().step(busy, waits, latency, degraded=True)
        return {"hold": "backlog_high", "protect": "backlog_protect"}.get(
            reason, reason
        )
