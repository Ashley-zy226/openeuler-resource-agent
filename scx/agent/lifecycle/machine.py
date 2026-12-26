"""Event-time supervisor for V3 decisions. Outputs are records, never kernel operations."""

from collections import deque
from dataclasses import dataclass
from statistics import median

from agent.switch_cost.model import POLICIES, Gate, check, ms
from agent.switch_cost.shadow import undo_load

DEFAULT = "default"


@dataclass(frozen=True)
class Limits:
    reevaluate_ms: int = 2000
    cooldown_ms: int = 5000
    soft_ms: int = 1500
    poll_ms: int = 500
    hard_ms: int = 5000
    bad_windows: int = 2
    reprice_pp: int = 2

    def __post_init__(self):
        check(
            all(ms(v) and v > 0 for v in vars(self).values()) and self.hard_ms > self.soft_ms,
            "Invalid limits",
        )


@dataclass(frozen=True)
class Request:
    id: str
    start: int
    previous: str
    target: str

    @property
    def action(self):
        return "restore" if self.target == DEFAULT else "load"


class Lifecycle:
    """One controller per trace. No clock reads or information about future trace segments."""

    def __init__(self, gate: Gate, name: str, limits=Limits()):
        self.gate = gate
        self.name = name
        self.limits = limits
        self.state = "observing"
        self.now = 0
        self.events = []
        self.seq = 0
        self.pending = None
        self.alarm_sample = None
        self.due = None
        self.active = DEFAULT
        self.owner = None
        self.loaded = None
        self.since = 0
        self.cool_until = 0
        self.last_sample = None
        self.seen = set()
        self.baseline = None
        self.history = deque(maxlen=3)
        self._reset_observation()
        self._clear_counts()

    def _reset_observation(self):
        self.start = None
        self.history.clear()
        self.deferred = None
        self.next_eval = 0
        self.last_raw = None

    def _clear_counts(self):
        self.missing = self.loss = self.ended = 0

    def _time(self, at):
        check(ms(at) and at >= self.now, "Out-of-order clock")
        self.now = at

    def _event(self, state, reason, action="hold", **fields):
        entry = {
            "trace": self.name,
            "ts_ms": self.now,
            "before": self.state,
            "state": state,
            "reason": reason,
            "action": action,
            "policy": self.active,
            "execution": False,
            "request_id": self.pending.id if self.pending else None,
            **fields,
        }
        self.events.append(entry)
        self.state = state
        return entry

    def _block(self, reason, **fields):
        self.due = None
        return self._event("blocked", reason, "alert", **fields)

    def _propose(self, target, reason, **fields):
        check(self.pending is None and self.state != "blocked", "Request still pending or blocked")
        check(
            (self.active == DEFAULT and target in POLICIES)
            or (self.active in POLICIES and target == DEFAULT and self.owner),
            "Unsafe direct transition",
        )
        self.seq += 1
        self.pending = Request(f"{self.name}-{self.seq:03d}", self.now, self.active, target)
        self.due = self.now + self.limits.soft_ms
        self._reset_observation()
        return self._event(
            "recovering" if target == DEFAULT else "recommended",
            reason,
            self.pending.action,
            target=target,
            **fields,
        )

    def tick(self, at):
        """The driver must deliver this deadline before a later observation."""
        check(self.pending and at == self.due, "Unexpected deadline")
        self._time(at)
        if at >= self.pending.start + self.limits.hard_ms:
            return self._block("unresolved_request")
        self.due = min(at + self.limits.poll_ms, self.pending.start + self.limits.hard_ms)
        return self._event(self.state, "check_original", "query", target=self.pending.target)

    def receipt(self, at, request_id, previous, active, *, ok, owner, elapsed_ms):
        """A matching verified snapshot is required. A stale query cannot settle another ticket."""
        self._time(at)
        request = self.pending
        if self.state == "blocked" or request is None or request_id != request.id:
            return self._event(self.state, "stale_result", received_id=request_id)
        if at >= request.start + self.limits.hard_ms:
            return self._block("unresolved_request")
        if not ok and request.action == "restore":
            return self._block("restore_failed")
        if (
            previous != request.previous
            or type(ok) is not bool
            or not ms(elapsed_ms)
            or elapsed_ms > at - request.start
            or active != (request.target if ok else DEFAULT)
            or owner != (request.id if active != DEFAULT else None)
        ):
            return self._block("unverified_result")
        self.active, self.owner = active, owner
        self._clear_counts()
        if active != DEFAULT:
            self.since = at
            self.loaded = (request.id, elapsed_ms)
            entry = self._event("active", "load_verified", "ack", elapsed_ms=elapsed_ms)
        else:
            if request.action == "restore":
                load_id, load_ms = self.loaded
                self.gate.costs.observe(previous, load_id, load_ms, request.id, elapsed_ms)
            self.loaded = self.baseline = None
            self.cool_until = at + self.limits.cooldown_ms
            entry = self._event(
                "cooldown",
                "default_verified" if ok else "load_failed_default",
                "ack",
                elapsed_ms=elapsed_ms,
                cool_until=self.cool_until,
            )
        self.pending = self.due = None
        alarm, self.alarm_sample = self.alarm_sample, None
        if alarm and active != DEFAULT:
            # A change of scheduler resets V3's context. Preserve a safety incident
            # observed during loading until we know which policy we own.
            return self._propose(DEFAULT, "safety_alarm", alarm_sample=alarm)
        return entry

    def _monitor(self, row, info, gap):
        guard = row["guard"]
        scene = row["recognition"]["candidate"]
        if guard["alarm"] or guard["recommendation"] == DEFAULT:
            return self._propose(DEFAULT, "safety_alarm", **info)
        if gap:
            self._clear_counts()
        if row["sample"]["ts_ms"] - 1000 < self.since:
            return self._event("active", "partial_window", **info)
        if not guard["valid_window"] or scene == "unknown":
            self.missing += 1
            self.loss = self.ended = 0
            if self.missing >= self.limits.bad_windows:
                return self._propose(DEFAULT, "telemetry_lost", **info)
            return self._event("monitoring", "incomplete_feedback", **info)
        self.missing = 0
        self.ended = self.ended + 1 if scene != "cpu" else 0
        if self.ended >= self.limits.bad_windows:
            return self._propose(DEFAULT, "workload_end" if scene == "idle" else "scene_change", **info)
        if self.ended or guard["block_changes"]:
            self.loss = 0
            return self._event("monitoring", "context_changed", **info)
        rate = info["throughput"]
        gain = 100 * (rate / self.baseline - 1)
        info.update(reference_mib_s=self.baseline, observed_change_pct=gain)
        self.loss = self.loss + 1 if gain < 0 else 0
        if (
            self.loss >= self.limits.bad_windows
            and self.now - self.since >= self.gate.rules.min_residency_ms
        ):
            return self._propose(DEFAULT, "performance_loss", **info)
        return self._event("monitoring", "loss_watch" if self.loss else "healthy", **info)

    def window(self, row, *, owner=None, delivery_ms=0):
        """Consume a V3 Engine.step result, not an unvalidated caller's proposed policy."""
        sample, dec, rec, guard = row["sample"], row["decision"], row["recognition"], row["guard"]
        uid, ts = sample["sample_id"], sample["ts_ms"]
        check(
            row["execution"] is False
            and row["engine"] == "v3"
            and sample["window_ms"] == 1000
            and uid
            and uid not in self.seen
            and ms(ts)
            and ms(delivery_ms)
            and delivery_ms <= 1000,
            "Invalid or repeated sample",
        )
        delta = 1000 if self.last_sample is None else ts - self.last_sample
        check(delta >= 1000, "Overlapping windows")
        check(self.due is None or ts + delivery_ms < self.due, "Resolve earlier deadline first")
        self._time(ts + delivery_ms)
        self.seen.add(uid)
        self.last_sample = ts
        app = row["application"] or {}
        info = {
            "sample_id": uid,
            "scene": rec["candidate"],
            "v3": dec["reason"],
            "throughput": app.get("throughput_mib_s"),
            "p99_us": app.get("p99_us"),
            "miss_pct": 100 * app["misses"] / app["tasks"]
            if app.get("tasks") and app.get("misses") is not None
            else None,
            "cpu": sample["workload_features"]["cpu_util"],
            "psi": sample["perf_feedback"].get("cpu_psi_some_pct"),
        }
        if self.state == "blocked":
            return self._event("blocked", "manual_check", **info)
        if self.pending:
            if self.pending.action == "load" and (guard["alarm"] or guard["recommendation"] == DEFAULT):
                self.alarm_sample = self.alarm_sample or uid
            if self.alarm_sample:
                return self._event(self.state, "alarm_pending", alarm_sample=self.alarm_sample, **info)
            return self._event(self.state, "pending", **info)
        if sample["active_policy"] != self.active or owner != self.owner:
            return self._block("ownership_changed", **info)
        if self.active != DEFAULT:
            return self._monitor(row, info, delta > 1500)
        if self.now < self.cool_until:
            self._reset_observation()
            return self._event("cooldown", "cooldown", **info)
        if delta > 1500 or dec["reset"]:
            self._reset_observation()
        if (
            not guard["valid_window"]
            or guard["block_changes"]
            or rec["candidate"] != "cpu"
            or not info["throughput"]
        ):
            self._reset_observation()
            return self._event("observing", "guard" if guard["block_changes"] else "not_cpu", **info)
        if self.start is None:
            self.start = ts - 1000
        age = self.now - self.start
        self.history.append(info["throughput"])
        info["age_ms"] = age
        p = dec["candidate"]
        fresh = dec["action"] == "recommend" and dec["target"] == p
        # Only an economic deferral leaves an unspent recommendation. A hold on its
        # own never grants permission to issue a second request.
        retry = self.deferred == p and dec["reason"] == "already_recommended" and not dec["reset"]
        if p not in POLICIES or not (fresh or retry):
            self.deferred = None
            return self._event("evaluating" if p else "observing", dec["reason"], **info)
        score = dec["scores"][p]
        learned = dec.get("learned", {})
        net = learned.get("predictions_pct", {}).get(p)
        lower = score["confidence"]["lower_bound_pct"]
        if (
            score["rejected"]
            or score["metric"] != "throughput"
            or lower is None
            or net is None
            or learned.get("candidate") != p
            or score["confidence"]["status"] != "supported"
            or dec["confirmed_windows"] < self.gate.rules.confirm_windows
        ):
            self.deferred = None
            return self._event("observing", "upstream_veto", **info)
        raw = undo_load(min(lower, net), score["cost_ms"], dec["horizon_ms"])
        changed = self.last_raw is not None and abs(raw - self.last_raw) >= self.limits.reprice_pp
        if retry and self.now < self.next_eval and not changed:
            return self._event("deferred", "wait_recheck", next_eval=self.next_eval, **info)
        self.last_raw = raw
        estimate = self.gate.assess("cpu", p, age, raw, allowed=True)
        info.update(recheck=retry, estimate=estimate)
        if not estimate["target"] or len(self.history) < 3:
            self.deferred = p
            self.next_eval = self.now + self.limits.reevaluate_ms
            return self._event(
                "deferred",
                estimate["reason"] if not estimate["target"] else "baseline_warmup",
                next_eval=self.next_eval,
                **info,
            )
        return self._request_load(row, p, "recheck_pass" if retry else "initial_pass", **info)

    def _request_load(self, row, policy, reason, **info):
        """Reached only after both V3 eligibility and the economic gate have passed."""
        self.baseline = median(self.history)
        return self._propose(policy, reason, reference_mib_s=self.baseline, **info)
