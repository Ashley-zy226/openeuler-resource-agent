"""Consecutive evidence is scoped to one uninterrupted policy and workload."""


class WindowGuard:
    def __init__(self, objectives):
        self.rules = objectives
        self.seen = set()
        self.last_ms = self.since = self.context = None
        self.reset()

    def reset(self):
        self.candidate = None
        self.count = 0
        self.emitted = False

    def observe(self, sample, scene):
        now, window, uid = sample["ts_ms"], sample["window_ms"], sample["sample_id"]
        context = sample["active_policy"], scene, window
        if uid in self.seen or (self.last_ms is not None and now <= self.last_ms):
            self.reset()
            self.context = None
            return "out_of_order_or_duplicate"
        self.seen.add(uid)
        # Allow jitter but do not count a burst or a missed window as consecutive.
        gap = self.last_ms is not None and not window <= 2 * (now - self.last_ms) <= 3 * window
        if gap or self.context != context:
            self.reset()
            self.since = now
        self.context, self.last_ms = context, now
        return None

    def confirm(self, candidate, reason):
        if candidate != self.candidate:
            self.reset()
            self.candidate = candidate
        self.count += 1
        if self.count < self.rules.confirm_windows:
            return None, "awaiting_confirmation"
        if self.last_ms - self.since < self.rules.min_residency_ms:
            return None, "minimum_residency"
        if self.emitted:
            return None, "already_recommended"
        self.emitted = True
        return candidate, reason
