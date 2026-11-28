"""Explicit health state graph shared by both FSM backends."""
try:
    from transitions import Machine
except ModuleNotFoundError as error:
    if error.name != "transitions":
        raise
    Machine = None

GRAPH = {
    "INITIALIZING": ("HEALTHY", "WARNING", "CRITICAL", "UNKNOWN"),
    "HEALTHY": ("WARNING", "CRITICAL", "UNKNOWN"),
    "WARNING": ("CRITICAL", "UNKNOWN", "RECOVERY"),
    "CRITICAL": ("WARNING", "UNKNOWN", "RECOVERY"),
    "UNKNOWN": ("WARNING", "CRITICAL", "RECOVERY"),
    "RECOVERY": ("WARNING", "CRITICAL", "UNKNOWN", "HEALTHY"),
}


class HealthStateMachine:
    def __init__(self):
        self.state = "INITIALIZING"
        self.backend = "transitions" if Machine else "builtin"
        self.machine = None
        if Machine:
            self.machine = Machine(model=self, states=list(GRAPH), initial=self.state, auto_transitions=False)
            for source, destinations in GRAPH.items():
                for destination in destinations:
                    self.machine.add_transition(f"enter_{destination.lower()}", source, destination)

    def move(self, destination):
        if destination == self.state:
            return
        if destination not in GRAPH[self.state]:
            raise ValueError(f"Invalid health transition {self.state} -> {destination}")
        if self.machine:
            getattr(self, f"enter_{destination.lower()}")()
        else:
            self.state = destination
