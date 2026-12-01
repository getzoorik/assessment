"""The non-production VMs that run at nights and weekends, as one saving: turning them off then."""

from typing import Iterable

from zoorik.account.model import Stays
from zoorik.account.running import LOCAL_DISK, NEVER_OFF, Running
from zoorik.environment import OFF_ASSUMPTION, OFF_ROW, OFF_TODO, ON_HOURS
from zoorik.format import cents, half_up
from zoorik.pricing.machines import HOURS_PER_MONTH
from zoorik.savings import Item, Kind, Saving, counted

# The hours of a month that the schedule leaves a VM on.
MONTH_ON = HOURS_PER_MONTH * ON_HOURS / (24 * 7)


def scheduled_machines(running: Iterable[Running]) -> Saving:
    """Give the saving of every VM that may be off at nights and weekends: what its other hours cost."""
    return Saving(OFF_ROW, OFF_ASSUMPTION, OFF_TODO, counted(item(each) for each in running if may_be_off(each)))


def may_be_off(running: Running) -> bool:
    """Tell whether a VM isn't production, and turning it off ends nothing but its bill."""
    return running.machine.non_production and not running.machine.stays & NEVER_OFF


def item(running: Running) -> Item:
    """Make the item of a VM on a schedule: however its hours lie, it keeps no more of them than the schedule has."""
    machine, hours = running.machine, running.month_hours
    change = f"on {half_up(hours)} h a month, {half_up(MONTH_ON)} h with the schedule"
    if Stays.LOCAL_DISK in machine.stays:
        change += f"; {LOCAL_DISK}"
    return Item(Kind.VM, machine.name, machine.place, change, cents(running.hourly * (hours - MONTH_ON)))
