"""The search for the cheapest mix of machine types that holds a part's pods.

A part is the cluster's open machines of one CPU architecture that are bought one way, in whatever pool. An offer takes
each pod it can; the others, its misfits, stay on their machines. A pod is an offer's misfit when an empty new machine
of it can't take the pod in any of the zones the type is offered in, or when the pod spreads over zones and the type is
not offered in all those it may run in.

The search: each offer gets a lower bound, what the machines that stay cost and its price times the machines the other
pods need beyond their room on the scarcest resource. Single types are packed in lower-bound order until the next bound
reaches the cheapest cost found. Then, from the cheaper of the part as it is and the cheapest single type, for each k,
the pods of its k least-full machines (ties: the last opened) move to new machines of each offer, in the same order and
with the same stop, while its other machines keep their pods. The cheapest of these mixes is the next one's base, until
none costs less. An offer that another covers, at least as much room in the same zones for no more, is never packed for
the same pods. A packing that breaks the spread of a pod that an earlier one moved, and that it doesn't move again, is
left out. One that leaves no System machine in a cluster that keeps one is packed again with a new one. A search stops
at a bound on the checks of a pod against a machine it makes, the same on every computer.

Where the new machines are of another architecture than the part's, the single types are packed a second way too: an
offer's misfits first, together, on as few of the part's machines as hold them.
"""

from dataclasses import dataclass, replace
from functools import partial
from typing import Callable, Dict, FrozenSet, Hashable, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from zoorik.kubectl.objects import DO_NOT_SCHEDULE, Taint
from zoorik.kubernetes.collect import TYPE_LABEL
from zoorik.kubernetes.model import ONE_POOL, ClusterState, Machine, Pod, Rate, Resources
from zoorik.kubernetes.packing import Job, Packing, checks, largest_share, pack
from zoorik.kubernetes.placement import (
    ARCH_LABEL,
    HOSTNAME,
    Placed,
    added,
    allows,
    attach_fits,
    daemons_of,
    demand_of,
    empty_room,
    gpu_label,
    host_ports,
    name_labels,
    overheads,
    resources_fit,
    type_label,
    zone_label,
)
from zoorik.kubernetes.steps import fleet_month, grows
from zoorik.kubernetes.steps.packed import cost_of, keeps_spread, moved, per_share, sides
from zoorik.pricing.machines import Capacity

BETA_TYPE_LABEL = "beta.kubernetes.io/instance-type"
# The labels that give a machine's CPU architecture: every machine has both.
ARCH_LABELS = (ARCH_LABEL, "beta.kubernetes.io/arch")
# The labels that name a machine's type, and those that name it too: a new machine has its own of each.
TYPE_NAME_LABELS = frozenset({TYPE_LABEL, BETA_TYPE_LABEL})
NAME_LABELS = TYPE_NAME_LABELS | {HOSTNAME}
# What the name of every machine a step makes starts with: no node's name has a slash.
NEW = "new"
# The most checks one part's search makes: with 3,000 pods and 300 types, about 5 seconds. More finds next to nothing.
WORK = 10_000_000


@dataclass(frozen=True)
class Part:
    """A part of a cluster: its open machines of one CPU architecture that are bought one way.

    One that is charged for without its pods is in none.
    """

    capacity: Capacity
    architecture: str

    def has(self, machine: Machine) -> bool:
        """Tell whether a machine is in the part."""
        bought = machine.capacity is self.capacity and not machine.charged_anyway
        return machine.open and bought and machine.labels.get(ARCH_LABEL) == self.architecture


@dataclass(frozen=True)
class Made:
    """What a part's new machines are: their CPU architecture, and whether a new pool of them may be a System one."""

    architecture: str
    system: bool


@dataclass(frozen=True)
class Offer:
    """A machine type a part may move to: what it costs, what it gives pods, and the disks it takes in each zone."""

    machine_type: str
    rate: Rate
    allocatable: Resources
    attach: Mapping[str, int]
    # The part's zones it is offered in, each with the kinds of Azure disk a machine of it takes there.
    zones: Mapping[str, FrozenSet[str]]


@dataclass(frozen=True)
class Zone:
    """A zone a part runs in: the labels a new machine there has, and those it may have or not."""

    name: str
    labels: Mapping[str, str]
    unsure: FrozenSet[str]


@dataclass(frozen=True)
class Search:
    """What a part may move to: its offers, and what its new machines are, with their zones and taints."""

    offers: Tuple[Offer, ...]
    made: Made
    zones: Tuple[Zone, ...]
    taints: Tuple[Taint, ...]


@dataclass(frozen=True)
class Outcome:
    """A way to hold a part's pods: its cost a month, the part's machines, and each moving pod's machine by pod key."""

    cost: float
    machines: Tuple[Machine, ...]
    where: Mapping[str, str]
    # The pods its packing placed; the others are where they were.
    placed: FrozenSet[str]


@dataclass(frozen=True)
class Split:
    """The pods a packing moves to new machines of an offer, and what of the part stays."""

    pods: Tuple[Pod, ...]
    # The machines in the packing from the start, which keep their pods and may take more.
    opened: Tuple[Machine, ...]
    # The machines that keep their pods and take no more.
    closed: Tuple[Machine, ...]
    # The part's moving pods that stay on one of these.
    staying: Tuple[Placed, ...]
    # Some of them moved there, so a pod that finds no machine has none to go back to.
    gathered: bool


@dataclass(frozen=True)
class Try:
    """A packing the search may run: the offer its new machines are of, and the least that can come of it."""

    # How many of the base's machines it empties; 0 for one that moves all the pods the offer takes.
    k: int
    lower: float
    offer: Offer
    # How many new machines its lower bound has.
    needed: int
    split: Callable[[], Split]

    @property
    def order(self) -> Tuple[int, float, float, str]:
        """Give its place among the others: by k, then its lower bound, its machine's price and its name."""
        return (self.k, self.lower, self.offer.rate.month, self.offer.machine_type)


# ---------------------------------------------------------------- what new machines are like


def search_of(today: ClusterState, part: Part, offers: Sequence[Offer], made: Made) -> Search:
    """Give what a part may move to: the offers of the zones its machines are in, with the taints they all carry."""
    machines = [machine for machine in today.machines if part.has(machine)]
    zones = zones_of(machines, frozenset(key for pod in today.pods for key in pod.reads), made.architecture)
    offered = tuple(offer for offer in offers if any(zone.name in offer.zones for zone in zones))
    return Search(offered, made, zones, shared_taints(machines))


def shared_taints(machines: Sequence[Machine]) -> Tuple[Taint, ...]:
    """Give the taints that all of a part's machines carry."""
    return tuple(taint for taint in machines[0].taints if all(taint in machine.taints for machine in machines))


def shared_labels(machines: Sequence[Machine]) -> Dict[str, str]:
    """Give the labels that all of machines carry with one value."""
    return dict(set(machines[0].labels.items()).intersection(*(machine.labels.items() for machine in machines)))


def zones_of(machines: Sequence[Machine], reads: FrozenSet[str], architecture: str) -> Tuple[Zone, ...]:
    """Give a part's zones, each with the labels of a new machine there, for pods that read the labels reads.

    A new machine has its architecture, the labels that all of the part's machines carry, and those of the zone that all
    of them there carry, less the machines' names and their types' labels. It may have or not any other label of theirs,
    and the labels of its type that pods read, but those that tell of a GPU, which it has not.
    """
    carried = {key for machine in machines for key in machine.labels}
    types = {key for key in reads if type_label(key) and not gpu_label(key)}
    found = []
    for name in sorted({machine.zone for machine in machines}):
        here = [machine for machine in machines if machine.zone == name]
        located = {key: value for key, value in shared_labels(here).items() if zone_label(key)}
        named = {key for machine in here for key in name_labels(machine)}
        shared = {**shared_labels(machines), **located}
        own = {key for key in shared if key in named or key in NAME_LABELS or type_label(key)}
        labels = {key: value for key, value in shared.items() if key not in own}
        labels.update(dict.fromkeys(ARCH_LABELS, architecture))
        found.append(Zone(name, labels, frozenset({*carried, *types} - labels.keys() - NAME_LABELS)))
    return tuple(found)


# ---------------------------------------------------------------- comparing offers


def covers(offer: Offer, other: Offer) -> bool:
    """Tell whether an offer gives at least what another does at no higher price, with no more of it uncounted.

    That is at least as much of each resource and as many of each CSI driver's attach slots, in all of its zones, with
    the kinds of disk it takes there.
    """
    return (
        offer.rate.month <= other.rate.month
        and all(less <= more for less, more in zip(offer.rate.uncounted, other.rate.uncounted))
        and all(offer.allocatable.get(key, 0) >= amount for key, amount in other.allocatable.items())
        and all(offer.attach.get(driver, 0) >= limit for driver, limit in other.attach.items())
        and all(zone in offer.zones and disks <= offer.zones[zone] for zone, disks in other.zones.items())
    )


def front(offers: Iterable[Offer]) -> List[Offer]:
    """Give the offers that no other covers; of those that cover each other, the first by name."""
    kept: List[Offer] = []
    for offer in sorted(offers, key=lambda each: (each.rate.month, each.machine_type)):
        if not any(covers(each, offer) for each in kept):
            kept = [each for each in kept if not covers(offer, each)] + [offer]
    return kept


def machines_needed(demand: Resources, spare: Resources, room: Resources) -> Optional[int]:
    """Give the fewest machines of room that hold demand beyond spare, on the scarcest resource; None when none do."""
    needed = 0
    for resource, amount in demand.items():
        left = amount - spare.get(resource, 0)
        if left <= 0:
            continue
        each = room.get(resource, 0)
        if each <= 0:
            # No number of machines without room for a resource holds a demand for it.
            return None
        needed = max(needed, -(-left // each))
    return needed


def lower_bound(staying: float, needed: int, offer: Offer) -> float:
    """Give the least that needed machines of an offer can cost beside what stays."""
    return round(staying + needed * offer.rate.month, 6)


# ---------------------------------------------------------------- one part's search


class PartSearch:
    """One part's search: single types, then mixes from the cheaper of the part as it is and the cheapest of them."""

    def __init__(self, state: ClusterState, part: Part, search: Search) -> None:
        """Search part, as state has it, among search's offers."""
        self._state = state
        self._part = part
        self._search = search
        self._today = tuple(machine for machine in state.machines if part.has(machine))
        self._sides = sides(state, self._today)
        self._machines = {machine.name: machine for machine in state.machines}
        self._stays = {placed.machine.name for placed in self._sides.fixed}
        self._overheads = overheads(state)
        self._daemons = daemons_of(state)
        overhead = self._overheads[ONE_POOL.id]
        self._ports = overhead.ports
        self._offers = tuple(
            offer
            for offer in search.offers
            if all(amount <= offer.allocatable.get(key, 0) for key, amount in overhead.requests.items())
        )
        self._rooms = {
            offer.machine_type: {
                key: amount - overhead.requests.get(key, 0) for key, amount in offer.allocatable.items()
            }
            for offer in self._offers
        }
        # A cluster with System machines keeps one. A new pool may be a System one when it is regular; where no new one
        # may be, and the part has the only ones, the cheapest of them stays, unless one does already.
        system = any(machine.system for machine in state.machines)
        self._makes_system = system and search.made.system and part.capacity is Capacity.REGULAR
        self._keeps_system = system and not any(machine.system for machine in self._sides.others)
        kept = [machine for machine in self._today if machine.system]
        if self._keeps_system and not search.made.system and self._stays.isdisjoint(each.name for each in kept):
            self._stays.add(min(kept, key=lambda each: (fleet_month([each]), each.name)).name)
        numbers = [int(machine.name.split("/")[1]) for machine in state.machines if machine.pool == ONE_POOL.id]
        self._number = 1 + max(numbers, default=0)
        self._named = any(not TYPE_NAME_LABELS.isdisjoint(pod.reads) for pod in self._sides.moving)
        self._alike = self._rule_groups()
        self._sizes = self._size_groups()
        self._taken: Dict[Hashable, Mapping[str, FrozenSet[str]]] = {}
        self._misfit: Dict[str, FrozenSet[str]] = {}
        self._work = 0
        self._packings = 0

    def best(self) -> Optional[Outcome]:
        """Give the cheapest way the search finds to hold the part's pods, when it costs less than the part does."""
        where = {pod.key: pod.node for pod in self._sides.moving}
        today = Outcome(cost_of(self._today), self._today, where, frozenset())
        best = self._cheapest(self._singles(), today)
        while True:
            mix = self._cheapest(self._mixes(best), best)
            if mix is best:
                return None if best is today else best
            best = mix

    def _cheapest(self, tries: Iterable[Try], base: Outcome) -> Outcome:
        """Run the tries that may cost less than the cheapest found; give it, or base when none costs less than that."""
        best = base
        for each in sorted(tries, key=lambda item: item.order):
            if each.lower >= best.cost:
                continue
            if self._work >= WORK:
                break
            outcome = self._pack(each, base)
            if outcome is not None and outcome.cost < best.cost and self._keeps_spread(base, outcome):
                best = outcome
        return best

    def _keeps_spread(self, base: Outcome, outcome: Outcome) -> bool:
        """Tell whether the spread of the pods that stay where base has them holds as it did."""
        others = self._sides.others
        before, after = (moved(self._state, (*others, *each.machines), each.where) for each in (base, outcome))
        return keeps_spread(before, after, outcome.placed)

    # -------------------------------------------------------- single types

    def _singles(self) -> Iterator[Try]:
        """Give each offer that may hold the pods it can take with new machines of its type."""
        for stuck, offers in self._by_misfits(self._offers).items():
            yield from self._moving(self._without(stuck), offers)
            # What is tied to the part's architecture needn't keep every machine it is on today.
            if stuck and self._search.made.architecture != self._part.architecture:
                gathered = self._gathered(stuck)
                if gathered is not None:
                    yield from self._moving(gathered, offers)

    def _moving(self, split: Split, offers: Sequence[Offer]) -> Iterator[Try]:
        """Give each offer that may hold a split's pods, beside the room on its opened machines."""
        demand, spare, kept = demand_of(split.pods), self._spare(split), fleet_month(split.opened)
        for offer in front(offers):
            needed = machines_needed(demand, spare, self._rooms[offer.machine_type])
            if needed is not None:
                yield Try(0, lower_bound(kept, needed, offer), offer, needed, lambda: split)

    def _without(self, stuck: FrozenSet[str]) -> Split:
        """Split the part: the stuck pods, and those that don't move, stay on their machines, which may take more."""
        pods = self._sides.moving
        staying = tuple(Placed(pod, self._machines[pod.node]) for pod in pods if pod.key in stuck)
        names = self._stays.union(placed.machine.name for placed in staying)
        opened = tuple(machine for machine in self._today if machine.name in names)
        return Split(tuple(pod for pod in pods if pod.key not in stuck), opened, (), staying, False)

    def _gathered(self, stuck: FrozenSet[str]) -> Optional[Split]:
        """Split the part with the stuck pods on as few of its machines as hold them; None when that can't be found.

        One that has to be beside another pod stays on its machine: that pod may be one that moves.
        """
        pods = [pod for pod in self._sides.moving if pod.key in stuck]
        kept = tuple(Placed(pod, self._machines[pod.node]) for pod in pods if pod.source.affinity)
        free = tuple(pod for pod in pods if not pod.source.affinity)
        names = self._stays.union(placed.machine.name for placed in kept)
        demand = demand_of(free)
        ranked = sorted(
            self._today, key=lambda each: per_share(each, empty_room(each, self._overheads[each.pool]).free, demand)
        )
        job = Job(
            pods=free,
            homes={pod.key: self._machines[pod.node] for pod in free},
            fixed=(*self._sides.fixed, *kept),
            opened=tuple(machine for machine in ranked if machine.name in names),
            candidates=tuple(machine for machine in ranked if machine.name not in names),
            templates=(),
            others=self._sides.others,
            overheads=self._overheads,
            daemons=self._daemons,
        )
        packing = self._packed(job, len(job.candidates))
        if packing is None:
            return None
        on = {machine.name: machine for machine in packing.machines}
        staying = (*kept, *(Placed(pod, on[packing.where[pod.key]]) for pod in free))
        moving = tuple(pod for pod in self._sides.moving if pod.key not in stuck)
        return Split(moving, packing.machines, (), staying, True)

    def _spare(self, split: Split) -> Dict[str, int]:
        """Total the room a split's opened machines have left after the pods that stay on them."""
        taken: Dict[str, Dict[str, int]] = {}
        for placed in (*self._sides.fixed, *split.staying):
            taken[placed.machine.name] = added(taken.get(placed.machine.name, {}), placed.pod.request)
        total: Dict[str, int] = {}
        for machine in split.opened:
            free = empty_room(machine, self._overheads[machine.pool]).free
            used = taken.get(machine.name, {})
            # A machine may hold more than its room; it takes nothing from the others'.
            total = added(total, {key: max(0, amount - used.get(key, 0)) for key, amount in free.items()})
        return total

    # -------------------------------------------------------- mixes

    def _mixes(self, base: Outcome) -> Iterator[Try]:
        """Give, for each k, each offer that may hold the pods of base's k least-full machines with machines of it."""
        on: Dict[str, List[Pod]] = {}
        for pod in self._sides.moving:
            on.setdefault(base.where[pod.key], []).append(pod)
        used = {name: demand_of(pods) for name, pods in on.items()}
        ordered = self._least_full(base, used)
        for stuck, offers in self._by_misfits(self._uncovered(ordered)).items():
            movable = [each for each in ordered if stuck.isdisjoint(pod.key for pod in on.get(each.name, ()))]
            if len(movable) == len(base.machines):
                # To empty them all would be a single type again.
                movable.pop()
            kept, demand, leading = base.cost, demand_of(()), front(offers)
            for k, machine in enumerate(movable, start=1):
                kept -= fleet_month([machine])
                demand = added(demand, used.get(machine.name, {}))
                for offer in leading:
                    needed = machines_needed(demand, {}, self._rooms[offer.machine_type])
                    if needed is not None:
                        split = partial(emptied, base, movable, k, on)
                        yield Try(k, lower_bound(kept, needed, offer), offer, needed, split)

    def _least_full(self, base: Outcome, used: Mapping[str, Resources]) -> List[Machine]:
        """Order the machines that may be emptied, least full first by their pods' largest share of their room."""

        def fullness(index: int) -> Tuple[float, int]:
            machine = base.machines[index]
            room = empty_room(machine, self._overheads[machine.pool]).free
            return (largest_share(used.get(machine.name, {}), room), -index)

        ordered = [base.machines[index] for index in sorted(range(len(base.machines)), key=fullness)]
        return [machine for machine in ordered if machine.name not in self._stays]

    def _uncovered(self, movable: Sequence[Machine]) -> List[Offer]:
        """Give the offers that the types of the movable machines don't all cover: the others hold no pod better."""
        named = {offer.machine_type: offer for offer in self._offers}
        held = [named.get(kind) for kind in {machine.machine_type or "" for machine in movable}]
        return [offer for offer in self._offers if not all(each is not None and covers(each, offer) for each in held)]

    # -------------------------------------------------------- one packing

    def _pack(self, each: Try, base: Outcome) -> Optional[Outcome]:
        """Pack a try's pods onto its opened machines and new ones of its offer, as long as no uncounted cost grows.

        A pod that finds no machine keeps the one it has in base. None when one grows, or it takes too many rounds.
        """
        self._packings += 1
        split, offer = each.split(), each.offer
        running = {machine.name: machine for machine in base.machines}
        job = Job(
            pods=split.pods,
            homes={pod.key: running[base.where[pod.key]] for pod in split.pods},
            fixed=(*self._sides.fixed, *split.staying),
            opened=split.opened,
            candidates=(),
            templates=self._templates(offer, split.pods),
            others=(*self._sides.others, *split.closed),
            overheads=self._overheads,
            daemons=self._daemons,
        )
        packing = self._packed(job, each.needed)
        if packing is not None and self._lacks_system((*split.closed, *packing.machines)):
            zone = next(zone for zone in self._search.zones if zone.name in offer.zones)
            job = replace(job, opened=(*job.opened, self._machine(offer, zone)))
            packing = self._packed(job, each.needed)
        if packing is None or (split.gathered and packing.rounds > 1):
            return None
        machines = (*split.closed, *packing.machines)
        if grows(machines, self._today):
            return None
        where = {**{placed.pod.key: placed.machine.name for placed in split.staying}, **packing.where}
        return Outcome(cost_of(machines), machines, where, packing.placed)

    def _packed(self, job: Job, needed: int) -> Optional[Packing]:
        """Pack a job that needs so many new machines, and count the checks it makes."""
        packing = pack(job)
        self._work += checks(job, packing, len(job.opened) + needed)
        return packing

    def _lacks_system(self, machines: Sequence[Machine]) -> bool:
        """Tell whether the part's machines leave the cluster without the System machine it keeps."""
        return self._keeps_system and not any(machine.system for machine in machines)

    def _templates(self, offer: Offer, pods: Sequence[Pod]) -> Tuple[Machine, ...]:
        """Give the machine new ones of the offer are made after, in each zone where one may take one of the pods."""
        taken = self._takes(offer)
        zones = {zone for found in {taken[pod.key] for pod in pods} for zone in found}
        return tuple(self._machine(offer, zone) for zone in self._search.zones if zone.name in zones)

    def _machine(self, offer: Offer, zone: Zone) -> Machine:
        """Give a new machine of the offer in zone."""
        name = f"{NEW}/{self._number}/{offer.machine_type}/{zone.name}/{self._packings}"
        named = {HOSTNAME: name, TYPE_LABEL: offer.machine_type, BETA_TYPE_LABEL: offer.machine_type}
        return Machine(
            name=name,
            pool=ONE_POOL.id,
            machine_type=offer.machine_type,
            capacity=self._part.capacity,
            zone=zone.name,
            labels={**zone.labels, **named},
            taints=self._search.taints,
            allocatable=offer.allocatable,
            attach=offer.attach,
            gives=offer.zones.get(zone.name, frozenset()),
            system=self._makes_system,
            rate=offer.rate,
            unsure=zone.unsure,
        )

    # -------------------------------------------------------- what an offer can't take

    def _by_misfits(self, offers: Sequence[Offer]) -> Dict[FrozenSet[str], List[Offer]]:
        """Group offers by the moving pods that fit none of their new machines."""
        groups: Dict[FrozenSet[str], List[Offer]] = {}
        for offer in offers:
            groups.setdefault(self._misfits(offer), []).append(offer)
        return groups

    def _misfits(self, offer: Offer) -> FrozenSet[str]:
        """Name the moving pods that an empty new machine of the offer takes in none of its zones."""
        if offer.machine_type not in self._misfit:
            machine = self._machine(offer, self._search.zones[0])
            room = empty_room(machine, self._overheads[machine.pool])
            large = {
                pod.key
                for pods in self._sizes
                if not (resources_fit(pods[0].request, room) and attach_fits(pods[0].volumes, offer.attach, room))
                for pod in pods
            }
            nowhere = {key for key, zones in self._takes(offer).items() if not zones}
            self._misfit[offer.machine_type] = frozenset(large | nowhere)
        return self._misfit[offer.machine_type]

    def _takes(self, offer: Offer) -> Mapping[str, FrozenSet[str]]:
        """Give, for each moving pod, the zones where a new machine of the offer takes it, whatever room it has.

        Offers of the same zones and disks take the same pods, unless a pod reads the name of its machine's type.
        """
        key = (frozenset(offer.zones.items()), offer.machine_type if self._named else "")
        if key not in self._taken:
            made = [self._machine(offer, zone) for zone in self._search.zones]
            found = [(pods, self._zones(pods[0], offer, made)) for pods in self._alike]
            self._taken[key] = {pod.key: zones for pods, zones in found for pod in pods}
        return self._taken[key]

    def _zones(self, pod: Pod, offer: Offer, made: Sequence[Machine]) -> FrozenSet[str]:
        """Give the zones where one of made, a new machine in each zone, takes the pod, whatever room it has.

        A pod that spreads over more than machines goes nowhere unless the offer is in every domain the pod may run in,
        since an emptied domain comes back when the next pod has to spread.
        """
        free = not host_ports(pod.source) & self._ports
        reach = [machine for machine in made if free and allows(machine, pod)]
        found = [machine for machine in reach if machine.zone in offer.zones and pod.needs <= machine.gives]
        for item in pod.source.spread:
            if item.when_unsatisfiable == DO_NOT_SCHEDULE and item.topology_key != HOSTNAME:
                domains = {machine.labels.get(item.topology_key) for machine in reach}
                if domains - {machine.labels.get(item.topology_key) for machine in found}:
                    return frozenset()
        return frozenset(machine.zone for machine in found)

    def _rule_groups(self) -> List[List[Pod]]:
        """Group the moving pods by the rules that no other pod changes, room aside."""
        groups: Dict[Hashable, List[Pod]] = {}
        for pod in self._sides.moving:
            source = pod.source
            spread = {item.topology_key for item in source.spread if item.when_unsatisfiable == DO_NOT_SCHEDULE}
            reach = tuple(volume.node_affinity for volume in pod.volumes)
            own = (frozenset(source.node_selector.items()), source.node_affinity, source.tolerations, reach)
            key = (own, pod.reads, pod.needs, host_ports(source), frozenset(spread))
            groups.setdefault(key, []).append(pod)
        return list(groups.values())

    def _size_groups(self) -> List[List[Pod]]:
        """Group the moving pods by what they request and how many volumes of each driver they have."""
        groups: Dict[Hashable, List[Pod]] = {}
        for pod in self._sides.moving:
            volumes = frozenset((volume.driver, volume.name) for volume in pod.volumes)
            drivers = tuple(sorted(driver or "" for driver, _ in volumes))
            groups.setdefault((frozenset(pod.request.items()), drivers), []).append(pod)
        return list(groups.values())


def emptied(base: Outcome, movable: Sequence[Machine], k: int, on: Mapping[str, Sequence[Pod]]) -> Split:
    """Split a part held as base has it: the pods on the first k movable machines leave them, and the rest stays."""
    leaving = movable[:k]
    names = {machine.name for machine in leaving}
    closed = tuple(machine for machine in base.machines if machine.name not in names)
    staying = tuple(Placed(pod, machine) for machine in closed for pod in on.get(machine.name, ()))
    return Split(tuple(pod for machine in leaving for pod in on.get(machine.name, ())), (), closed, staying, False)
