"""Packing: pods onto as few machines of a set as hold them, in rounds; a pod that finds no machine stays on its own.

A round places the pods that other pods limit first, then the largest. Its first pass places each pod on the first
opened machine where the checker passes, and opens one more machine when none does, taking the zones in turn; in spread,
a machine that waits to open counts as a zone, and not yet as a machine. Its second pass places every pod again against
that set alone, so spread and anti-affinity count every machine of the set and no other, and runs again until it opens
none. The pods a round finds no machine for stay on their machines, which stay in the set, and the next round packs the
rest from the start. A machine the last round leaves with no pod is dropped.
"""

from dataclasses import dataclass, replace
from typing import AbstractSet, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from zoorik.kubectl.objects import DO_NOT_SCHEDULE
from zoorik.kubernetes.model import Machine, Pod, Resources
from zoorik.kubernetes.placement import (
    HOSTNAME,
    Board,
    Daemons,
    Mark,
    Overhead,
    Placed,
    Term,
    empty_room,
    largest,
    mark_of,
    marks,
    selects_namespaces_by_label,
    term_of,
)

# The most rounds one packing runs; one that needs more isn't applied.
ROUNDS = 100
# What placing a pod on a packing's board costs, in checks of a pod against a machine.
PLACING = 40


@dataclass(frozen=True)
class Job:
    """What one packing places, and the machines and pods it works among."""

    pods: Tuple[Pod, ...]
    # Each pod's machine now, by pod key: the pod stays there when it finds no other.
    homes: Mapping[str, Machine]
    # Pods that stay where they are: those of the other pools, and those that keep their node.
    fixed: Tuple[Placed, ...]
    # The machines in the set from the start: those that keep a pod on its node.
    opened: Tuple[Machine, ...]
    # The machines that may open, cheapest per share of the pods' demand first.
    candidates: Tuple[Machine, ...]
    # Machines that new ones are made after, as many as the pods need: one for each zone.
    templates: Tuple[Machine, ...]
    # The cluster's other machines, which stay as they are and count in spread.
    others: Tuple[Machine, ...]
    overheads: Mapping[str, Overhead]
    daemons: Daemons


@dataclass(frozen=True)
class Packing:
    """A packing that holds every pod: the set's machines, each pod's machine by pod key, and the rounds it took."""

    machines: Tuple[Machine, ...]
    where: Mapping[str, str]
    # The pods it placed; the others stay on their machines.
    placed: FrozenSet[str]
    rounds: int


def largest_share(request: Resources, room: Resources) -> float:
    """Give a request's largest share of a machine's room, over the resources the room has."""
    return max((amount / room[key] for key, amount in request.items() if room.get(key, 0) > 0), default=0.0)


def limited(pod: Pod) -> bool:
    """Tell whether other pods limit where the pod may go: by its anti-affinity, or by a spread it must keep."""
    return bool(pod.source.anti_affinity) or spreads(pod)


def spreads(pod: Pod) -> bool:
    """Tell whether the pod must keep a spread."""
    return any(constraint.when_unsatisfiable == DO_NOT_SCHEDULE for constraint in pod.source.spread)


def by_mark(pods: Sequence[Pod]) -> Dict[Mark, List[Pod]]:
    """Group pods by the marks they are kept under, in their order."""
    marked: Dict[Mark, List[Pod]] = {}
    for pod in pods:
        for mark in marks(pod.source):
            marked.setdefault(mark, []).append(pod)
    return marked


def order(pods: Sequence[Pod], room: Resources) -> List[Pod]:
    """Order pods for packing: limited ones first, then by largest share of room, then name; affinity after targets.

    A pod's targets are the other pods that match all of its affinity terms. Pods whose targets wait on each other go
    in the same order.
    """
    waiting = sorted(pods, key=lambda pod: (not limited(pod), -largest_share(pod.request, room), pod.key))
    marked = by_mark(waiting)
    matching: Dict[Tuple[Term, ...], FrozenSet[str]] = {}
    targets: Dict[str, FrozenSet[str]] = {}
    for pod in waiting:
        if pod.source.affinity:
            terms = tuple(term_of(item, pod.source) for item in pod.source.affinity)
            if terms not in matching:
                beside = marked.get(mark_of(terms[0].selector), ())
                matching[terms] = frozenset(
                    other.key for other in beside if all(term.covers(other.source) for term in terms)
                )
            targets[pod.key] = matching[terms] - {pod.key}
    done: Set[str] = set()
    ordered: List[Pod] = []
    while waiting:
        ready = next((index for index, pod in enumerate(waiting) if targets.get(pod.key, frozenset()) <= done), 0)
        pod = waiting.pop(ready)
        ordered.append(pod)
        done.add(pod.key)
    return ordered


class Opener:
    """Opens machines zone by zone: each opening starts at the zone after the one the last opened in."""

    def __init__(self, candidates: Sequence[Machine], templates: Sequence[Machine]) -> None:
        """Open from candidates, in their order within each zone, and then machines made after templates."""
        self._waiting = list(candidates)
        self._templates = tuple(templates)
        self._zones = sorted({machine.zone for machine in (*candidates, *templates)})
        self._next = 0
        self._made = 0

    def open(self, fits: Callable[[Machine], bool]) -> Optional[Machine]:
        """Open the first waiting machine that fits, or make one, from the next zone on; None when none fits."""
        for step in range(len(self._zones)):
            index = (self._next + step) % len(self._zones)
            machine = self._open_in(self._zones[index], fits)
            if machine is not None:
                self._next = index + 1
                return machine
        return None

    def _open_in(self, zone: str, fits: Callable[[Machine], bool]) -> Optional[Machine]:
        """Open the zone's first waiting machine that fits, or make one after its template when that fits."""
        machine = next((each for each in self._waiting if each.zone == zone and fits(each)), None)
        if machine is not None:
            self._waiting.remove(machine)
            return machine
        template = next((each for each in self._templates if each.zone == zone and fits(each)), None)
        if template is None:
            return None
        self._made += 1
        name = f"{template.name}/{self._made}"
        return replace(template, name=name, labels={**template.labels, HOSTNAME: name})


def pack(job: Job) -> Optional[Packing]:
    """Pack the job's pods onto as few machines as hold them; None when that takes more than ROUNDS rounds."""
    room: Dict[str, int] = {}
    for machine in (*job.opened, *job.candidates, *job.templates):
        room = largest(room, empty_room(machine, job.overheads[machine.pool]).free)
    pods = order(job.pods, room)
    stuck: List[Pod] = []
    for rounds in range(1, ROUNDS + 1):
        attempt = Round(job, pods, stuck)
        found = attempt.run()
        if not found:
            placed = frozenset(pod.key for pod in pods) - {pod.key for pod in stuck}
            return Packing(attempt.machines(), attempt.where, placed, rounds)
        stuck += found
    return None


def checks(job: Job, packing: Optional[Packing], machines: int) -> int:
    """Count the checks of a pod against a machine that packing a job took, with so many machines to pack onto."""
    rounds = ROUNDS if packing is None else packing.rounds
    return rounds * (PLACING * (len(job.pods) + len(job.fixed)) + len(job.pods) * machines)


class Round:
    """One round of a packing: the pods that the rounds before found no machine for stay on their machines."""

    def __init__(self, job: Job, pods: Sequence[Pod], stuck: Sequence[Pod]) -> None:
        """Place pods, in their order, all but the stuck ones."""
        staying = {pod.key for pod in stuck}
        opened = {machine.name: machine for machine in job.opened}
        homes = sorted((job.homes[pod.key] for pod in stuck), key=lambda machine: machine.name)
        opened.update((machine.name, machine) for machine in homes)
        self._job = job
        self._pods = [pod for pod in pods if pod.key not in staying]
        self._fixed = [*job.fixed, *(Placed(pod, job.homes[pod.key]) for pod in stuck)]
        self._opened = list(opened.values())
        self._opener = Opener(job.candidates, job.templates)
        # Where each pod of the job is, once the round has placed them all.
        self.where = {pod.key: job.homes[pod.key].name for pod in stuck}

    def run(self) -> List[Pod]:
        """Place every pod; give the pods that must stay on their machines instead, none when all are placed."""
        waiting = [*self._job.candidates, *self._job.templates]
        board = self._board([*self._opened, *waiting], {machine.name for machine in waiting})
        found = companions(board, self._fixed, self._pods, self._job.homes) or self._place_all(board)
        while not found:
            before = len(self._opened)
            board = self._board(self._opened, frozenset())
            found = self._place_all(board)
            if not found and len(self._opened) == before:
                self.where.update((pod.key, board.where[pod.key]) for pod in self._pods)
                break
        return found

    def machines(self) -> Tuple[Machine, ...]:
        """Give the set: the machines in it from the start, and those that hold a pod."""
        used = {*self.where.values(), *(machine.name for machine in self._job.opened)}
        return tuple(machine for machine in self._opened if machine.name in used)

    def _board(self, machines: Sequence[Machine], waiting: AbstractSet[str]) -> Board:
        """Make a pass's board over machines and the cluster's others, with the pods that stay placed."""
        job = self._job
        board = Board((*job.others, *machines), job.overheads, waiting)
        for machine in (*job.others, *machines, *job.candidates, *job.templates):
            board.start(machine, job.daemons)
        for machine in self._opened:
            board.open(machine)
        for placed in self._fixed:
            board.place(placed.pod, placed.machine)
        return board

    def _place_all(self, board: Board) -> List[Pod]:
        """Place each pod on the first opened machine it fits, or on one more; give those that fit none."""
        return [pod for pod in self._pods if not self._place(board, pod)]

    def _place(self, board: Board, pod: Pod) -> bool:
        """Place one pod, opening a machine for it when it fits no opened one; False when no machine takes it."""
        rules = board.rules(pod)
        machine = next((each for each in self._opened if board.fits(pod, each, rules)), None)
        if machine is None:
            machine = self._opener.open(lambda each: board.fits(pod, each, rules))
            if machine is None:
                return False
            self._opened.append(machine)
            board.add(machine)
            board.start(machine, self._job.daemons)
            board.open(machine)
        board.place(pod, machine)
        return True


def companions(board: Board, fixed: Sequence[Placed], pods: Sequence[Pod], homes: Mapping[str, Machine]) -> List[Pod]:
    """Give the moving pods that stay beside a pod that stays, so that its required affinity still holds.

    In each domain where no staying pod meets it, the first pod by name that does stays. Where the affinity selects
    namespaces by label, which the run doesn't read, every pod it may mean stays.
    """
    found: Dict[str, Pod] = {}
    marked = by_mark(sorted(pods, key=lambda pod: pod.key))
    for placed in (each for each in fixed if each.pod.source.affinity):
        source, labels = placed.pod.source, placed.machine.labels
        unsure = selects_namespaces_by_label(source)
        terms = tuple(term_of(item, source) for item in source.affinity)
        met = board.affinity(source, placed.machine).pairs
        for key in sorted({term.key for term in terms} & labels.keys()):
            if unsure or (key, labels[key]) not in met:
                beside = [
                    pod
                    for pod in marked.get(mark_of(terms[0].selector), ())
                    if homes[pod.key].labels.get(key) == labels[key] and all(term.covers(pod.source) for term in terms)
                ]
                found.update((pod.key, pod) for pod in (beside if unsure else beside[:1]))
    return list(found.values())
