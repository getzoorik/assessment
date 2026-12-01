"""Packing: the order pods go in, the machines that open, and the pods that find none."""

import unittest
from dataclasses import replace
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest import mock

from tests.unit.fleet import api_pod, machine, placed, taint
from zoorik.kubectl.objects import AffinityTerm, LabelSelector, SpreadConstraint, Toleration
from zoorik.kubernetes import packing
from zoorik.kubernetes.model import ONE_POOL, Machine, Pod
from zoorik.kubernetes.packing import Job, Opener, Packing, companions, largest_share, order, pack
from zoorik.kubernetes.placement import HOSTNAME, ZONE_LABEL, Board, Daemons, Overhead, Placed

NONE = Overhead({}, frozenset(), {})
NO_DAEMONS = Daemons({}, (), frozenset())
ROOM = {"cpu": 4000, "memory": 16 * 2**30, "pods": 110}


def term(app: str, key: str = HOSTNAME, namespaces: Optional[LabelSelector] = None) -> AffinityTerm:
    """Make a term that selects the pods labelled app, in its pod's namespace or in those namespaces selects."""
    return AffinityTerm(LabelSelector({"app": app}, ()), (), namespaces, key, (), ())


def app(name: str, node: str, cpu: int = 100, **changes: Any) -> Pod:
    """Place a pod of an app on node: its name, less the number after the last dash, is the app's label."""
    return placed(api_pod(name, cpu, labels={"app": name.rpartition("-")[0] or name}, **changes), node)


def packed(pods: Sequence[Pod], machines: Sequence[Machine], **changes: Any) -> Packing:
    """Pack pods, each on its machine now, onto as few of machines as hold them."""
    by_name = {each.name: each for each in machines}
    homes = {pod.key: by_name[pod.node] for pod in pods}
    job = Job(tuple(pods), homes, (), (), tuple(machines), (), (), {"node pool apps": NONE}, NO_DAEMONS)
    found = pack(replace(job, **changes))
    assert found is not None
    return found


def where(found: Packing) -> Dict[str, str]:
    """Give each pod's machine, by pod name."""
    return {key.rpartition("/")[2]: name for key, name in found.where.items()}


def names(found: Packing) -> List[str]:
    """Name a packing's machines."""
    return [each.name for each in found.machines]


class OrderTest(unittest.TestCase):
    """The pods that other pods limit first, then the largest, and a pod with required affinity after its targets."""

    def ordered(self, *pods: Pod) -> List[str]:
        """Name pods in the order they go in."""
        return [pod.source.name for pod in order(pods, ROOM)]

    def test_the_largest_share_of_a_machine_goes_first(self) -> None:
        """A pod's size is its largest share of the room, over every resource the room has; a tie goes by name."""
        self.assertEqual(largest_share({"cpu": 1000, "memory": 1024, "gpu": 1}, {"cpu": 4000, "memory": 2048}), 0.5)
        self.assertEqual(self.ordered(app("b", "m1"), app("a", "m1"), app("c", "m1", 2000)), ["c", "a", "b"])

    def test_a_pod_that_others_limit_goes_before_a_larger_one(self) -> None:
        """Anti-affinity and a spread it must keep limit a pod; a spread it would like to keep doesn't."""
        kept, liked = (
            SpreadConstraint(1, HOSTNAME, action, LabelSelector({"app": "web"}, ()), None, None, None, ())
            for action in ("DoNotSchedule", "ScheduleAnyway")
        )
        limited = [app("web-1", "m1", spread=(liked, kept)), app("guard-1", "m1", 200, anti_affinity=(term("web"),))]
        free = [app("big-1", "m1", 3000), app("web-2", "m1", 1000, spread=(liked,))]
        self.assertEqual(self.ordered(*free, *limited), ["guard-1", "web-1", "big-1", "web-2"])

    def test_a_pod_with_required_affinity_goes_after_its_targets(self) -> None:
        """The follower is the largest, and each guard goes first, but the follower needs every cache placed."""
        follower = app("follower", "m1", 3000, affinity=(term("cache"),), anti_affinity=(term("guard"),))
        guard = app("guard-1", "m1", 500, anti_affinity=(term("guard"),))
        caches = [app("cache-1", "m1"), app("cache-2", "m1", 300)]
        self.assertEqual(self.ordered(follower, *caches, guard), ["guard-1", "cache-2", "cache-1", "follower"])

    def test_a_target_matches_every_term(self) -> None:
        """The follower needs a pod that is both a cache and large: cache-1 alone is, so it goes before cache-2."""
        large = replace(term("cache"), label_selector=LabelSelector({"size": "large"}, ()))
        follower = app("follower", "m1", 3000, affinity=(term("cache"), large))
        both = placed(api_pod("cache-1", 300, labels={"app": "cache", "size": "large"}), "m1")
        self.assertEqual(self.ordered(follower, both, app("cache-2", "m1")), ["cache-1", "follower", "cache-2"])

    def test_pods_whose_targets_wait_on_each_other_go_in_the_same_order(self) -> None:
        """Left needs right and right needs left: the larger goes first. A pod isn't its own target."""
        left, right = (
            app("left", "m1", 100, affinity=(term("right"),)),
            app("right", "m1", 200, affinity=(term("left"),)),
        )
        alone = app("alone", "m1", 50, affinity=(term("alone"),))
        self.assertEqual(self.ordered(alone, left, right), ["alone", "right", "left"])


class OpenerTest(unittest.TestCase):
    """Machines open zone by zone."""

    def opened(self, opener: Opener, number: int) -> List[Optional[str]]:
        """Open number machines, and name each, or None when there is none."""
        found = [opener.open(lambda _: True) for _ in range(number)]
        return [None if each is None else each.name for each in found]

    def test_each_opening_starts_at_the_zone_after_the_last(self) -> None:
        """Two machines in each of two zones open a, c, b, d: the zones in turn."""
        machines = [machine("a", "zone-1"), machine("b", "zone-1"), machine("c", "zone-2"), machine("d", "zone-2")]
        self.assertEqual(self.opened(Opener(machines, ()), 5), ["a", "c", "b", "d", None])

    def test_three_zones_take_turns_and_one_with_none_to_open_is_passed_over(self) -> None:
        """Zone 1 has three machines, zone 2 one and zone 3 two: a in zone 1, c in 2, d in 3, b in 1, e in 3, f in 1."""
        zones = {"a": "zone-1", "b": "zone-1", "f": "zone-1", "c": "zone-2", "d": "zone-3", "e": "zone-3"}
        opener = Opener([machine(name, zone) for name, zone in zones.items()], ())
        self.assertEqual(self.opened(opener, 7), ["a", "c", "d", "b", "e", "f", None])

    def test_a_machine_is_made_when_none_that_waits_in_its_zone_fits(self) -> None:
        """Zone 1 has a, then made ones; zone 2 made ones alone. Each has its template's name and its own number."""
        templates = [machine("new-1", "zone-1"), machine("new-2", "zone-2")]
        opener = Opener([machine("a", "zone-1")], templates)
        self.assertEqual(self.opened(opener, 4), ["a", "new-2/1", "new-1/2", "new-2/3"])
        made = opener.open(lambda each: each.zone == "zone-2")
        self.assertEqual(
            made, replace(machine("new-2", "zone-2"), name="new-2/4", labels=machine("new-2/4", "zone-2").labels)
        )
        self.assertIsNone(opener.open(lambda each: each.zone == "zone-3"))


class PackTest(unittest.TestCase):
    """What a packing holds, and what it keeps."""

    def test_as_many_machines_are_made_as_the_pods_need(self) -> None:
        """Three pods of 3 cores, and a template in each of two zones: three machines, the zones in turn."""
        pods = [app(f"web-{n}", "m1", 3000) for n in (1, 2, 3)]
        templates = (machine("new-1", "zone-1"), machine("new-2", "zone-2"))
        found = packed(pods, [machine("m1")], candidates=(), templates=templates)
        self.assertEqual(where(found), {"web-1": "new-1/1", "web-2": "new-2/2", "web-3": "new-1/3"})
        self.assertEqual(names(found), ["new-1/1", "new-2/2", "new-1/3"])

    def test_a_made_machine_runs_the_daemonsets_pods_from_the_start(self) -> None:
        """Both replicas need the agent beside them and spread over machines: the first made machine, alone, takes both.

        Had web-2 found no agent there, it would make a second one, and the skew of both on the first would be 2.
        """
        over = SpreadConstraint(1, HOSTNAME, "DoNotSchedule", LabelSelector({"app": "web"}, ()), None, None, None, ())
        pods = [app(f"web-{n}", "m1", affinity=(term("agent"),), spread=(over,)) for n in (1, 2)]
        agent = app("agent", "m1", controller=("DaemonSet", "agent"))
        found = packed(
            pods,
            [machine("m1")],
            candidates=(),
            templates=(machine("new", pool=ONE_POOL.id),),
            overheads={ONE_POOL.id: NONE, "node pool apps": NONE},
            daemons=Daemons({"m1": [agent]}, (agent,), frozenset({agent.workload})),
        )
        self.assertEqual(where(found), {"web-1": "new/1", "web-2": "new/1"})

    def test_a_pod_that_finds_no_machine_stays_and_the_rest_is_packed_again(self) -> None:
        """Nothing holds 5 cores, so big stays on m2, and so does m2; small joins web on m1, and m3 goes."""
        machines = [machine("m1"), machine("m2", allocatable={**ROOM, "cpu": 6000}), machine("m3")]
        pods = [app("big", "m2", 5000), app("web", "m1", 3000), app("small", "m3", 1000)]
        found = packed(pods, machines, candidates=(machines[0], machines[2]))
        self.assertEqual(where(found), {"big": "m2", "small": "m2", "web": "m1"})
        self.assertEqual((names(found), found.rounds), (["m2", "m1"], 2))

    def test_a_pod_that_only_the_second_pass_finds_no_machine_for_stays(self) -> None:
        """Both replicas are placed on m1, the one machine of the first pass that is open; big tolerates and opens m2.

        With m2 among them, which keeps the replicas off, two on m1 are a skew of 2, so web-2 stays on m3, and web-1
        doesn't join it there for the same reason.
        """
        over = SpreadConstraint(1, HOSTNAME, "DoNotSchedule", LabelSelector({"app": "web"}, ()), None, None, None, ())
        machines = [machine("m1"), machine("m2", allocatable={**ROOM, "cpu": 8000}, taints=(taint("big"),))]
        machines.append(machine("m3"))
        pods = [app("web-1", "m1", spread=(over,)), app("web-2", "m3", spread=(over,))]
        pods.append(app("big", "m2", 5000, tolerations=(Toleration("big", "Exists", None, None),)))
        found = packed(pods, machines, candidates=tuple(machines[:2]))
        self.assertEqual((where(found), found.rounds), ({"web-1": "m1", "web-2": "m3", "big": "m2"}, 2))

    def test_a_pod_that_stayed_in_one_round_stays_in_the_next(self) -> None:
        """Nothing holds big's 5 cores, so it stays on m2. Then guard, which must keep away from it in the zone, stays.

        It is on m1, where it was before big's zone was its own. In the third round web joins big, and m3 goes.
        """
        machines = [machine("m1"), machine("m2", allocatable={**ROOM, "cpu": 6000}), machine("m3")]
        guard = app("guard", "m1", 1000, anti_affinity=(term("big", ZONE_LABEL),))
        found = packed(
            [app("big", "m2", 5000), guard, app("web", "m3", 3000)], machines, candidates=(machines[0], machines[2])
        )
        self.assertEqual(where(found), {"big": "m2", "guard": "m1", "web": "m1"})
        self.assertEqual((names(found), found.rounds), (["m1", "m2"], 3))

    def test_a_made_machine_counts_in_spread_once_it_is_made(self) -> None:
        """Three of web (1 core) on at least 2 machines: web-2 makes the second, and web-3 goes with web-1 (1 + 1 - 1).

        App-1 (3 cores) then fits beside web-2, and app-2 (2) beside the two: 8 cores, so two machines of 4.
        """
        over = SpreadConstraint(1, HOSTNAME, "DoNotSchedule", LabelSelector({"app": "web"}, ()), 2, None, None, ())
        pods = [app(f"web-{n}", "m1", 1000, spread=(over,)) for n in (1, 2, 3)]
        pods += [app("app-1", "m1", 3000), app("app-2", "m1", 2000)]
        found = packed(pods, [machine("m1")], candidates=(), templates=(machine("new"),))
        self.assertEqual(names(found), ["new/1", "new/2"])
        self.assertEqual(
            where(found), {"web-1": "new/1", "web-2": "new/2", "web-3": "new/1", "app-1": "new/2", "app-2": "new/1"}
        )

    def test_a_machine_the_second_pass_opens_counts_from_the_first_pod_on(self) -> None:
        """Four of web (1 core), spread over machines, fill new/1 while it is the only one, and app-1 and app-2 new/2.

        The second pass has both machines: web takes 2 cores of each, so app-1 (2.5) makes new/3. Pods may not stay as
        that pass placed them, with two of web on each machine and none on new/3. The next pass puts web-3 on new/3.
        """
        over = SpreadConstraint(1, HOSTNAME, "DoNotSchedule", LabelSelector({"app": "web"}, ()), None, None, None, ())
        pods = [app(f"web-{n}", "m1", 1000, spread=(over,)) for n in (1, 2, 3, 4)]
        pods += [app("app-1", "m1", 2500), app("app-2", "m1", 1500)]
        found = packed(pods, [machine("m1")], candidates=(), templates=(machine("new"),))
        webs = {"web-1": "new/1", "web-2": "new/2", "web-3": "new/3", "web-4": "new/1"}
        self.assertEqual(where(found), {**webs, "app-1": "new/2", "app-2": "new/1"})

    def test_a_packing_of_more_than_the_most_rounds_gives_none(self) -> None:
        """Big stays after the first round, so the packing takes two: with one at the most there is none."""
        machines = [machine("m1"), machine("m2", allocatable={**ROOM, "cpu": 6000})]
        pods, homes = (app("big", "m2", 5000),), {"shop/big": machines[1]}
        job = Job(pods, homes, (), (), (machines[0],), (), (), {"node pool apps": NONE}, NO_DAEMONS)
        with mock.patch.object(packing, "ROUNDS", 1):
            self.assertIsNone(pack(job))
        with mock.patch.object(packing, "ROUNDS", 2):
            self.assertIsNotNone(pack(job))


class CompanionsTest(unittest.TestCase):
    """The moving pods that stay so that a staying pod's required affinity still holds."""

    MACHINES = (machine("m1", "zone-1"), machine("m2", "zone-1"), machine("m3", "zone-2"))

    def beside(self, staying: Sequence[Pod], moving: Sequence[Pod]) -> List[str]:
        """Name the moving pods that stay beside the staying ones."""
        by_name = {each.name: each for each in self.MACHINES}
        fixed = [Placed(pod, by_name[pod.node]) for pod in staying]
        board = Board(self.MACHINES, {"node pool apps": NONE}, frozenset())
        for item in fixed:
            board.place(item.pod, item.machine)
        homes = {pod.key: by_name[pod.node] for pod in moving}
        return [pod.source.name for pod in companions(board, fixed, moving, homes)]

    def test_the_first_by_name_in_its_domain_stays(self) -> None:
        """Q on m1 needs a cache on its machine, or in its zone: cache-2 is the first on m1, cache-1 in zone 1."""
        moving = [
            app("cache-3", "m1"),
            app("cache-2", "m1"),
            app("cache-1", "m2"),
            app("cache-0", "m3"),
            app("a", "m1"),
        ]
        for key, expected in ((HOSTNAME, "cache-2"), (ZONE_LABEL, "cache-1"), ("rack", None)):
            with self.subTest(key):
                found = self.beside([app("q", "m1", affinity=(term("cache", key),))], moving)
                self.assertEqual(found, [] if expected is None else [expected])

    def test_none_stays_when_a_staying_pod_meets_it_or_nothing_there_does(self) -> None:
        """The staying cache-1 on m1 is enough for q; on m3 no pod is one, so q's affinity doesn't hold today."""
        q, cache = app("q", "m1", affinity=(term("cache"),)), app("cache-1", "m1")
        self.assertEqual(self.beside([q, cache], [app("cache-2", "m1")]), [])
        self.assertEqual(self.beside([app("q", "m3", affinity=(term("cache"),))], [app("cache-2", "m1")]), [])

    def test_a_staying_pod_is_not_beside_itself(self) -> None:
        """A cache that needs a cache on its machine has cache-1 there, and not itself; where it is alone none stays."""
        cache = app("cache-0", "m1", affinity=(term("cache"),))
        self.assertEqual(self.beside([cache], [app("cache-1", "m1"), app("cache-2", "m2")]), ["cache-1"])
        self.assertEqual(self.beside([cache], [app("cache-2", "m2")]), [])

    def test_a_pod_must_match_every_term(self) -> None:
        """Q needs a pod that is both a cache and large: cache-1 isn't large."""
        large = replace(term("cache"), label_selector=LabelSelector({"size": "large"}, ()))
        q = app("q", "m1", affinity=(term("cache"), large))
        both = replace(app("cache-2", "m1"), source=api_pod("cache-2", labels={"app": "cache", "size": "large"}))
        self.assertEqual(self.beside([q], [app("cache-1", "m1"), both]), ["cache-2"])

    def test_each_term_has_a_companion_in_its_own_domain(self) -> None:
        """Q needs a cache on its machine and one in its zone: the staying cache-1 on m2 meets the zone's alone."""
        terms = (term("cache"), term("cache", ZONE_LABEL))
        for affinity in (terms, terms[::-1]):
            with self.subTest(affinity):
                staying = [app("q", "m1", affinity=affinity), app("cache-1", "m2")]
                self.assertEqual(self.beside(staying, [app("cache-2", "m1")]), ["cache-2"])

    def test_where_the_namespaces_are_selected_by_label_every_pod_it_may_mean_stays(self) -> None:
        """Any of the pods may be the one in the right namespace, a staying one too; every namespace needs one alone."""
        cases: Tuple[Tuple[LabelSelector, List[str]], ...] = (
            (LabelSelector({"team": "one"}, ()), ["cache-1", "cache-2"]),
            (LabelSelector({}, ()), []),
        )
        moving = [app("cache-1", "m1"), app("cache-2", "m1"), app("cache-3", "m2")]
        for namespaces, expected in cases:
            with self.subTest(namespaces):
                q = app("q", "m1", affinity=(term("cache", namespaces=namespaces),))
                self.assertEqual(self.beside([q, app("cache-0", "m1")], moving), expected)
        self.assertEqual(self.beside([q], moving), ["cache-1"])
