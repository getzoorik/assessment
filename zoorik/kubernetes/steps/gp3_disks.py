"""Step 9, machine disks on gp3: each gp2 volume of the machines becomes a gp3 one that does as much, if that is less.

A cloud changes such a disk while its machine runs. Only the machines that stay have one to change, since the disk of
a machine that an earlier step removed went with it.
"""

from dataclasses import replace

from zoorik.kubernetes.model import ClusterState, Machine
from zoorik.kubernetes.steps import everywhere
from zoorik.savings import INDIRECT

ROW = "machine disks on gp3"


class Gp3Disks:
    """Changes the machines' own disks to gp3, where that costs less."""

    name = "Machine disks on gp3"
    row = ROW
    assumption = ""
    todo = INDIRECT

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state with each machine's own disk at what it costs as gp3."""
        return everywhere(state, on_gp3)


def on_gp3(machine: Machine) -> Machine:
    """Give a machine with its own disk on gp3, or as it was when that costs no less."""
    rate = machine.rate
    if rate is None or rate.cheaper_disk is None:
        return machine
    return replace(machine, rate=replace(rate, disk=rate.cheaper_disk, cheaper_disk=None))
