"""Pure offline scheduling Skill. It has no Tool or actuator dependency."""
from dataclasses import asdict

from agent.workload.recognition import Recognizer, resolve
from baseline.r2 import POLICIES
from .features import extract
from .models import PerformanceFeedback
from .safety import WindowGuard
from .scoring import evaluate


class OfflineRouter:
    def __init__(self, profiles, objectives, model=None):
        self.model = model
        self.profiles = profiles
        self.objectives = objectives
        self.guard = WindowGuard(objectives)
        self.recognizer = Recognizer()

    def __call__(self, sample, application=None, activity=None):
        return self.route(sample, application, self.recognizer(sample, application, activity))

    def route(self, sample, application, recognition):
        supplied = isinstance(application, dict) and application.get("scene") is not None
        application = resolve(application, recognition)
        pending = (isinstance(application, dict) and application.get("scene") is None
                   and {"workers", "sample_id", "window_ms", "active_policy"} <= application.keys())
        system = extract(sample, self.objectives.cpu_busy)
        try:
            feedback = PerformanceFeedback(**application) if application is not None else None
        except TypeError:
            feedback = None
        scene = feedback.scene if feedback else None
        active = sample["active_policy"]
        out = dict(mode="offline", split=self.profiles.split, sample_id=sample["sample_id"],
                   ts_ms=sample["ts_ms"], active_policy=active, features=system, scene=scene,
                   recognition=recognition,
                   scene_source="provided" if supplied else ("inferred" if scene else "unavailable"),
                   target=None, candidate=None, confirmed_windows=0, scores={})

        def hold(reason):
            self.guard.reset()
            return dict(out, reason=reason)

        invalid = self.guard.observe(sample, scene)
        if invalid:
            return hold(invalid)
        if active not in POLICIES:
            return hold("policy_unknown")
        if pending:
            return hold("scene_unconfirmed" if recognition["candidate"] in ("mixed", "periodic", "cpu")
                        else "scene_unknown")
        if feedback is None:
            return hold("missing_application_feedback" if application is None else "invalid_feedback")
        invalid = feedback.check(sample, self.objectives.min_tasks)
        if invalid:
            return hold(invalid)
        out["application"] = dict(asdict(feedback), miss_pct=feedback.miss_pct)
        if feedback.workers != self.profiles.workers:
            return hold("worker_count_mismatch")
        if scene in ("mixed", "cpu") and not system["cpu_busy"]:
            return hold("load_outside_profile")

        items = self.profiles.block_items(scene)
        blocks = [group for _, group in items]
        out["block_ids"] = [key for key, _ in items]
        out["blocks"] = len(blocks)
        if not blocks or any(set(b) != set(POLICIES) for b in blocks):
            return hold("incomplete_profiles")
        candidate, goal, out["scores"] = evaluate(blocks, active, feedback, self.objectives)
        if self.model is not None and active == "default":
            from agent.learned.model import rank, vector
            x = vector(recognition, scene, self.model["logical_cpus"]) if sample["window_ms"] == 1000 else None
            learned = rank(self.model["scenes"].get(scene), x, out["scores"], self.objectives)
            out["learned"] = learned
            candidate, goal = learned["candidate"], learned["reason"]
        if candidate is None:
            return hold(goal)
        target, reason = self.guard.confirm(candidate, goal)
        return dict(out, candidate=candidate, goal=goal, target=target, reason=reason,
                    confirmed_windows=self.guard.count)
