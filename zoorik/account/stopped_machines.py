"""The VMs that are stopped and still charged for, as one saving: deallocating them."""

from typing import Iterable, List, Mapping

from zoorik.account.disks import no_price
from zoorik.account.machines import CloudMachines
from zoorik.account.model import Machine, Power, Stays
from zoorik.account.reading import left_out_each
from zoorik.account.running import LOCAL_DISK, NEVER_OFF, prices_of
from zoorik.console import ConsolePart
from zoorik.errors import AssessmentError
from zoorik.format import cents
from zoorik.pricing.machines import HOURS_PER_MONTH
from zoorik.savings import Item, Kind, Saving, counted

ROW = "Stopped VMs still billed"
TODO = (
    "Deallocate them (Stop in the portal, az vm deallocate, or az vmss deallocate for a scale set's): shutting down "
    "from inside keeps the bill."
)
WHAT = "stopped VM"


def stopped_machines(machines: Iterable[Machine], clouds: Mapping[str, CloudMachines], console: ConsolePart) -> Saving:
    """Give the saving of every VM that is stopped and still charged for: its whole list price."""
    stopped = [each for each in machines if each.power is Power.STOPPED and not each.stays & NEVER_OFF]
    items: List[Item] = []
    reasons: List[str] = []
    for machine, price in zip(stopped, prices_of(stopped, clouds, console)):
        if isinstance(price, AssessmentError):
            reasons.append(no_price(price, machine.place.region))
        else:
            note = LOCAL_DISK if Stays.LOCAL_DISK in machine.stays else ""
            items.append(Item(Kind.VM, machine.name, machine.place, note, cents(price * HOURS_PER_MONTH)))
    return Saving(ROW, "", TODO, counted(items), left_out_each(WHAT, reasons))
