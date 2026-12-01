"""The non-production VMs that run at nights and weekends, as one saving: turning them off then."""

from typing import Iterable

from zoorik.account.model import Stays
from zoorik.account.running import LOCAL_DISK, NEVER_OFF, Running
from zoorik.format import cents, half_up
from zoorik.pricing.machines import HOURS_PER_MONTH
from zoorik.savings import Item, Kind, Saving, counted

ROW = "Non-production off at nights and weekends"
ASSUMPTION = "nobody uses them outside 12 hours on weekdays"
TODO = "Set a start and stop schedule: 12 hours, Monday to Friday."
# The hours of a month that a schedule of 12 hours on 5 days of a week leaves a VM on.
ON_HOURS = HOURS_PER_MONTH * (12 * 5) / (24 * 7)


def scheduled_machines(running: Iterable[Running]) -> Saving:
    """Give the saving of every VM that may be off at nights and weekends: what its other hours cost."""
    return Saving(ROW, ASSUMPTION, TODO, counted(item(each) for each in running if may_be_off(each)))


def may_be_off(running: Running) -> bool:
    """Tell whether a VM isn't production, and turning it off ends nothing but its bill."""
    return running.machine.non_production and not running.machine.stays & NEVER_OFF


def item(running: Running) -> Item:
    """Make the item of a VM on a schedule: however its hours lie, it keeps no more of them than the schedule has."""
    machine, hours = running.machine, running.month_hours
    change = f"on {half_up(hours)} h a month, {half_up(ON_HOURS)} h with the schedule"
    if Stays.LOCAL_DISK in machine.stays:
        change += f"; {LOCAL_DISK}"
    return Item(Kind.VM, machine.name, machine.place, change, cents(running.hourly * (hours - ON_HOURS)))
