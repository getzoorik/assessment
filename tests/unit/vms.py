"""Made-up VMs for the account part's tests: what each did, the types around it, real list prices, and the cloud."""

from dataclasses import replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from tests.replay.fake_cloud import VirtualClock
from tests.replay.scenarios import FACTS
from tests.unit.account import EASTUS
from zoorik.account.machines import X86, Amounts, CloudMachines, VmType, not_listed
from zoorik.account.model import Machine, MachineDisk, Power
from zoorik.cloud.cli import Window
from zoorik.errors import AssessmentError
from zoorik.format import GIB
from zoorik.metrics.model import OS_DISK, Hourly, Load, MachineUse, MetricKey, metric_window
from zoorik.pricing.machines import Capacity, Committed, System, missing, no_commitment
from zoorik.savings import Place

D8S = "Standard_D8s_v5"
# The metric window's hours, which a VM that was never stopped ran.
ALL_HOURS = 336.0
NO_LOAD = Load(0.0, 0.0, 0.0, 0.0)
WINDOW = metric_window(VirtualClock(FACTS.started))
Price = Union[float, AssessmentError]


def machine(name: str = "vm-one", kind: str = D8S, place: Place = EASTUS, **changes: Any) -> Machine:
    """Make a Linux VM that runs, with one OS disk, whose type may change unless a test says otherwise."""
    made = Machine(
        id=f"/vms/{name}",
        name=name,
        place=place,
        zone="1",
        kind=kind,
        linux=True,
        windows=False,
        capacity=Capacity.REGULAR,
        power=Power.ON,
        stays=frozenset(),
        group="",
        fixed=True,
        new=False,
        disks=(MachineDisk(f"/disks/{name}-os", OS_DISK, cached=False),),
        slots=0,
        nics=1,
        addresses=0,
        has=frozenset(),
        non_production=False,
    )
    return replace(made, **changes)


def use(cpu: Optional[float] = 100.0, left_gib: Optional[float] = 0.0, **changes: Any) -> MachineUse:
    """Make what a VM did: its busiest minute's CPU, the memory it had left, 1 MB/s sent, and nothing else."""
    left = None if left_gib is None else left_gib * GIB
    made = MachineUse(ALL_HOURS, cpu, left, "", 1e6, 0.0, {}, {}, {})
    return replace(made, **changes)


def amounts(vcpus: float, memory: float, **changes: Any) -> Amounts:
    """Make what a type gives: its vCPUs and memory, and as much as any VM here needs of everything else."""
    made = Amounts(
        vcpus=vcpus,
        vcpus_burst=vcpus,
        memory=memory,
        network=10_000,
        network_burst=10_000,
        iops=10_000,
        iops_burst=10_000,
        mbps=1_000,
        mbps_burst=1_000,
        cached_iops=20_000,
        cached_mbps=2_000,
        temp_disk=0,
        slots=8,
        nics=4,
        addresses=10,
        core=200,
        generation=5,
    )
    return made._replace(**changes)


def vm_type(name: str, vcpus: float, memory: float, **changes: Any) -> VmType:
    """Make an x86 type whose vCPUs are threads, offered in zone 1 and to VMs in none."""
    gives = amounts(vcpus, memory)._replace(**changes.pop("gives", {}))
    made = VmType(name, X86, vcpus, 2, gives, "", frozenset(), frozenset(("", "1")))
    return replace(made, **changes)


class Types:
    """The types that a cloud sells."""

    def __init__(self, *sold: VmType, failing: Optional[AssessmentError] = None) -> None:
        """Sell these; failing is why what is offered can't be read."""
        self._sold = sold
        self._failing = failing

    def offered(self, place: Place) -> Sequence[VmType]:
        """Give every type, or say why it can't be read."""
        if self._failing is not None:
            raise self._failing
        return self._sold

    def today(self, machine: Machine) -> VmType:
        """Give a VM's own type."""
        for kind in self._sold:
            if kind.name == machine.kind:
                return kind
        raise not_listed(machine)


class Prices:
    """A price list that is there already: prices an hour by type, at the regular price and with Linux unless given."""

    def __init__(
        self,
        hourly: Mapping[str, Price],
        committed: Optional[Mapping[str, Committed]] = None,
        failing: Optional[AssessmentError] = None,
    ) -> None:
        """Give hourly by type, or by "spot" or "Windows" and the type; failing is why none can be read."""
        self._hourly = hourly
        self._committed = {} if committed is None else committed
        self._failing = failing

    def read(self, region: str) -> None:
        """Read nothing: it is all there."""

    def hourly(self, region: str, machine_type: str, capacity: Capacity, system: System) -> float:
        """Give a type's price, or say that it has none."""
        if self._failing is not None:
            raise self._failing
        special = [
            *(["spot"] if capacity is Capacity.SPOT else []),
            *(["Windows"] if system is System.WINDOWS else []),
        ]
        price = self._hourly.get(" ".join([*special, machine_type]))
        if price is None:
            raise missing(machine_type, region, capacity, system)
        if isinstance(price, AssessmentError):
            raise price
        return price

    def committed(self, region: str, machine_type: str, system: System) -> Committed:
        """Give what a commitment lowers, or say that the type has none."""
        if self._failing is not None:
            raise self._failing
        special = "Windows " if system is System.WINDOWS else ""
        found = self._committed.get(f"{special}{machine_type}")
        if found is None:
            raise no_commitment(machine_type, region)
        return found


class VmUses:
    """Metrics that are there already: each VM's and each disk's by name, or why they can't be read."""

    def __init__(
        self,
        machines: Mapping[str, Union[MachineUse, AssessmentError]],
        disks: Optional[Mapping[str, Union[Hourly, AssessmentError]]] = None,
    ) -> None:
        """Give each VM's use, none but an idle minute's hour for a disk that isn't named."""
        self._machines = machines
        self._disks = {} if disks is None else disks
        self.asked: List[Tuple[str, Window]] = []
        self.disks_asked: List[Tuple[str, MetricKey, int, Window]] = []

    def machine(self, vm: MetricKey, window: Window) -> MachineUse:
        """Keep what is asked, and give what a VM did."""
        name = vm.id.rsplit("/", maxsplit=1)[-1]
        self.asked.append((name, window))
        found = self._machines[name]
        if isinstance(found, AssessmentError):
            raise found
        return found

    def disk(self, disk: str, vm: MetricKey, lun: int, window: Window) -> Hourly:
        """Keep what is asked, and give a disk's hours."""
        self.disks_asked.append((disk, vm, lun, window))
        found = self._disks.get(disk.rsplit("/", maxsplit=1)[-1], {"10:00": NO_LOAD})
        if isinstance(found, AssessmentError):
            raise found
        return found


def cloud(types: Types, prices: Prices, uses: VmUses) -> Dict[str, CloudMachines]:
    """Make the one cloud whose VMs a test counts."""
    return {EASTUS.cloud: CloudMachines(prices, types, uses)}
