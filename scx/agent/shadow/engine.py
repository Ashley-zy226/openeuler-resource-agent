"""Causal V3 state machine. This module has no backend, registry or switch APIs."""

from agent.decision.features import extract
from agent.decision.router import OfflineRouter
from agent.feedback.protection import Limits, ShadowMonitor
from agent.workload.recognition import aligned


class Engine:
    """One uninterrupted source per instance. Recommend only from fixed default."""

    def __init__(self, reference, source, limits=None):
        self.ref = reference
        self.source = source
        self.monitor = ShadowMonitor(reference.rules, limits or Limits())
        self.router = None
        self.last = None
        self.context = None

    def step(self, sample, application=None, activity=None):
        extract(sample, self.ref.rules.cpu_busy)
        uid = sample["sample_id"]
        now = sample["ts_ms"]
        active = sample["active_policy"]
        if uid in self.monitor.recognizer.seen or (self.last is not None and now <= self.last):
            raise ValueError("Duplicate sample or non-increasing window time")
        if sample["window_ms"] != 1000:
            raise ValueError("V3 requires one-second windows")
        if any(v is not None and not isinstance(v, dict) for v in (application, activity)):
            raise ValueError("Invalid feedback envelope")
        gap = self.last is not None and not 1000 <= now - self.last <= 1500
        self.last = now
        # Never feed an experiment's declared label into the recognizer or model.
        app = dict(application) if application is not None else None
        claimed = app.pop("scene", None) if app is not None else None
        workers = app.get("workers") if app else None
        cpus = activity.get("logical_cpus") if activity else None
        releases = activity.get("foreground_releases") if activity else None
        current = (active, workers, cpus)
        reset = gap or self.context != current
        if reset:
            self.router = None
            self.monitor.recognizer.reset()
        self.context = current
        latch = self.monitor.guard
        prior = latch.context, latch.alarm
        result = self.monitor(sample, app, activity)
        rec = result["recognition"]
        guard = result["guard"]
        scene = rec["scene"]
        issue = None
        if (
            activity is None
            or not aligned(activity, sample)
            or type(releases) is not int
            or releases < 0
        ):
            issue = "missing_or_unaligned_activity"
        elif not app or not aligned(app, sample):
            issue = "missing_or_unaligned_feedback"
        elif (app.get("tasks") if app.get("tasks") is not None else 0) != releases:
            issue = "release_count_mismatch"
        elif claimed is not None and rec["candidate"] != "unknown" and claimed != rec["candidate"]:
            issue = "scene_mismatch"
        elif type(cpus) is not int or cpus != self.ref.model["logical_cpus"]:
            issue = "cpu_count_mismatch"
        elif type(workers) is not int or workers != self.ref.profiles.workers:
            issue = "worker_count_mismatch"
        elif not guard["valid_window"]:
            issue = guard["reason"]
        if issue:
            # A structurally valid application row can still disagree with
            # activity metadata. It may neither clear nor trigger an incident.
            latch.context, latch.alarm = prior
            latch.good = latch.bad = 0
            guard.update(
                reason=issue,
                valid_window=False,
                block_changes=True,
                alarm=latch.alarm,
                bad_windows=0,
                good_windows=0,
                recommendation=None,
                violations=[],
            )
            self.monitor.detector.reset()
            result["phase"] = {"state": "unavailable"}
            self.monitor.recognizer.reset()
        # Keep the degradation latch alive across telemetry loss. A failed
        # check invalidates all ranking/confirmation history, never the alarm.
        decision = {"target": None, "candidate": None, "confirmed_windows": 0, "scores": {}}
        if (
            issue
            or guard["block_changes"]
            or active != "default"
            or scene not in self.ref.model["scenes"]
        ):
            self.router = None
            if issue:
                reason = issue
            elif guard["block_changes"]:
                reason = guard["reason"]
            elif active != "default":
                reason = "not_default"
            elif scene == "unknown":
                reason = "scene_unconfirmed"
            else:
                reason = "unsupported_scene"
            decision["reason"] = reason
            action = "alert" if guard["alarm"] else "abstain"
            if not issue and guard["recommendation"] == "default":
                decision["target"] = "default"
                action = "suggest_restore"
        else:
            if self.router is None:
                self.router = OfflineRouter(self.ref.profiles, self.ref.rules, self.ref.model)
            ranked = self.router.route(sample, app, rec)
            decision.update(
                {
                    k: ranked[k]
                    for k in (
                        "target",
                        "candidate",
                        "confirmed_windows",
                        "scores",
                        "reason",
                        "learned",
                        "goal",
                        "block_ids",
                    )
                    if k in ranked
                }
            )
            reason = decision["reason"]
            if decision["target"]:
                action = "recommend"
            elif reason in (
                "awaiting_confirmation",
                "minimum_residency",
                "missing_or_unstable_features",
            ):
                action = "wait"
            elif reason in (
                "keep_current",
                "insufficient_gain",
                "insufficient_confidence",
                "already_recommended",
                "learned_gain_too_low",
                "learned_tie",
            ):
                action = "hold"
            else:
                action = "abstain"
        learned = decision.get("learned", {})
        pred = learned.get("predictions_pct", {})
        decision.update(
            action=action,
            estimated_net_pct=pred.get(decision["target"]),
            horizon_ms=self.ref.rules.horizon_ms,
            reset=reset or bool(issue),
        )
        return {
            **result,
            "mode": "shadow",
            "engine": "v3",
            "source": self.source,
            "model_source": self.ref.provenance["kind"],
            "sample": sample,
            "application": application,
            "activity": activity,
            "target": decision["target"],
            "decision": decision,
            "execution": False,
        }
