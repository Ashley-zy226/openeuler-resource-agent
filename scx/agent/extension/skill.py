"""eBPF-hook-driven cgroup v2 throttling Skill with anti-oscillation and starvation guards."""

from dataclasses import dataclass


@dataclass(frozen=True)
class CgroupRules:
    group: str = "eulerscope-bg"
    busy_cpu: float = 0.75
    quiet_cpu: float = 0.35
    min_wakeups: int = 100
    min_lat_samples: int = 50
    lat_p99_high_us: int = 2000
    min_bg_usage_usec: int = 250_000
    throttle_weight: int = 25
    throttle_max: str = "60000 100000"
    default_weight: int = 100
    default_max: str = "max 100000"
    confirm_windows: int = 2
    bad_windows: int = 2
    min_residency_ms: int = 3000
    cooldown_ms: int = 3000


@dataclass(frozen=True)
class CgroupDecision:
    group: str
    scene: str
    action: str
    reason: str
    target_weight: int | None
    target_max: str | None
    confirmed_windows: int
    usable_p99_us: float | None
    ebpf_samples: int
    bg_usage_pct: float


class CgroupThrottleSkill:
    """Separate behavioral wakeup/CPU presence from eBPF latency feedback to prevent oscillation."""

    def __init__(self, rules: CgroupRules = CgroupRules()):
        self.rules = rules
        self._state = None
        self._since_ms = 0
        self._cool_until_ms = 0
        self._confirm = 0
        self._clear = 0
        self._starve = 0
        self._missing = 0
        self._last_ts = None

    def note_cooldown(self, ts_ms: int):
        self._cool_until_ms = ts_ms + self.rules.cooldown_ms
        self._reset_counters()

    def _reset_counters(self):
        self._confirm = 0
        self._clear = 0
        self._starve = 0
        self._missing = 0

    def __call__(self, sample: dict) -> CgroupDecision:
        r = self.rules
        ts = sample["ts_ms"]
        if self._last_ts is not None and ts - self._last_ts > 1500:
            self._reset_counters()
        self._last_ts = ts

        cg = sample.get("cgroup_stats") or {}
        hook = cg.get("ebpf_hook") or {}
        weight = cg.get("cpu_weight")
        quota = cg.get("cpu_max")
        throttled = (weight, quota) != (r.default_weight, r.default_max)
        if throttled != self._state:
            self._state = throttled
            self._since_ms = ts
            self._reset_counters()

        usage_pct = round(100.0 * cg.get("usage_usec_delta", 0) / max(sample["window_ms"] * 1000, 1), 2)
        samples = int(hook.get("runq_lat_samples") or 0)
        attached = hook.get("attached") is True
        raw_p99 = hook.get("runq_lat_p99_us")
        usable_p99 = float(raw_p99) if (attached and samples >= r.min_lat_samples and raw_p99 is not None) else None
        cpu = sample["workload_features"]["cpu_util"]
        wakeups = int(hook.get("wakeup_events") or 0)

        if wakeups >= r.min_wakeups and cpu >= r.busy_cpu:
            scene = "mixed_contention"
        elif cpu >= r.busy_cpu:
            scene = "bg_compute"
        elif cpu <= r.quiet_cpu and wakeups < r.min_wakeups // 2:
            scene = "idle"
        else:
            scene = "light_interactive"

        if cg.get("group") != r.group:
            return CgroupDecision(r.group, "unknown", "abstain", "group_mismatch", None, None, 0, None, 0, 0.0)

        if not throttled:
            if ts < self._cool_until_ms:
                self._confirm = 0
                return CgroupDecision(r.group, scene, "hold", "cooldown", None, None, 0, usable_p99, samples, usage_pct)
            if not attached:
                self._confirm = 0
                return CgroupDecision(r.group, scene, "abstain", "ebpf_hook_detached", None, None, 0, None, samples, usage_pct)
            if usable_p99 is None:
                self._confirm = 0
                return CgroupDecision(r.group, scene, "abstain", "insufficient_ebpf_samples", None, None, 0, None, samples, usage_pct)
            if scene != "mixed_contention":
                self._confirm = 0
                return CgroupDecision(r.group, scene, "hold", "low_contention", None, None, 0, usable_p99, samples, usage_pct)
            if usable_p99 <= r.lat_p99_high_us:
                self._confirm = 0
                return CgroupDecision(r.group, scene, "hold", "latency_within_target", None, None, 0, usable_p99, samples, usage_pct)

            self._confirm += 1
            if self._confirm < r.confirm_windows:
                return CgroupDecision(r.group, scene, "wait", "awaiting_confirmation", None, None, self._confirm, usable_p99, samples, usage_pct)
            if ts - self._since_ms < r.min_residency_ms and self._since_ms > 0 and self._cool_until_ms > 0:
                return CgroupDecision(r.group, scene, "wait", "minimum_residency", None, None, self._confirm, usable_p99, samples, usage_pct)
            return CgroupDecision(
                r.group,
                scene,
                "set",
                "ebpf_wakeup_contention",
                r.throttle_weight,
                r.throttle_max.replace(" ", ":"),
                self._confirm,
                usable_p99,
                samples,
                usage_pct,
            )

        # Throttled monitoring: never use lowered P99 alone to unthrottle (prevents self-oscillation).
        if not attached:
            self._missing += 1
            self._starve = self._clear = 0
            if self._missing >= r.bad_windows:
                return CgroupDecision(
                    r.group, scene, "reset", "ebpf_telemetry_lost", r.default_weight, "max", self._missing, None, samples, usage_pct
                )
            return CgroupDecision(r.group, scene, "hold", "incomplete_ebpf_window", None, None, self._missing, None, samples, usage_pct)

        if wakeups < r.min_wakeups // 2 or cpu <= r.quiet_cpu:
            self._missing = self._starve = 0
            self._clear += 1
            if self._clear >= r.confirm_windows and ts - self._since_ms >= r.min_residency_ms:
                return CgroupDecision(
                    r.group,
                    scene,
                    "reset",
                    "contention_cleared",
                    r.default_weight,
                    "max",
                    self._clear,
                    usable_p99,
                    samples,
                    usage_pct,
                )
            return CgroupDecision(r.group, scene, "wait", "observe_before_reset", None, None, self._clear, usable_p99, samples, usage_pct)

        if usable_p99 is None:
            self._missing += 1
            self._starve = self._clear = 0
            if self._missing >= r.bad_windows:
                return CgroupDecision(
                    r.group, scene, "reset", "ebpf_telemetry_lost", r.default_weight, "max", self._missing, None, samples, usage_pct
                )
            return CgroupDecision(r.group, scene, "hold", "incomplete_ebpf_window", None, None, self._missing, None, samples, usage_pct)

        self._missing = self._clear = 0
        if cg["usage_usec_delta"] < r.min_bg_usage_usec:
            self._starve += 1
            if self._starve >= r.bad_windows:
                return CgroupDecision(
                    r.group,
                    scene,
                    "reset",
                    "background_starvation_guard",
                    r.default_weight,
                    "max",
                    self._starve,
                    usable_p99,
                    samples,
                    usage_pct,
                )
            return CgroupDecision(r.group, scene, "hold", "starvation_watch", None, None, self._starve, usable_p99, samples, usage_pct)

        self._starve = 0
        return CgroupDecision(r.group, scene, "hold", "throttled_healthy", None, None, 0, usable_p99, samples, usage_pct)
