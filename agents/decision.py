"""Choose the health state and retain the strongest actionable evidence."""
from fsm.state_machine import HealthStateMachine


class DecisionAgent:
    def __init__(self, verifier):
        self.fsm = HealthStateMachine()
        self.verifier = verifier

    def observe(self, results, data, now):
        previous = self.fsm.state
        active = sorted((result for result in results if result.active),
                        key=lambda item: (item.severity != "CRITICAL", -item.priority, item.rule_id))
        strongest = active[0] if active else None
        recovering = previous in {"WARNING", "CRITICAL", "UNKNOWN", "RECOVERY"} or data["active"]
        recovery = self.verifier.observe(results, data, now, recovering)
        destination = previous
        if strongest and strongest.severity == "CRITICAL":
            destination = "CRITICAL"
        elif data["active"]:
            destination = "UNKNOWN"
        elif strongest:
            destination = "WARNING"
        elif data["valid"]:
            if previous == "INITIALIZING":
                destination = "HEALTHY"
            elif recovering:
                if recovery["complete"] and previous == "RECOVERY":
                    destination = "HEALTHY"
                elif previous != "RECOVERY":
                    destination = "RECOVERY"
                    # Even a zero-length window enters RECOVERY before HEALTHY.
                    recovery["complete"] = False
        self.fsm.move(destination)
        return previous, destination, active, recovery
