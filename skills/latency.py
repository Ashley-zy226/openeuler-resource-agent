from agent.contracts import Intent

from .controller import Adaptive


class LatencyProtectionSkill:
    name = "latency"

    def __init__(self):
        self.reset()

    def reset(self):
        self.policy = Adaptive()

    def decide(self, window):
        reason = (
            "observe"
            if window.observe_only
            else self.policy.step(
                window.busy, list(window.waits), list(window.latencies)
            )
        )
        return Intent(self.name, 1000 if self.policy.active else 100, reason)

    def feedback(self, receipt):
        if receipt.actual != (1000 if self.policy.active else 100):
            self.policy.reset(5)


class SafetySkill:
    name = "safety"

    def __init__(self):
        self.reset()

    def reset(self):
        self.stopped = False

    def decide(self, window):
        if self.stopped:
            return Intent(self.name, 100, "emergency_restore")

    def feedback(self, receipt):
        pass
