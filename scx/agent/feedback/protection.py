"""Debounced alerts, independent of profile ranking and CPU load."""
from dataclasses import dataclass

from agent.decision.features import extract
from agent.decision.models import Objectives, PerformanceFeedback, numeric
from agent.workload.recognition import Recognizer, resolve
from baseline.r2 import POLICIES
from .phases import PhaseDetector, PhaseRules


@dataclass(frozen=True)
class Limits:
    bad_windows: int = 2
    good_windows: int = 3
    throughput_floor_mib_s: float | None = None

    def __post_init__(self):
        if any(type(n) is not int or n < 1 for n in (self.bad_windows, self.good_windows)):
            raise ValueError("Window counts must be positive integers")
        if self.throughput_floor_mib_s is not None and not numeric(self.throughput_floor_mib_s):
            raise ValueError("Invalid throughput floor")


class DegradationGuard:
    """An incident stays latched across telemetry loss. Never issue a switch."""
    def __init__(self, objectives: Objectives, limits=Limits()):
        self.rules = objectives
        self.limits = limits
        self.last_end = None
        self.context = None
        self.seen = set()
        self.bad = self.good = 0
        self.alarm = False

    def __call__(self, sample, application=None, *, inferred=False):
        extract(sample, self.rules.cpu_busy)
        uid, policy = sample["sample_id"], sample["active_policy"]
        end, width = sample["ts_ms"], sample["window_ms"]
        errors = []

        def result(reason, recommendation=None, valid_window=True):
            return dict(reason=reason, valid_window=valid_window, violations=errors, bad_windows=self.bad,
                        good_windows=self.good, alarm=self.alarm, recommendation=recommendation,
                        block_changes=self.alarm or reason not in ("healthy", "cleared"))

        def reject(reason):
            self.bad = self.good = 0
            return result(reason, valid_window=False)

        if uid in self.seen or (self.last_end is not None and end <= self.last_end):
            return reject("duplicate_or_out_of_order")
        self.seen.add(uid)
        delta = end - self.last_end if self.last_end is not None else width
        self.last_end = end
        if delta < width:
            return reject("overlapping_windows")
        if delta > width * 1.5:
            self.bad = self.good = 0
        if policy not in POLICIES:
            return reject("policy_unknown")
        if application is None:
            return reject("missing_application_feedback")
        try:
            feedback = PerformanceFeedback(**application)
        except TypeError:
            return reject("invalid_feedback")
        error = feedback.check(sample, self.rules.min_tasks)
        if error:
            return reject(error)
        context = policy, feedback.scene, feedback.workers, width
        if self.context != context:
            # Loss of one feedback channel can mimic a new workload. Inferred
            # changes alone cannot clear an incident on the same policy.
            if inferred and self.alarm and self.context[0] == policy:
                return reject("unconfirmed_feedback_change")
            self.context = context
            self.bad = self.good = 0
            self.alarm = False

        errors = self.rules.violations(feedback.p99_us, feedback.miss_pct)
        floor = self.limits.throughput_floor_mib_s
        if floor is not None and feedback.throughput_mib_s is not None and feedback.throughput_mib_s < floor:
            errors.append("throughput")
        if errors:
            self.bad += 1
            self.good = 0
            if self.alarm:
                return result("alarm_active")
            if self.bad < self.limits.bad_windows:
                return result("suspect")
            self.alarm = True
            if policy == "default":
                return result("default_degraded")
            return result("suggest_restore", "default")

        self.bad = 0
        self.good += 1
        if not self.alarm:
            return result("healthy")
        if self.good < self.limits.good_windows:
            return result("recovering")
        self.alarm = False
        return result("cleared")


class ShadowMonitor:
    """Guard first, rank only when healthy. No Tool registry or actuator."""
    def __init__(self, objectives, limits, profiles=None, phase_rules=PhaseRules(), model=None):
        self.model = model
        self.guard = DegradationGuard(objectives, limits)
        self.detector = PhaseDetector(phase_rules)
        self.profiles = profiles
        self.recognizer = Recognizer()
        self.router = None

    def __call__(self, sample, application=None, activity=None):
        recognition = self.recognizer(sample, application, activity)
        protected = resolve(application, recognition, protection=True)
        guard = self.guard(sample, protected, inferred=protected is not application)
        target = guard["recommendation"]
        decision = None
        if guard["block_changes"]:
            self.router = None
        elif self.profiles is not None:
            from agent.decision.router import OfflineRouter
            if self.router is None:
                self.router = OfflineRouter(self.profiles, self.guard.rules, self.model)
            decision = self.router.route(sample, application, recognition)
            target = decision["target"]
        # Observe even while an alarm is latched. Never use improvement as clearance.
        if guard["valid_window"] and protected["scene"] != "cpu":
            phase = self.detector.update(
                sample["ts_ms"], sample["window_ms"], self.guard.context,
                protected["p99_us"], 100 * protected["misses"] / protected["tasks"])
        else:
            self.detector.reset()
            phase = {"state": "unavailable"}
        return dict(guard=guard, phase=phase, decision=decision, target=target,
                    recognition=recognition, execution=False)
