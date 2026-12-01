"""What the disks of VMs did together in the metric window."""

from typing import Iterable, List, Mapping, Optional

from zoorik.account.cheaper_disks import CloudDisks
from zoorik.account.disk_types import Speed
from zoorik.account.machines import MEGA, UNKNOWN, DiskLoad
from zoorik.account.model import AccountDisk, Machine, MachineDisk
from zoorik.cloud.cli import Window
from zoorik.errors import AssessmentError, NotMeasured
from zoorik.metrics.model import QUIET, Hourly, Load, peak_of


class DiskLoads:
    """The loads of VMs' disks."""

    def __init__(self, clouds: Mapping[str, CloudDisks], disks: Iterable[AccountDisk], window: Window) -> None:
        """Read what VMs' disks did in window, each among the account's disks."""
        self._clouds = clouds
        self._disks = {disk.id.lower(): disk for disk in disks}
        self._window = window

    def load(self, machine: Machine) -> Optional[DiskLoad]:
        """Give what a VM's disks did together; None where that isn't known of one of them."""
        metrics = self._clouds[machine.place.cloud].metrics
        plain: List[Hourly] = []
        cached: List[Hourly] = []
        relies = False
        for disk in machine.disks:
            if self._came(disk, machine):
                return None
            try:
                hourly = metrics.disk(disk.id, machine.key, disk.lun, self._window)
            except NotMeasured:
                return None
            if not hourly:
                return None
            (cached if disk.cached else plain).append(hourly)
            relies = relies or (disk.cached and self._passes(disk, peak(hourly)))
        return DiskLoad(peak(*plain, *cached), peak(*plain), UNKNOWN if relies else peak(*cached))

    def _came(self, disk: MachineDisk, machine: Machine) -> bool:
        """Tell whether a disk came to a VM in the window, or may have; a group's VM comes with disks of its own."""
        known = self._disks.get(disk.id.lower())
        return machine.group == "" and known is not None and known.new

    def _passes(self, disk: MachineDisk, load: Load) -> bool:
        """Tell whether a disk did more than it can without its host's cache, or may have.

        How much the cache of another type holds of such a disk isn't known.
        """
        known = self._disks.get(disk.id.lower())
        if known is None:
            return True
        cloud = self._clouds[known.place.cloud]
        try:
            cloud.prices.monthly(known.place.region, known.spec)
        except AssessmentError:
            return True
        most = cloud.types.most(known) or Speed(known.spec.iops or 0, known.spec.mbps or 0)
        return load.iops > most.iops or load.throughput > most.mbps


def peak(*hourlies: Hourly) -> Load:
    """Give the busiest minutes of disks together, with throughput in MB/s of 10^6 bytes."""
    return peak_of(hourlies, MEGA) if hourlies else QUIET
