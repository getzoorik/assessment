"""The placement checker: one test for each rule of where Kubernetes would let a pod run."""

import contextlib
import unittest
from dataclasses import replace
from typing import AbstractSet, Any, List, Optional, Sequence
from unittest import mock

from tests.unit.fleet import GIB, api_pod, disk, machine, placed, pool, state, taint
from zoorik.format import MEBIBYTE
from zoorik.kubectl.objects import (
    AffinityTerm,
    Container,
    HostPort,
    InitContainer,
    LabelSelector,
    NodeSelectorTerm,
    OwnerRef,
    PersistentVolume,
    Requirement,
    SpreadConstraint,
    Taint,
    Toleration,
)
from zoorik.kubernetes import placement
from zoorik.kubernetes.catalogue import AZURE_DISK, EBS, PREMIUM, ULTRA
from zoorik.kubernetes.model import ONE_POOL, UNBOUNDED, Machine, Pod
from zoorik.kubernetes.placement import (
    HOSTNAME,
    OS_LABEL,
    ZONE_LABEL,
    Affinity,
    Board,
    Overhead,
    Room,
    Selector,
    bound_to_one_node,
    daemons_of,
    empty_room,
    fits_machine,
    for_any_machine,
    gpu_label,
    mark_of,
    marks,
    overheads,
    pod_request,
    pool_overhead,
    requests_of,
    requirement_holds,
    selects_namespaces_by_label,
    term_of,
    type_label,
)

NONE = Overhead({}, frozenset(), {})
NOTHING: AbstractSet[str] = frozenset()
WEB = LabelSelector({"app": "web"}, ())


def fits(pod: Pod, target: Machine) -> bool:
    """Tell whether pod fits an empty target by the rules that need no other pod."""
    return fits_machine(pod, target, empty_room(target, NONE))


def board(machines: Sequence[Machine], placed_pods: Sequence[Pod] = (), waiting: AbstractSet[str] = NOTHING) -> Board:
    """Make a board over machines, all open but the waiting ones, with pods placed on their nodes."""
    made = Board(machines, {each.pool: NONE for each in machines}, waiting)
    by_name = {each.name: each for each in machines}
    for each in machines:
        if each.name not in waiting:
            made.open(each)
    for pod in placed_pods:
        made.place(pod, by_name[pod.node])
    return made


def allowed(made: Board, pod: Pod, machines: Sequence[Machine]) -> List[str]:
    """Name the machines the board's counted rules allow for pod."""
    rules = made.rules(pod)
    return [each.name for each in machines if made.fits(pod, each, rules)]


def spread(key: str, min_domains: Optional[int] = None, **changes: Any) -> SpreadConstraint:
    """Make a DoNotSchedule constraint of maxSkew 1 over key, for pods labelled app=web."""
    return replace(SpreadConstraint(1, key, "DoNotSchedule", WEB, min_domains, None, None, ()), **changes)


def web(name: str, node: str, constraint: SpreadConstraint, **changes: Any) -> Pod:
    """Place a web replica, labelled app=web, with one spread constraint."""
    return placed(api_pod(name, labels={"app": "web"}, spread=(constraint,), **changes), node)


def term(selector: Optional[LabelSelector], key: str = HOSTNAME, **changes: Any) -> AffinityTerm:
    """Make a required pod affinity or anti-affinity term over key."""
    return replace(AffinityTerm(selector, (), None, key, (), ()), **changes)


class RequestTest(unittest.TestCase):
    """A pod's request as the scheduler counts it."""

    def test_a_pods_request_holds_its_init_phase_sidecars_pod_level_resources_overhead_and_a_slot(self) -> None:
        """Containers and sidecars add up; an init container counts beside the sidecars started before it."""
        source = replace(
            api_pod("job-1", 500, 256 * MEBIBYTE),
            init_containers=(
                InitContainer("shipper", {"cpu": 100}, {}, (), True),
                InitContainer("setup", {"cpu": 900, "memory": 64 * MEBIBYTE}, {}, (), False),
            ),
            overhead={"cpu": 250},
        )
        self.assertEqual(
            pod_request(source, requests_of(source), source.requests),
            {"cpu": 1250, "memory": 256 * MEBIBYTE, "pods": 1},
        )
        sized = replace(source, requests={"cpu": 2000})
        self.assertEqual(pod_request(sized, requests_of(sized), sized.requests)["cpu"], 2250)

    def test_the_huge_pages_a_whole_pod_asks_for_count(self) -> None:
        """Kubernetes lets a pod-level request set CPU, memory and huge pages: 1 GiB of these, for all its containers.

        A machine with 512 MiB of them, or with none, doesn't hold the pod.
        """
        source = api_pod("job-1", 500, 256 * MEBIBYTE, requests={"hugepages-2Mi": GIB})
        pod = placed(source, "m1")
        self.assertEqual(pod.request, {"cpu": 500, "memory": 256 * MEBIBYTE, "hugepages-2Mi": GIB, "pods": 1})
        for pages, held in ((GIB, True), (GIB // 2, False), (0, False)):
            target = machine("m1", allocatable={"cpu": 4000, "memory": GIB, "pods": 110, "hugepages-2Mi": pages})
            self.assertIs(fits(pod, target), held)


class FitTest(unittest.TestCase):
    """The rules that need no other pod."""

    def test_every_requested_resource_must_fit(self) -> None:
        """Memory, pod slots and an extended resource count like CPU does."""
        target = machine("m1", allocatable={"cpu": 4000, "memory": 2 * GIB, "pods": 2, "nvidia.com/gpu": 1})
        self.assertTrue(fits(placed(api_pod("a", 100, GIB), "m1"), target))
        self.assertFalse(fits(placed(api_pod("b", 100, 3 * GIB), "m1"), target))
        gpu = replace(api_pod("c"), containers=(Container("app", {"cpu": 100, "nvidia.com/gpu": 2}, {}, ()),))
        self.assertFalse(fits(placed(gpu, "m1"), target))
        room = Room({"cpu": 4000, "memory": 2 * GIB, "pods": 0}, set())
        self.assertFalse(fits_machine(placed(api_pod("d"), "m1"), target, room))

    def test_a_resource_of_which_a_pod_asks_0_never_refuses_it(self) -> None:
        """A machine whose pods ask for 500m more than it has takes a pod that asks for 0, and none that asks for 1m."""
        room = Room({"cpu": -500, "memory": GIB, "pods": 8}, set())
        for cpu, expected in ((0, True), (1, False)):
            with self.subTest(cpu):
                pod = placed(api_pod("a", cpu, GIB), "m1")
                self.assertEqual(fits_machine(pod, machine("m1"), room), expected)

    def test_attach_limits_count_each_volume_once(self) -> None:
        """A driver that attaches one volume takes a pod whose volume is already attached, and no other."""
        target = machine("m1", attach={AZURE_DISK: 1})
        room = Room(dict(target.allocatable), set(), {AZURE_DISK: {"pv-one"}})
        self.assertTrue(fits_machine(placed(api_pod("a"), "m1", volumes=(disk("pv-one"),)), target, room))
        self.assertFalse(fits_machine(placed(api_pod("b"), "m1", volumes=(disk("pv-two"),)), target, room))

    def test_an_attach_limit_never_refuses_a_pod_that_adds_no_volume(self) -> None:
        """A machine with more disks than its limit takes a pod with none, or with a disk it has, but no new disk."""
        disks = [disk(f"pv-{number}") for number in range(3)]
        target = machine("m1", attach={AZURE_DISK: 1})
        room = Room(dict(target.allocatable), set(), {AZURE_DISK: {"pv-0", "pv-1"}})
        self.assertTrue(fits_machine(placed(api_pod("web"), "m1"), target, room))
        self.assertTrue(fits_machine(placed(api_pod("reader"), "m1", volumes=(disks[0],)), target, room))
        self.assertFalse(fits_machine(placed(api_pod("db"), "m1", volumes=(disks[2],)), target, room))

    def test_a_machine_takes_only_volumes_of_the_drivers_it_has(self) -> None:
        """A machine with one block-storage driver takes no volume of the other's; one with no limit takes any number.

        A volume no CSI driver serves, such as NFS, goes anywhere.
        """
        target = machine("m1", attach={"ebs.csi.eks.amazonaws.com": 27, "efs.csi.aws.com": UNBOUNDED})
        drivers = {"ebs.csi.eks.amazonaws.com": True, EBS: False, "efs.csi.aws.com": True, None: True}
        for driver, expected in drivers.items():
            with self.subTest(driver):
                volumes = tuple(PersistentVolume(f"pv-{n}", driver, None, None, False, "") for n in range(2))
                self.assertEqual(fits(placed(api_pod("a"), "m1", volumes=volumes), target), expected)
        self.assertTrue(fits(placed(api_pod("b"), "m1"), machine("m2")))

    def test_a_machine_takes_only_the_kinds_of_disk_it_gives(self) -> None:
        """A premium disk needs a machine that takes premium disks, and Ultra Disk one that takes both."""
        disks = {
            "standard": disk("pv", "StandardSSD_LRS"),
            "premium": disk("pv", "Premium_LRS"),
            "ultra": disk("pv", "UltraSSD_LRS"),
        }
        takes = {"nothing": (), PREMIUM: (PREMIUM,), ULTRA: (PREMIUM, ULTRA)}
        found = [
            (kind, given)
            for kind, volume in disks.items()
            for given, gives in takes.items()
            if fits(
                placed(api_pod("a"), "m1", volumes=(volume,)),
                machine("m1", attach={AZURE_DISK: 1}, gives=frozenset(gives)),
            )
        ]
        standard = [("standard", "nothing"), ("standard", PREMIUM), ("standard", ULTRA)]
        self.assertEqual(found, [*standard, ("premium", PREMIUM), ("premium", ULTRA), ("ultra", ULTRA)])

    def test_the_node_selector_must_match(self) -> None:
        """A pod that selects a label goes only where the label has that value."""
        pod = placed(api_pod("a", node_selector={"tier": "db"}), "m1")
        self.assertTrue(fits(pod, machine("m1", labels={"tier": "db"})))
        self.assertFalse(fits(pod, machine("m2", labels={"tier": "web"})))

    def test_one_term_of_the_required_node_affinity_must_match(self) -> None:
        """Terms are alternatives, a term's requirements all hold, matchFields names the node; an empty term fails."""
        terms = (
            NodeSelectorTerm((Requirement("tier", "In", ("db",)), Requirement("disk", "Exists", ())), ()),
            NodeSelectorTerm((), (Requirement("metadata.name", "In", ("m3",)),)),
        )
        pod = placed(api_pod("a", node_affinity=terms), "m1")
        self.assertTrue(fits(pod, machine("m1", labels={"tier": "db", "disk": "ssd"})))
        self.assertFalse(fits(pod, machine("m2", labels={"tier": "db"})))
        self.assertTrue(fits(pod, machine("m3")))
        self.assertFalse(fits(placed(api_pod("b", node_affinity=(NodeSelectorTerm((), ()),)), "m1"), machine("m1")))

    def test_each_operator_reads_as_the_api_server_reads_it(self) -> None:
        """NotIn and DoesNotExist hold for a missing label; Gt and Lt compare whole numbers only."""
        self.assertTrue(requirement_holds(Requirement("k", "NotIn", ("a",)), None))
        self.assertTrue(requirement_holds(Requirement("k", "DoesNotExist", ()), None))
        self.assertFalse(requirement_holds(Requirement("k", "In", ("a",)), None))
        self.assertTrue(requirement_holds(Requirement("k", "Gt", ("3",)), "4"))
        self.assertFalse(requirement_holds(Requirement("k", "Lt", ("3",)), "x"))

    def test_gt_and_lt_leave_out_their_own_bound(self) -> None:
        """Of 3, 4 and 5, only 5 is greater than 4 and only 3 is less; a missing label and two bounds are neither."""
        for operator, expected in (("Gt", ["5"]), ("Lt", ["3"])):
            with self.subTest(operator):
                bound = Requirement("k", operator, ("4",))
                self.assertEqual([value for value in "345" if requirement_holds(bound, value)], expected)
                self.assertFalse(requirement_holds(bound, None))
                self.assertFalse(requirement_holds(replace(bound, values=("4", "4")), expected[0]))

    def test_no_schedule_and_no_execute_taints_need_a_toleration(self) -> None:
        """PreferNoSchedule is a preference; Exists tolerates any value; Equal needs the value."""
        pod = placed(api_pod("a"), "m1")
        self.assertTrue(fits(pod, machine("m1", taints=(taint("soft", "PreferNoSchedule"),))))
        self.assertFalse(fits(pod, machine("m2", taints=(taint("gpu", "NoExecute"),))))
        tolerant = placed(api_pod("b", tolerations=(Toleration("gpu", "Exists", None, None),)), "m1")
        self.assertTrue(fits(tolerant, machine("m2", taints=(taint("gpu", "NoExecute", "a100"),))))
        equal = placed(api_pod("c", tolerations=(Toleration("gpu", "Equal", "t4", "NoSchedule"),)), "m1")
        self.assertFalse(fits(equal, machine("m3", taints=(taint("gpu", "NoSchedule", "a100"),))))

    def test_a_toleration_covers_the_taints_its_own_parts_name(self) -> None:
        """No key with Exists covers every taint, no effect every effect, and no value is the empty value."""
        cases = (
            (Toleration(None, "Exists", None, None), taint("gpu", "NoExecute", "a100"), True),
            (Toleration("gpu", "Exists", None, "NoSchedule"), taint("gpu", "NoSchedule"), True),
            (Toleration("gpu", "Exists", None, "NoSchedule"), taint("gpu", "NoExecute"), False),
            (Toleration("db", "Exists", None, None), taint("gpu"), False),
            (Toleration("gpu", None, "a100", None), taint("gpu", "NoSchedule", "a100"), True),
            (Toleration("gpu", None, None, None), Taint("gpu", "", "NoSchedule"), True),
            (Toleration("gpu", None, "", None), Taint("gpu", None, "NoSchedule"), True),
            (Toleration("gpu", "Other", "a100", None), taint("gpu", "NoSchedule", "a100"), False),
        )
        for toleration, carried, expected in cases:
            with self.subTest(toleration=toleration, taint=carried):
                pod = placed(api_pod("a", tolerations=(toleration,)), "m1")
                self.assertEqual(fits(pod, machine("m1", taints=(carried,))), expected)

    def test_every_volume_must_reach_the_machine(self) -> None:
        """A volume bound to a zone keeps its pod in that zone."""
        zone = NodeSelectorTerm((Requirement(ZONE_LABEL, "In", ("zone-1",)),), ())
        pod = placed(
            api_pod("a"), "m1", volumes=(PersistentVolume("pv", "disk.csi.azure.com", None, (zone,), False, ""),)
        )
        self.assertTrue(fits(pod, machine("m1", "zone-1", attach={AZURE_DISK: 1})))
        self.assertFalse(fits(pod, machine("m2", "zone-2", attach={AZURE_DISK: 1})))

    def test_one_term_of_a_volumes_node_affinity_is_enough(self) -> None:
        """A disk of zone 1 or zone 2 reaches a machine of either, and none of zone 3."""
        terms = tuple(NodeSelectorTerm((Requirement(ZONE_LABEL, "In", (f"zone-{n}",)),), ()) for n in (1, 2))
        pod = placed(api_pod("a"), "m1", volumes=(replace(disk("pv"), node_affinity=terms),))
        zones = {zone: fits(pod, machine("m", zone, attach={AZURE_DISK: 1})) for zone in ("zone-1", "zone-2", "zone-3")}
        self.assertEqual(zones, {"zone-1": True, "zone-2": True, "zone-3": False})

    def test_host_ports_must_be_free(self) -> None:
        """A port another pod took on the machine keeps a pod that takes it too off the machine."""
        ported = replace(api_pod("a"), containers=(Container("app", {"cpu": 100}, {}, (HostPort(9100, "TCP"),)),))
        target = machine("m1")
        self.assertTrue(fits(placed(ported, "m1"), target))
        taken = Room(dict(target.allocatable), {HostPort(9100, "TCP")})
        self.assertFalse(fits_machine(placed(ported, "m1"), target, taken))

    def test_two_pods_of_one_host_port_take_two_machines(self) -> None:
        """Once the first is placed on m1, the second goes to m2 only, and so does one of a DaemonSet's port on m1."""
        ported = replace(api_pod("a"), containers=(Container("app", {"cpu": 100}, {}, (HostPort(9100, "TCP"),)),))
        machines = [machine("m1"), machine("m2")]
        made = board(machines, [placed(ported, "m1")])
        self.assertEqual(allowed(made, placed(replace(ported, name="b"), "m2"), machines), ["m2"])
        overhead = pool_overhead([placed(replace(ported, controller=OwnerRef("DaemonSet", "agent")), "m1")])
        self.assertFalse(fits_machine(placed(ported, "m1"), machines[0], empty_room(machines[0], overhead)))

    def test_a_sidecars_host_port_counts_and_another_init_containers_does_not(self) -> None:
        """A sidecar keeps its port while the pod runs; another init container has ended, so its port is free."""
        target = machine("m1")
        taken = Room(dict(target.allocatable), {HostPort(9100, "TCP")})
        for sidecar in (True, False):
            with self.subTest(sidecar=sidecar):
                init = InitContainer("proxy", {}, {}, (HostPort(9100, "TCP"),), sidecar)
                pod = placed(replace(api_pod("a"), init_containers=(init,)), "m1")
                self.assertEqual(fits_machine(pod, target, taken), not sidecar)

    def test_the_machine_runs_the_os_and_architecture_of_the_pods_machine_today(self) -> None:
        """A Linux pod on amd64 doesn't go on a Windows machine or an arm64 one."""
        pod = placed(api_pod("a"), "m1")
        self.assertFalse(fits(pod, machine("m2", labels={OS_LABEL: "windows"})))
        self.assertFalse(fits(pod, machine("m3", labels={"kubernetes.io/arch": "arm64"})))

    def test_a_pod_that_a_step_takes_to_run_on_either_goes_on_either(self) -> None:
        """On an amd64 machine or an arm64 one, and still not on a Windows one or one of a third architecture."""
        pod = placed(api_pod("a"), "m1", archs=frozenset({"amd64", "arm64"}))
        for arch, taken in (("amd64", True), ("arm64", True), ("s390x", False)):
            with self.subTest(arch):
                self.assertIs(fits(pod, machine("m2", labels={"kubernetes.io/arch": arch})), taken)
                windows = {OS_LABEL: "windows", "kubernetes.io/arch": arch}
                self.assertFalse(fits(pod, machine("m3", labels=windows)))
        self.assertFalse(fits(pod, replace(machine("m2"), labels={HOSTNAME: "m2", OS_LABEL: "linux"})))

    def test_a_machine_unsure_of_a_label_takes_no_pod_whose_rules_read_it(self) -> None:
        """Even where the pod must be kept off the label, which the machine's labels don't hold."""
        absent = (NodeSelectorTerm((Requirement("disktype", "DoesNotExist", ()),), ()),)
        source = api_pod("a", node_affinity=absent)
        new = machine("m2", unsure=frozenset({"disktype"}))
        self.assertTrue(fits(placed(source, "m1", reads=frozenset({"disktype"})), machine("m2")))
        self.assertFalse(fits(placed(source, "m1", reads=frozenset({"disktype"})), new))
        self.assertTrue(fits(placed(source, "m1", reads=frozenset({"team"})), new))

    def test_the_labels_of_a_type_and_of_a_gpu(self) -> None:
        """A type's labels come with it; some of them only a machine with a GPU has."""
        keys = {
            "node.kubernetes.io/instance-type": (True, False),
            "kubernetes.azure.com/sku-cpu": (True, False),
            "kubernetes.azure.com/sku-memory": (True, False),
            "karpenter.k8s.aws/instance-family": (True, False),
            "karpenter.azure.com/sku-family": (True, False),
            "feature.node.kubernetes.io/cpu-model.id": (True, False),
            "kubernetes.azure.com/accelerator": (True, True),
            "karpenter.k8s.aws/instance-gpu-name": (True, True),
            "eks.amazonaws.com/instance-gpu-count": (True, True),
            "karpenter.azure.com/sku-gpu-name": (True, True),
            "karpenter.azure.com/sku-gpu-manufacturer": (True, True),
            "topology.kubernetes.io/zone": (False, False),
            "team": (False, False),
        }
        self.assertEqual({key: (type_label(key), gpu_label(key)) for key in keys}, keys)


class SpreadTest(unittest.TestCase):
    """DoNotSchedule topology spread, counted over every machine, empty ones included."""

    def test_spread_over_machines_holds_the_skew(self) -> None:
        """With one replica on m1 and none on m2, a second goes to m2 only."""
        machines = [machine("m1"), machine("m2")]
        made = board(machines, [web("web-1", "m1", spread(HOSTNAME))])
        self.assertEqual(allowed(made, web("web-2", "m1", spread(HOSTNAME)), machines), ["m2"])

    def test_an_empty_domain_counts(self) -> None:
        """Zones 1 and 2 hold a replica each and zone 3 none, so the third goes to zone 3."""
        machines = [machine("m1", "zone-1"), machine("m2", "zone-2"), machine("m3", "zone-3")]
        zone = spread(ZONE_LABEL)
        made = board(machines, [web("web-1", "m1", zone), web("web-2", "m2", zone)])
        self.assertEqual(allowed(made, web("web-3", "m1", zone), machines), ["m3"])

    def test_a_waiting_machine_is_a_zone_and_not_yet_a_machine(self) -> None:
        """m2, in zone 2, may never open. A replica may join web-1 on m1 over machines: 1 + 1 - 1, with m1 alone.

        Once m2 opens it is a machine with no replica: 1 + 1 - 0 is over the skew of 1. Over zones, zone 2 counts all
        the while. It makes no odds whether the counts were first kept before m2 opened or after.
        """
        machines = [machine("m1", "zone-1"), machine("m2", "zone-2")]
        for counted_first in (True, False):
            with self.subTest(counted_first=counted_first):
                over_machines, over_zones = (web("web-2", "m2", spread(key)) for key in (HOSTNAME, ZONE_LABEL))
                made = board(machines, [web("web-1", "m1", spread(HOSTNAME))], {"m2"})
                if counted_first:
                    self.assertEqual(allowed(made, over_machines, machines), ["m1", "m2"])
                self.assertEqual(allowed(made, over_zones, machines), ["m2"])
                made.open(machines[1])
                self.assertEqual(allowed(made, over_machines, machines), ["m2"])
                self.assertEqual(allowed(made, over_zones, machines), ["m2"])
                made.place(web("web-3", "m2", spread(HOSTNAME)), machines[1])
                self.assertEqual(allowed(made, over_machines, machines), ["m1", "m2"])
                self.assertEqual(allowed(made, over_zones, machines), ["m1", "m2"])

    def test_a_waiting_machine_that_opens_is_counted_by_the_pods_that_may_run_there_alone(self) -> None:
        """db-2 selects tier=db, which m3 hasn't: m3's opening adds no machine for it, so m1 stays at 1 + 1 - 1."""
        machines = [machine("m1", labels={"tier": "db"}), machine("m3")]
        made = board(machines, [web("db-1", "m1", spread(HOSTNAME))], {"m3"})
        pod = web("db-2", "m1", spread(HOSTNAME), node_selector={"tier": "db"})
        self.assertEqual(allowed(made, pod, machines), ["m1"])
        made.open(machines[1])
        self.assertEqual(allowed(made, pod, machines), ["m1"])

    def test_a_machine_added_counts_as_one_of_the_universe(self) -> None:
        """With m1 alone a replica may join web-1 there: 1 + 1 - 1. Once m2, in zone 2, is added: 1 + 1 - 0, so m2 only.

        So it is for the api's pods, whose counts are first kept once the machine is there, by the same machines or by
        those they select. A replica on m2 counts.
        """
        machines = [machine("m1", "zone-1"), machine("m2", "zone-2")]
        for key in (HOSTNAME, ZONE_LABEL):
            with self.subTest(key):
                api = replace(spread(key), label_selector=LabelSelector({"app": "api"}, ()))
                api_1, api_2 = (
                    placed(api_pod(name, labels={"app": "api"}, spread=(api,)), "m1") for name in ("api-1", "api-2")
                )
                made = board(machines[:1], [web("web-1", "m1", spread(key)), api_1])
                pod = web("web-2", "m1", spread(key))
                self.assertEqual(allowed(made, pod, machines[:1]), ["m1"])
                made.add(machines[1])
                made.open(machines[1])
                self.assertEqual(allowed(made, pod, machines), ["m2"])
                self.assertEqual(allowed(made, api_2, machines), ["m2"])
                on_linux = replace(api_2.source, node_selector={OS_LABEL: "linux"})
                self.assertEqual(allowed(made, replace(api_2, source=on_linux), machines), ["m2"])
                made.place(pod, machines[1])
                self.assertEqual(allowed(made, pod, machines), ["m1", "m2"])

    def test_a_machine_added_is_counted_by_the_pods_that_may_run_there_alone(self) -> None:
        """db-2 selects tier=db, which m2 hasn't: m2 adds a domain for any-1 (1 + 1 - 0 on m1), and none for db-2."""
        machines = [machine("m1", labels={"tier": "db"}), machine("m2")]
        made = board(machines[:1], [web("db-1", "m1", spread(HOSTNAME))])
        pods = [web("db-2", "m1", spread(HOSTNAME), node_selector={"tier": "db"}), web("any-1", "m1", spread(HOSTNAME))]
        self.assertEqual([allowed(made, pod, machines[:1]) for pod in pods], [["m1"], ["m1"]])
        made.add(machines[1])
        self.assertEqual([allowed(made, pod, machines) for pod in pods], [["m1"], ["m2"]])

    def test_a_machine_the_universe_holds_is_added_once(self) -> None:
        """m2 waits, and to add it changes nothing: until it opens, it is no machine in the spread."""
        machines = [machine("m1"), machine("m2")]
        made = board(machines, [web("web-1", "m1", spread(HOSTNAME))], {"m2"})
        pod = web("web-2", "m1", spread(HOSTNAME))
        self.assertEqual(allowed(made, pod, machines), ["m1", "m2"])
        made.add(machines[1])
        self.assertEqual(allowed(made, pod, machines), ["m1", "m2"])

    def test_only_pods_of_its_own_namespace_count(self) -> None:
        """m2's one replica rules m2 out (1 + 1 - 0), however many pods of another namespace with its label m1 has.

        They are placed before the counts are kept, and after.
        """
        machines = [machine("m1"), machine("m2")]
        pod = web("web-2", "m1", spread(HOSTNAME))
        other = replace(api_pod("web-1", labels={"app": "web"}), namespace="other")
        made = board(machines, [placed(other, "m1"), web("web-1", "m2", spread(HOSTNAME))])
        self.assertEqual(allowed(made, pod, machines), ["m1"])
        made.place(placed(replace(other, name="web-2"), "m1"), machines[0])
        self.assertEqual(allowed(made, pod, machines), ["m1"])

    def test_a_replica_on_a_machine_that_does_not_count_is_not_counted(self) -> None:
        """Web-1 is on zone 1's m2, whose taint the next replica has to honor: both zones count 0, so either takes it.

        Were web-1 counted, zone 1 would be at 1 + 1 - 0. It is placed before the counts are kept, and then another is.
        """
        zone = spread(ZONE_LABEL, node_taints_policy="Honor")
        machines = [machine("m1", "zone-1"), machine("m2", "zone-1", taints=(taint("db"),)), machine("m3", "zone-2")]
        made = board(machines, [web("web-1", "m2", zone)])
        self.assertEqual(allowed(made, web("web-2", "m1", zone), machines), ["m1", "m3"])
        made.place(web("web-3", "m2", zone), machines[1])
        self.assertEqual(allowed(made, web("web-2", "m1", zone), machines), ["m1", "m3"])

    def test_fewer_domains_than_min_domains_make_the_minimum_0(self) -> None:
        """Two zones hold a replica each; with minDomains 3 the global minimum is 0, so no zone takes a second."""
        machines = [machine("m1", "zone-1"), machine("m2", "zone-2")]
        zone = spread(ZONE_LABEL, 3)
        made = board(machines, [web("web-1", "m1", zone), web("web-2", "m2", zone)])
        self.assertEqual(allowed(made, web("web-3", "m1", zone), machines), [])
        self.assertEqual(allowed(made, web("web-3", "m1", spread(ZONE_LABEL)), machines), ["m1", "m2"])

    def test_a_tainted_machine_counts_unless_node_taints_policy_is_honor(self) -> None:
        """Replicas on m1 and m3: the tainted, empty m2 keeps the minimum at 0 unless its taint rules it out."""
        machines = [machine("m1"), machine("m2", taints=(taint("db"),)), machine("m3")]
        for constraint, expected in (
            (spread(HOSTNAME), []),
            (spread(HOSTNAME, node_taints_policy="Honor"), ["m1", "m3"]),
        ):
            with self.subTest(policy=constraint.node_taints_policy):
                made = board(machines, [web("web-1", "m1", constraint), web("web-2", "m3", constraint)])
                self.assertEqual(allowed(made, web("web-3", "m1", constraint), machines), expected)

    def test_a_machine_the_pod_cant_select_counts_only_when_node_affinity_policy_is_ignore(self) -> None:
        """The pod selects tier=db, which only m3 has: m1 and m2 count, at 0, only when the policy is Ignore."""
        machines = [machine("m1"), machine("m2"), machine("m3", labels={"tier": "db"})]
        select = {"tier": "db"}
        for constraint, expected in ((spread(HOSTNAME), ["m3"]), (spread(HOSTNAME, node_affinity_policy="Ignore"), [])):
            with self.subTest(policy=constraint.node_affinity_policy):
                made = board(machines, [web("web-1", "m3", constraint, node_selector=select)])
                self.assertEqual(
                    allowed(made, web("web-2", "m3", constraint, node_selector=select), machines), expected
                )

    def test_match_label_keys_count_only_pods_of_the_same_value(self) -> None:
        """A replica of another revision doesn't count against this revision's spread."""
        keyed = spread(HOSTNAME, match_label_keys=("pod-template-hash",))
        machines = [machine("m1"), machine("m2")]
        old = placed(api_pod("web-1", labels={"app": "web", "pod-template-hash": "old"}, spread=(keyed,)), "m1")
        new = placed(api_pod("web-2", labels={"app": "web", "pod-template-hash": "new"}, spread=(keyed,)), "m1")
        self.assertEqual(allowed(board(machines, [old]), new, machines), ["m1", "m2"])

    def test_a_constraint_with_schedule_anyway_keeps_no_pod_off(self) -> None:
        """A second replica may join the first on m1, and go on a machine without the topology key."""
        machines = [machine("m1"), machine("m2")]
        soft = spread(HOSTNAME, when_unsatisfiable="ScheduleAnyway")
        made = board(machines, [web("web-1", "m1", soft)])
        self.assertEqual(allowed(made, web("web-2", "m1", soft), machines), ["m1", "m2"])
        self.assertEqual(allowed(made, web("web-2", "m1", replace(soft, topology_key="rack")), machines), ["m1", "m2"])

    def test_a_replica_on_a_machine_the_pod_cant_select_is_not_counted(self) -> None:
        """Web selects tier=db, which m1 and m2 have, one in each zone, and m3 in zone 1 has not: its replica is out.

        So zone 1 counts none and web may join it. It makes no odds whether the counts were first kept before.
        """
        db = {"tier": "db"}
        machines = [machine("m1", labels=db), machine("m2", "zone-2", labels=db), machine("m3")]
        pod = web("web-2", "m1", spread(ZONE_LABEL), node_selector=db)
        for counted_first in (True, False):
            with self.subTest(counted_first=counted_first):
                made = board(machines)
                if counted_first:
                    made.rules(pod)
                made.place(web("web-1", "m3", spread(ZONE_LABEL)), machines[2])
                self.assertEqual(allowed(made, pod, machines), ["m1", "m2"])

    def test_a_machine_counts_only_with_every_topology_key_of_the_pod(self) -> None:
        """M2 has no rack, so its zone counts for no pod that spreads over both: zone 1 is the only one, and takes two.

        Over zones alone, zone 2 counts with no replica, and a second one in zone 1 is over the skew.
        """
        machines = [machine("m1", labels={"rack": "r1"}), machine("m2", "zone-2")]
        zone, rack = spread(ZONE_LABEL), spread("rack")
        made = board(machines, [web("web-1", "m1", zone)])
        both = placed(api_pod("web-2", labels={"app": "web"}, spread=(zone, rack)), "m1")
        self.assertEqual(allowed(made, both, machines), ["m1"])
        self.assertEqual(allowed(made, web("web-2", "m1", zone), machines), ["m2"])

    def test_with_node_taints_policy_honor_the_tolerated_machines_count(self) -> None:
        """Web tolerates m2's taint, so m2 counts with no replica, and a second one on m1 is over the skew."""
        machines = [machine("m1"), machine("m2", taints=(taint("db"),)), machine("m3", taints=(taint("gpu"),))]
        honor = spread(HOSTNAME, node_taints_policy="Honor")
        made = board(machines, [web("web-1", "m1", honor)])
        pod = web("web-2", "m1", honor, tolerations=(Toleration("db", "Exists", None, None),))
        self.assertEqual(allowed(made, pod, machines), ["m2"])

    def test_a_selector_of_every_pod_counts_none(self) -> None:
        """Two replicas on m1 and none on m2: with an empty selector each counts as 0, so a third may go to either."""
        machines = [machine("m1"), machine("m2")]
        every = replace(spread(HOSTNAME), label_selector=LabelSelector({}, ()))
        made = board(machines, [web("web-1", "m1", every), web("web-2", "m1", every)])
        self.assertEqual(allowed(made, web("web-3", "m1", every), machines), ["m1", "m2"])

    def test_a_machine_without_the_topology_key_takes_no_spread_pod(self) -> None:
        """A machine with no zone label is no domain, so a pod spread over zones can't go there."""
        bare = replace(machine("m2"), labels={HOSTNAME: "m2", OS_LABEL: "linux", "kubernetes.io/arch": "amd64"})
        machines = [machine("m1"), bare]
        self.assertEqual(allowed(board(machines), web("web-1", "m1", spread(ZONE_LABEL)), machines), ["m1"])


class PodAffinityTest(unittest.TestCase):
    """Required pod affinity and anti-affinity, both ways."""

    def test_required_affinity_goes_where_a_target_runs(self) -> None:
        """A pod that needs the cache beside it goes to the cache's machine only."""
        machines = [machine("m1"), machine("m2")]
        made = board(machines, [placed(api_pod("cache-1", labels={"app": "cache"}), "m2")])
        follower = placed(api_pod("app-1", affinity=(term(LabelSelector({"app": "cache"}, ())),)), "m1")
        self.assertEqual(allowed(made, follower, machines), ["m2"])

    def test_the_first_pod_of_a_group_that_matches_its_own_term_goes_anywhere(self) -> None:
        """No pod matches yet, and the pod matches its own term, so it may go on any machine."""
        machines = [machine("m1"), machine("m2")]
        first = placed(api_pod("web-1", labels={"app": "web"}, affinity=(term(WEB),)), "m1")
        self.assertEqual(allowed(board(machines), first, machines), ["m1", "m2"])
        stranger = placed(api_pod("app-1", affinity=(term(WEB),)), "m1")
        self.assertEqual(allowed(board(machines), stranger, machines), [])
        # The next of the group goes where the first is.
        self.assertEqual(allowed(board(machines, [replace(first, node="m2")]), first, machines), ["m2"])

    def test_a_pod_is_the_first_of_a_group_only_when_all_of_its_terms_select_it(self) -> None:
        """Web needs a web and a cache beside it: no cache is there, and it is none."""
        machines = [machine("m1")]
        terms = (term(WEB), term(LabelSelector({"app": "cache"}, ())))
        first = placed(api_pod("web-1", labels={"app": "web"}, affinity=terms), "m1")
        self.assertEqual(allowed(board(machines), first, machines), [])

    def test_a_machine_without_a_terms_topology_key_takes_no_pod_with_it(self) -> None:
        """M1 has the zone and no rack: the first of a group goes there by the zone, and not by both."""
        machines = [machine("m1")]
        for keys, expected in (((ZONE_LABEL,), ["m1"]), ((ZONE_LABEL, "rack"), [])):
            with self.subTest(keys):
                terms = tuple(term(WEB, key) for key in keys)
                first = placed(api_pod("web-1", labels={"app": "web"}, affinity=terms), "m1")
                self.assertEqual(allowed(board(machines), first, machines), expected)
        made = board(machines, [placed(api_pod("web-0", labels={"app": "web"}), "m1")])
        second = placed(api_pod("web-1", affinity=(term(WEB, ZONE_LABEL), term(WEB, "rack"))), "m1")
        self.assertEqual(allowed(made, second, machines), [])

    def test_a_term_selects_the_pods_of_its_namespaces_or_of_its_owners(self) -> None:
        """The cache is in the data namespace, and the app in shop: only a term that names data selects it."""
        machines = [machine("m1")]
        cache = replace(api_pod("cache-1", labels={"app": "web"}), namespace="data")
        for namespaces, expected in ((("data",), ["m1"]), (("shop", "data"), ["m1"]), ((), []), (("shop",), [])):
            with self.subTest(namespaces):
                pod = placed(api_pod("app-1", affinity=(term(WEB, namespaces=namespaces),)), "m1")
                self.assertEqual(allowed(board(machines, [placed(cache, "m1")]), pod, machines), expected)

    def test_a_terms_label_keys_select_by_the_owners_own_value(self) -> None:
        """The owner is of tenant a and has no rack: matchLabelKeys select its tenant's pods, mismatchLabelKeys others'.

        A key the owner has no label for is left out of both.
        """
        owner = api_pod("app-1", labels={"tenant": "a"})
        webs = [api_pod("web", labels={"app": "web", "tenant": tenant, "rack": "1"}) for tenant in ("a", "b")]
        keys = ("tenant", "rack")
        for each, expected in (
            (term(WEB, match_label_keys=keys), [True, False]),
            (term(WEB, mismatch_label_keys=keys), [False, True]),
        ):
            with self.subTest(each):
                found = term_of(each, owner)
                self.assertEqual([found.covers(pod) for pod in webs], expected)

    def test_a_placed_pod_is_not_the_one_beside_it(self) -> None:
        """Web-1 on m1 needs a web beside it: none until web-2 joins it, though m2 has one by then."""
        machines = [machine("m1"), machine("m2")]
        source = api_pod("web-1", labels={"app": "web"}, affinity=(term(WEB),))
        made = board(machines, [placed(source, "m1")])
        self.assertEqual(made.affinity(source, machines[0]), Affinity((HOSTNAME,), set(), True))
        made.place(placed(api_pod("web-3", labels={"app": "web"}), "m2"), machines[1])
        self.assertEqual(made.affinity(source, machines[0]), Affinity((HOSTNAME,), {(HOSTNAME, "m2")}, False))
        made.place(placed(api_pod("web-2", labels={"app": "web"}), "m1"), machines[0])
        both = {(HOSTNAME, "m1"), (HOSTNAME, "m2")}
        self.assertEqual(made.affinity(source, machines[0]), Affinity((HOSTNAME,), both, False))

    def test_a_pods_anti_affinity_keeps_it_from_the_pods_it_selects(self) -> None:
        """A pod that must not share a machine with web goes where web is not."""
        machines = [machine("m1"), machine("m2")]
        made = board(machines, [placed(api_pod("web-1", labels={"app": "web"}), "m1")])
        apart = placed(api_pod("guard", anti_affinity=(term(WEB),)), "m1")
        self.assertEqual(allowed(made, apart, machines), ["m2"])

    def test_a_pod_placed_after_the_rules_were_first_asked_counts(self) -> None:
        """The guard may join either machine, until web-1 is placed on m1."""
        machines = [machine("m1"), machine("m2")]
        made, guard = board(machines), placed(api_pod("guard", anti_affinity=(term(WEB),)), "m1")
        self.assertEqual(allowed(made, guard, machines), ["m1", "m2"])
        made.place(placed(api_pod("web-1", labels={"app": "web"}), "m1"), machines[0])
        self.assertEqual(allowed(made, guard, machines), ["m2"])

    def test_a_placed_pods_anti_affinity_keeps_others_from_its_machine(self) -> None:
        """The guard on m1 must not share its machine with web, so web goes to m2."""
        machines = [machine("m1"), machine("m2")]
        made = board(machines, [placed(api_pod("guard", anti_affinity=(term(WEB),)), "m1")])
        self.assertEqual(allowed(made, placed(api_pod("web-1", labels={"app": "web"}), "m2"), machines), ["m2"])

    def test_a_term_with_a_namespace_selector_covers_every_namespace(self) -> None:
        """The run reads no namespace labels, so a selector-based term counts pods of any namespace."""
        selector = LabelSelector({"team": "one"}, ())
        owner = api_pod("app-1", affinity=(term(WEB, namespace_selector=selector),))
        self.assertTrue(
            term_of(owner.affinity[0], owner).covers(
                replace(api_pod("web-1"), namespace="other", labels={"app": "web"})
            )
        )
        self.assertTrue(selects_namespaces_by_label(owner))
        named = LabelSelector({}, (Requirement("team", "Exists", ()),))
        self.assertTrue(selects_namespaces_by_label(api_pod("app-3", affinity=(term(WEB, namespace_selector=named),))))
        empty = api_pod("app-2", affinity=(term(WEB, namespace_selector=LabelSelector({}, ())),))
        self.assertFalse(selects_namespaces_by_label(empty))

    def test_a_pod_whose_anti_affinity_selects_namespaces_by_label_may_move(self) -> None:
        """Its term counts web in any namespace, which only keeps it off more machines: it may go to m2, not to m1."""
        selector = LabelSelector({"team": "one"}, ())
        owner = api_pod("app-1", anti_affinity=(term(WEB, namespace_selector=selector),))
        self.assertFalse(selects_namespaces_by_label(owner))
        machines = [machine("m1"), machine("m2")]
        other = replace(api_pod("web-1", labels={"app": "web"}), namespace="other")
        made = board(machines, [placed(other, "m1")])
        self.assertEqual(allowed(made, placed(owner, "m1"), machines), ["m2"])


def every_rule(app: str, other: str, node: str, number: int) -> Pod:
    """Place a pod of app that spreads over zones, runs beside its own app's pods, and keeps off another app's."""
    own, kept_off = LabelSelector({"app": app}, ()), LabelSelector({}, (Requirement("app", "In", (other,)),))
    source = api_pod(
        f"{app}-{number}",
        labels={"app": app, "number": str(number)},
        spread=(
            SpreadConstraint(number + 1, ZONE_LABEL, "DoNotSchedule", own, None, None, None, ()),
            SpreadConstraint(number + 1, HOSTNAME, "DoNotSchedule", kept_off, None, None, None, ()),
            SpreadConstraint(number + 1, OS_LABEL, "DoNotSchedule", None, None, None, None, ()),
        ),
        affinity=(term(own, ZONE_LABEL), term(LabelSelector({}, (Requirement("app", "Exists", ()),)), OS_LABEL)),
        anti_affinity=(term(kept_off), term(LabelSelector({"app": other, "number": "0"}, ()), ZONE_LABEL), term(None)),
    )
    return placed(source, node)


class DaemonsTest(unittest.TestCase):
    """The pods of DaemonSets that the board counts beside the others."""

    AGENT = LabelSelector({"app": "agent"}, ())

    @staticmethod
    def agent(name: str, node: str, kind: str = "DaemonSet", **changes: Any) -> Pod:
        """Place a pod of a DaemonSet, or a static one, labelled app=agent."""
        return placed(api_pod(f"{name}-{node}", labels={"app": "agent"}, controller=(kind, name), **changes), node)

    def test_a_new_machine_surely_runs_those_that_every_open_machine_runs(self) -> None:
        """A is on both open machines of today, B on one, C on the closed one, S is static; the new one has none yet.

        The pods of a machine that went count too: with m0 among them, which had no A, A isn't everywhere.
        """
        closed, new = machine("m3", open=False), machine("new/1", pool=ONE_POOL.id)
        machines = [machine("m1"), machine("m2"), closed, new]
        near = placed(api_pod("web", affinity=(term(self.AGENT), term(WEB))), "new/1", ONE_POOL.id)
        running = [self.agent("a", "m1"), self.agent("a", "m2"), self.agent("b", "m1"), self.agent("c", "m3")]
        pods = [near, *running, self.agent("s", "m1", "Node")]
        found = daemons_of(state([pool()], machines, pods))
        on = {name: [pod.source.name for pod in each] for name, each in found.running.items()}
        self.assertEqual(on, {"m1": ["a-m1", "b-m1", "s-m1"], "m2": ["a-m2"], "m3": ["c-m3"]})
        sure = {each.pod.workload.name: each.sure for each in found.on(new)}
        self.assertEqual(sure, {"a": True, "b": False})
        found = daemons_of(state([pool()], machines, [*pods, self.agent("b", "m0")]))
        self.assertEqual([each.sure for each in found.on(new)], [False, False])

    def test_one_that_no_rule_counts_is_left_out(self) -> None:
        """Nothing selects the agent's pods, and they keep off nothing."""
        pods = [placed(api_pod("web", affinity=(term(WEB),)), "m1"), self.agent("a", "m1")]
        self.assertEqual(daemons_of(state([pool()], [machine("m1")], pods)).running, {})

    def test_a_new_machines_pod_loses_its_machines_name_and_no_more(self) -> None:
        """Its controller adds a match of the name to each term of its node affinity."""
        name = Requirement("metadata.name", "In", ("m1",))
        ssd = Requirement("disk", "In", ("ssd",))
        for terms, expected in (
            ((NodeSelectorTerm((ssd,), (name,)),), (NodeSelectorTerm((ssd,), ()),)),
            ((NodeSelectorTerm((), (name,)),), None),
            (None, None),
        ):
            with self.subTest(terms):
                pod = for_any_machine(self.agent("a", "m1", node_affinity=terms))
                self.assertEqual(pod.source.node_affinity, expected)

    def test_those_of_a_machine_count_once(self) -> None:
        """The board starts m1 twice. The agent's one pod on m1 makes the skew of a second there 2, and on m2 1."""
        machines = [machine("m1"), machine("m2")]
        over = spread(HOSTNAME, label_selector=self.AGENT, max_skew=2)
        pod = placed(api_pod("web", labels={"app": "agent"}, spread=(over,)), "m2")
        made = board(machines)
        running = daemons_of(state([pool()], machines, [pod, self.agent("a", "m1")]))
        for _ in range(2):
            made.start(machines[0], running)
        self.assertEqual(allowed(made, pod, machines), ["m1", "m2"])

    def test_those_of_a_machine_that_may_open_count_for_it_alone(self) -> None:
        """While m2 isn't in the set, its agent meets the affinity of a pod on m2, and not that of one in m2's zone.

        Nor does it keep a pod off the zone, but off m2. Once m2 is in the set it does both.
        """
        machines = [machine("m1"), machine("m2")]
        for key, count, near, off in (
            (HOSTNAME, 1, ["m2"], ["m1"]),
            (HOSTNAME, 2, ["m2"], ["m1"]),
            (ZONE_LABEL, 1, [], ["m1", "m2"]),
            (ZONE_LABEL, 2, ["m1", "m2"], []),
        ):
            with self.subTest(key=key, machines=count):
                join = placed(api_pod("join", affinity=(term(self.AGENT, key),)), "m1")
                apart = placed(api_pod("apart", anti_affinity=(term(self.AGENT, key),)), "m1")
                made = board(machines[:count])
                running = daemons_of(state([pool()], machines, [join, self.agent("a", "m2")]))
                for each in machines:
                    made.start(each, running)
                self.assertEqual(allowed(made, join, machines), near)
                self.assertEqual(allowed(made, apart, machines), off)


class MarksTest(unittest.TestCase):
    """The marks the board keeps its counts under, which change how many selectors a pod looks at and no rule."""

    def test_the_rules_are_those_of_a_board_with_one_mark(self) -> None:
        """Three apps with every kind of rule, whose selectors name a label by value, by expression or not at all.

        Each pod's rules are the same after every pod placed, whether the counts were kept from the start or not.
        """
        machines = [machine(f"m{number}", f"zone-{number}") for number in range(3)]
        apps = ("web", "api", "db")
        pods = [
            every_rule(app, apps[index - 1], f"m{(index + number) % 3}", number)
            for number in range(3)
            for index, app in enumerate(apps)
        ]
        rules = []
        for one_mark in (False, True):
            with contextlib.ExitStack() as patches:
                if one_mark:
                    patches.enter_context(mock.patch.object(placement, "marks", return_value=(None,)))
                    patches.enter_context(mock.patch.object(placement, "mark_of", return_value=None))
                rules.append([board(machines, pods[:count]).rules(pod) for count in range(10) for pod in pods])
                made = board(machines)
                for pod in pods:
                    rules[-1].extend(made.rules(each) for each in pods)
                    made.place(pod, machines[int(pod.node[1])])
        self.assertEqual(rules[0], rules[1])
        self.assertTrue(any(each.forbidden for each in rules[0]))

    def test_every_selector_that_selects_a_pod_is_under_one_of_its_marks(self) -> None:
        """A selector's mark is its first label by key; one with no label, or that selects nothing, has none."""
        pod = api_pod("web-1", labels={"app": "web", "tier": "1"})
        self.assertEqual(marks(pod), (None, ("app", "web"), ("tier", "1")))
        named = Selector((("app", "web"), ("tier", "1")), ())
        unnamed = Selector((), (Requirement("app", "In", ("web",)),))
        self.assertEqual([mark_of(each) for each in (named, unnamed, None)], [("app", "web"), None, None])


class MachineTest(unittest.TestCase):
    """A pool's overhead, and what binds a volume to one node."""

    def test_a_pools_overhead_is_each_daemon_set_once_and_its_largest_static_pods(self) -> None:
        """Two pods of one DaemonSet count once, at the larger; the larger static total counts; each holds a slot."""
        daemons = [
            placed(api_pod("agent-1", 100, 64 * MEBIBYTE, ("DaemonSet", "agent")), "m1"),
            placed(api_pod("agent-2", 150, 32 * MEBIBYTE, ("DaemonSet", "agent")), "m2"),
        ]
        statics = [
            placed(api_pod("proxy-m1", 200, controller=("Node", "m1")), "m1"),
            placed(api_pod("probe-m1", 50, controller=("Node", "m1")), "m1"),
            placed(api_pod("proxy-m2", 100, controller=("Node", "m2")), "m2"),
        ]
        overhead = pool_overhead([*daemons, *statics])
        self.assertEqual(dict(overhead.requests), {"cpu": 400, "memory": 320 * MEBIBYTE, "pods": 3})
        self.assertEqual(empty_room(machine("m1"), overhead).free["cpu"], 3600)

    def test_a_pools_overhead_attaches_the_disks_of_each_daemon_set(self) -> None:
        """The agent's pods have 2 disks and 1, so a machine attaches 2 for it, and 1 for the cache; the share isn't."""
        agents = [(disk("a-1"), disk("a-2")), (disk("a-3"), PersistentVolume("share", None, None, None, False, ""))]
        pods = [
            placed(api_pod(f"agent-{number}", controller=("DaemonSet", "agent")), f"m{number}", volumes=volumes)
            for number, volumes in enumerate(agents)
        ]
        pods.append(placed(api_pod("c-0", controller=("DaemonSet", "cache")), "m0", volumes=(disk("c-1"),)))
        overhead = pool_overhead(pods)
        self.assertEqual(overhead.volumes, {AZURE_DISK: 3})
        target = machine("m1", attach={AZURE_DISK: 4})
        for names, expected in ((("pv-1",), True), (("pv-1", "pv-2"), False)):
            with self.subTest(names):
                pod = placed(api_pod("db-0", 100), "m1", volumes=tuple(disk(name) for name in names))
                self.assertEqual(fits_machine(pod, target, empty_room(target, overhead)), expected)

    def test_a_machine_a_step_makes_runs_every_open_machines_daemon_sets(self) -> None:
        """Those of pool a (100m) and of pool b (200m), and not that of the closed machine of pool b (400m)."""
        pools = [pool(name) for name in "ab"]
        machines = [machine("m1", pool=pools[0].id), machine("m2", pool=pools[1].id)]
        machines.append(machine("m3", pool=pools[1].id, open=False))
        pods = [
            placed(api_pod(f"agent-{n}", cpu, controller=("DaemonSet", f"agent-{n}")), each.name, each.pool)
            for n, (cpu, each) in enumerate(zip((100, 200, 400), machines))
        ]
        found = overheads(state(pools, machines, pods))
        cpu = {each: overhead.requests["cpu"] for each, overhead in found.items()}
        self.assertEqual(cpu, {pools[0].id: 100, pools[1].id: 600, ONE_POOL.id: 300})

    def test_a_volume_bound_to_a_node_names_its_hostname(self) -> None:
        """A local volume's required node affinity names the node's hostname; a zone doesn't bind it to one node."""
        local = NodeSelectorTerm((Requirement(HOSTNAME, "In", ("m1",)),), ())
        zone = NodeSelectorTerm((Requirement(ZONE_LABEL, "In", ("zone-1",)),), ())
        self.assertTrue(bound_to_one_node(PersistentVolume("pv-a", None, None, (local,), False, "")))
        self.assertFalse(bound_to_one_node(PersistentVolume("pv-b", "disk.csi.azure.com", None, (zone,), False, "")))
        self.assertFalse(bound_to_one_node(PersistentVolume("pv-c", None, None, None, False, "")))
