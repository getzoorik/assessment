"""Step 10, spot: the machines that run at quiet times are counted on spot for those 12 hours.

Every cluster is counted the same way. Each machine of the quiet times runs at its machine type's spot price then, and
the machines of the other 12 hours stay at the regular price. A machine of an AKS system pool stays regular, one already
on spot or closed stays as it is, and one whose type has no spot price stays at the regular price.
"""

from dataclasses import replace

from zoorik.kubernetes.model import ClusterState, Machine, Phase
from zoorik.kubernetes.steps import DIRECT, QUIET_HOURS

ROW = "spot"
ASSUMPTION = "the machines running at quiet times, 12 h a day, on spot"


class Spot:
    """Prices each machine that can run spot at its spot price at quiet times."""

    name = "Spot"
    row = ROW
    assumption = ASSUMPTION
    todo = DIRECT

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state with each machine of the quiet times that can run spot at its spot price then."""
        quiet = state.phases if state.phases else (Phase(QUIET_HOURS, state.machines, state.pods),)
        return replace(
            state, phases=tuple(replace(each, machines=tuple(map(on_spot, each.machines))) for each in quiet)
        )


def on_spot(machine: Machine) -> Machine:
    """Give a machine at its spot price, or as it was when it can't run spot."""
    rate = machine.rate
    if machine.system or not machine.open or rate is None or rate.spot is None:
        return machine
    return replace(machine, rate=replace(rate, hourly=rate.spot, spot=None))
