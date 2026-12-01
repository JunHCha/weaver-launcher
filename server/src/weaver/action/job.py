"""One maintenance pass of the Action path: derive Actions from Fabric."""

from weaver.fabric import Fabric

from .engine import ActionEngine
from .outbox import ActionOutbox


class ActionJob:
    """Runs from the resident loop; every step is safe to repeat."""

    def __init__(self, fabric: Fabric, outbox: ActionOutbox) -> None:
        self.fabric = fabric
        self.outbox = outbox
        self.engine = ActionEngine(fabric, outbox)

    def run(self) -> None:
        if self.outbox.baseline() is None:
            # Every approved schedule is offered: there is no older phone
            # flow that may have registered one already.
            self.outbox.initialize(0)
        self.engine.run()
