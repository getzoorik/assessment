"""The report on the parts' results: the first part's rows, page 1's text, and why a step wasn't counted."""

import unittest
from dataclasses import replace
from typing import List

from tests.replay import golden
from tests.replay.scenarios import FACTS
from tests.replay.test_disks import result_of as disks_of
from tests.replay.test_kubernetes import ACCESS_DENIED
from tests.replay.test_kubernetes import result_of as clusters_of
from zoorik.cloud.keys import AZURE
from zoorik.disks.model import DisksResult, tally
from zoorik.kubernetes.assessment import part_one
from zoorik.kubernetes.discovery import NO_NAME
from zoorik.kubernetes.model import ClusterResult, KubernetesResult, NotAssessed, WorkloadResult
from zoorik.kubernetes.steps import SHARED_ROW, quiet_times, spot
from zoorik.report.blocks import Cell, Report
from zoorik.report.closing import LeftOut, cluster_issues, left_out
from zoorik.report.document import Run, report
from zoorik.report.figures import DOT, less, saving_cell
from zoorik.report.kubernetes_pages import NO_ROOM, RAISED, pool_row, steps_card, workload_row
from zoorik.report.names import Names
from zoorik.report.parts import DISKS_ROW, Parts, disks_saving, gather
from zoorik.report.pdf import MUTED
from zoorik.report.summary import LIST_PRICES, disclosure

NAMES = Names("0123456789abcdef", anonymize=False)
NO_CLUSTERS = KubernetesResult((), (), (), {})
NO_DISKS = DisksResult((), (), (), {}, {})


def gathered(kubernetes: KubernetesResult, disks: DisksResult) -> Parts:
    """Gather the first part's rows of both results, as the command does."""
    return gather((kubernetes.today, disks.today), part_one(kubernetes), [disks_saving(disks)], (), None)


def card_text(cluster: ClusterResult) -> List[str]:
    """Draw a cluster's first card on a page of its own, and give the page's text."""
    document = Report("", "", "", "")
    document.add(steps_card(cluster, {}, NAMES))
    (page,) = golden.text(document.pdf())
    return page


class PartsTest(unittest.TestCase):
    """The first part's rows, on the parts' results for made-up estates."""

    def test_today_is_the_machines_of_the_clusters_plus_the_disks(self) -> None:
        """$830 and $200 today, $244 and $24 after: $1,030 to $268, a saving of $762, 74%."""
        parts = gathered(clusters_of("aks-public"), disks_of("linux-vm"))
        self.assertEqual((parts.today, parts.after, parts.saving, parts.share), (1030, 268, 762, 74))

    def test_the_rows_add_up_to_what_each_result_saves(self) -> None:
        """The clusters' rows are the Kubernetes pages' saving, and the disks' row is the Disks pages'."""
        for kubernetes, disk in (
            ("aks-public", "linux-vm"),
            ("aks-quiet-hours", "linux-vm"),
            ("eks-node-kinds", "ebs-types"),
            ("aks-private", "declined"),
        ):
            with self.subTest(kubernetes=kubernetes, disks=disk):
                clusters, disks = clusters_of(kubernetes), disks_of(disk)
                parts = gathered(clusters, disks)
                saved = sum(cluster.saving for cluster in clusters.clusters)
                self.assertEqual(sum(row.month for row in parts.kubernetes), saved)
                self.assertEqual(sum(row.month for row in parts.disks), tally(disks.in_saving).saving)

    def test_a_row_that_saves_nothing_is_left_out(self) -> None:
        """The quiet-hours cluster saves 498, 83, 83 and 117 of today's $830 in four rows, beside a VM's 176."""
        parts = gathered(clusters_of("aks-quiet-hours"), disks_of("linux-vm"))
        rows = [(row.row, row.month) for row in (*parts.kubernetes, *parts.disks)]
        self.assertEqual(
            rows,
            [
                (SHARED_ROW, 498),
                (quiet_times.COPIES_ROW, 83),
                (quiet_times.AUTOSCALERS_ROW, 83),
                (spot.ROW, 117),
                (DISKS_ROW, 176),
            ],
        )


class DisclosureTest(unittest.TestCase):
    """disclosure: what the cost today holds, and at which prices."""

    def test_it_names_each_part_with_a_cost_today_and_the_usage_window(self) -> None:
        """A cluster's $830 and a VM's $200, peaks from one sample of the run's start."""
        self.assertEqual(
            disclosure(clusters_of("aks-public"), disks_of("linux-vm"), FACTS.started, 0),
            "Cost today: the priced machines of 1 cluster ($830) and the priced data disks of 1 VM ($200), each cost "
            f"counted once. {LIST_PRICES} Usage: peaks from one sample, 5 January 2026 09:30 UTC.",
        )

    def test_with_no_cost_today_it_gives_the_prices_alone(self) -> None:
        """A stopped cluster costs nothing, and there is no VM."""
        self.assertEqual(disclosure(clusters_of("aks-stopped"), NO_DISKS, FACTS.started, 0), LIST_PRICES)

    def test_it_says_how_many_of_the_clusters_the_cost_holds(self) -> None:
        """Two clusters that run weren't read and one is stopped, so the $830 is of one cluster of three."""
        unread = NotAssessed(AZURE, "sub-one", "westeurope", "cluster-two", "no room")
        stopped = replace(unread, name="cluster-four", runs=False)
        estate = replace(
            clusters_of("aks-public"), not_assessed=(unread, replace(unread, name="cluster-three"), stopped)
        )
        self.assertEqual(
            disclosure(estate, NO_DISKS, FACTS.started, 0),
            f"Cost today: the priced machines of 1 of 3 clusters ($830), each cost counted once. {LIST_PRICES} "
            "Usage: peaks from one sample, 5 January 2026 09:30 UTC.",
        )


class HeaderTest(unittest.TestCase):
    """Page 1's first lines: the clouds read, and what of them."""

    def header(self, kubernetes: KubernetesResult) -> str:
        """Write the report of a result, and give the line below its title."""
        run = Run(FACTS.started, 0, ("Azure",), (), ())
        pages = golden.text(report(kubernetes, NO_DISKS, gathered(kubernetes, NO_DISKS), run, NAMES))
        return pages[0][1]

    def test_it_counts_the_clusters_read(self) -> None:
        """One cluster was read, and none is left out; a stopped one is none that the figure should hold."""
        estate = clusters_of("aks-public")
        stopped = NotAssessed(AZURE, "sub-one", "westeurope", "cluster-two", "stopped", runs=False)
        for each in (estate, replace(estate, not_assessed=(stopped,))):
            self.assertEqual(self.header(each), DOT.join(["Azure", "1 cluster", "5 January 2026"]))

    def test_it_says_of_how_many_where_one_was_not_read(self) -> None:
        """Nobody takes the figure of one cluster for the whole account's."""
        unread = NotAssessed(AZURE, "sub-one", "westeurope", "cluster-two", "no room")
        estate = replace(clusters_of("aks-public"), not_assessed=(unread,))
        self.assertEqual(self.header(estate), DOT.join(["Azure", "1 of 2 clusters read", "5 January 2026"]))


class KubernetesRowsTest(unittest.TestCase):
    """A node pool's change and a workload's freed cells, on the Kubernetes pages."""

    def test_a_pool_that_costs_more_after_shows_the_rise(self) -> None:
        """A pool a step adds or grows costs more after: +$146, not $0, so its column adds up to all pools'."""
        line = clusters_of("aks-public").clusters[0].lines[0]
        grown = replace(line, cost_after=line.cost_today + 146)
        same = replace(line, cost_after=line.cost_today)
        smaller = replace(line, cost_after=line.cost_today - 146)
        changes = [pool_row(Cell("apps"), [each], AZURE)[4] for each in (grown, same, smaller)]
        self.assertEqual(changes, [Cell("+$146"), Cell("$0"), saving_cell(146)])

    def test_a_step_that_saves_nothing_has_no_line(self) -> None:
        """The cluster's spare machines save 830 - 498, and its smaller pods nothing; all its steps take it to 244."""
        cluster = clusters_of("aks-public").clusters[0]
        self.assertIn("Smaller pods", [step.name for step in cluster.steps])
        steps = " ".join(card_text(cluster))
        self.assertNotIn("Smaller pods", steps)
        self.assertIn("Spare machines", steps)
        self.assertIn(f"$830 $498 {less(332)}", steps)
        self.assertIn(f"All steps $830 $244 {less(586)}", steps)

    def test_a_cluster_whose_steps_save_nothing_has_its_cost_alone(self) -> None:
        """Every step leaves the $830 of today."""
        cluster = clusters_of("aks-public").clusters[0]
        same = tuple(replace(step, before=830, after=830) for step in cluster.steps)
        lines = tuple(replace(line, cost_after=line.cost_today) for line in cluster.lines)
        steps = " ".join(card_text(replace(cluster, steps=same, lines=lines)))
        self.assertIn("Step Before After Saving All steps $830 $830 $0", steps)

    def test_a_raised_or_held_workload_frees_nothing_and_says_why(self) -> None:
        """A raised workload asks for more than today; a held one keeps today's requests: its machines have no room."""
        raised = WorkloadResult("Deployment", "shop", "api", 0, 0, True, False, 0)
        held = WorkloadResult("Deployment", "shop", "web", 0, 0, False, True, 0)
        self.assertEqual(workload_row(raised, NAMES)[1:3], [RAISED, RAISED])
        self.assertEqual(workload_row(held, NAMES)[1:3], [NO_ROOM, NO_ROOM])


class NotInTheSavingTest(unittest.TestCase):
    """left_out and cluster_issues: what "Not in the saving yet" names, and why a cluster's steps weren't counted."""

    def test_a_cluster_whose_record_gives_no_region_has_its_platform_alone_under_its_name(self) -> None:
        """Two clusters whose records can't be read, one without its region and one without its name."""
        rows = left_out(clusters_of("aks-odd-records"), disks_of("linux-vm"), [], [], NAMES)
        self.assertEqual(
            rows,
            [
                LeftOut("cluster-odd", "AKS", "its record can't be read: location is missing"),
                LeftOut(NO_NAME, "AKS · westeurope", "its record can't be read: name is missing"),
            ],
        )

    def test_the_mounts_of_a_vm_in_the_saving_that_stay_have_a_row_without_a_cost(self) -> None:
        """The saving takes /data; the row names /archive, hides it under --anonymize, and has no cost today."""
        disks = disks_of("priced-and-unpriced")
        why = "stays on its disks: no list price for E30 LRS in westeurope"
        row = LeftOut("vm-one", "subscription-one", f"/archive {why}", None)
        self.assertEqual(left_out(NO_CLUSTERS, disks, (), (), NAMES), [row])
        hidden = left_out(NO_CLUSTERS, disks, (), (), Names("0123456789abcdef", anonymize=True))
        self.assertRegex(hidden[0].why, rf"^mount-[0-9a-f]{{8}} {why}$")
        self.assertEqual(left_out(NO_CLUSTERS, disks_of("linux-vm"), (), (), NAMES), [])

    def test_a_vm_whose_mounts_all_stay_says_once_why_its_cost_is_unknown(self) -> None:
        """Without its saving the VM is not priced; the price that is missing is among its reasons already."""
        disks = disks_of("priced-and-unpriced")
        result = replace(disks.vms[0], saving=None)
        rows = left_out(NO_CLUSTERS, replace(disks, vms=(result,)), (), (), NAMES)
        unpriced = "no list price for E30 LRS in westeurope"
        why = f"/archive stays on its disks: {unpriced}"
        not_priced = Cell("not priced", color=MUTED)
        self.assertEqual(rows, [LeftOut("vm-one", "subscription-one", why, not_priced)])
        declined = replace(result, left=(), reasons=("disk usage not read: declined at the prompt",))
        rows = left_out(NO_CLUSTERS, replace(disks, vms=(declined,)), (), (), NAMES)
        why = f"disk usage not read: declined at the prompt; cost today unknown: {unpriced}"
        self.assertEqual(rows, [LeftOut("vm-one", "subscription-one", why, not_priced)])

    def test_workloads_kept_at_todays_requests_are_counted_with_why(self) -> None:
        """Two workloads the machines have no room to raise keep today's requests, and the row says so."""
        cluster = clusters_of("aks-public").clusters[0]
        held = [WorkloadResult("Deployment", "shop", name, 0, 0, False, True, 0) for name in ("api", "web")]
        self.assertEqual(
            cluster_issues(replace(cluster, workloads=tuple(held))),
            "2 workloads kept at today's requests: the machines have no room to raise them",
        )

    def test_gpu_machines_are_left_as_they_are(self) -> None:
        """One is named in the singular, and three in the plural, after the machines with no price."""
        cluster = clusters_of("aks-public").clusters[0]
        self.assertEqual(cluster_issues(replace(cluster, gpu_machines=1)), "1 GPU machine left as it is")
        unpriced = replace(cluster.lines[0], today=2, hourly=None, note="only Linux and Windows machines are priced")
        self.assertEqual(
            cluster_issues(replace(cluster, gpu_machines=3, lines=(unpriced,))),
            "2 machines not priced: only Linux and Windows machines are priced; 3 GPU machines left as they are",
        )

    def test_windows_machines_are_left_as_they_are(self) -> None:
        """One and two, after the ones with a GPU."""
        cluster = clusters_of("aks-public").clusters[0]
        self.assertEqual(cluster_issues(replace(cluster, windows_machines=1)), "1 Windows machine left as it is")
        self.assertEqual(
            cluster_issues(replace(cluster, gpu_machines=1, windows_machines=2)),
            "1 GPU machine left as it is; 2 Windows machines left as they are",
        )

    def test_what_the_machines_costs_leave_out_is_named(self) -> None:
        """Each reason, after the machines with no price."""
        cluster = clusters_of("aks-public").clusters[0]
        notes = ("machine disks not known for 1 machine", "machine disks not priced: no list price for P10 LRS in here")
        self.assertEqual(
            cluster_issues(replace(cluster, gpu_machines=1, cost_notes=notes)),
            f"1 GPU machine left as it is; {notes[0]}; {notes[1]}",
        )

    def test_nodes_that_are_not_machines_are_counted_with_why(self) -> None:
        """One node is named in the singular, and three in the plural."""
        cluster = clusters_of("aks-public").clusters[0]
        why = "not counted: Fargate, virtual and AKS-hosted nodes, and nodes that give pods no room, are not machines"
        self.assertEqual(cluster_issues(replace(cluster, not_machines=1)), f"1 node {why}")
        self.assertEqual(cluster_issues(replace(cluster, not_machines=3)), f"3 nodes {why}")

    def test_pools_without_a_model_of_a_new_machine_are_named_by_their_reasons(self) -> None:
        """One reason, and two in the order the result gives them."""
        cluster = clusters_of("aks-public").clusters[0]
        capacity = "its Standard_D4s_v5 nodes don't give their capacity"
        listed = "the region's list of machine types has no Standard_D4s_v9"
        one, two = (replace(cluster, cheaper_types=each) for each in ((listed,), (capacity, listed)))
        self.assertEqual(cluster_issues(one), f"cheaper machine types not counted: {listed}")
        self.assertEqual(cluster_issues(two), f"cheaper machine types not counted: {capacity}; {listed}")

    def test_unread_autoscalers_and_machines_with_no_spot_price_are_named_with_why(self) -> None:
        """Fewer copies weren't counted, as no autoscaler could be read, and no machine's type has a spot price.

        Neither the machines' disks nor Defender for Containers' plan could be read, so the row gives four reasons.
        """
        cluster = clusters_of("aks-quiet-hours-not-counted").clusters[0]
        self.assertEqual(
            cluster_issues(cluster),
            "machine disks not readable: access denied; Defender for Containers fee not known: access denied; "
            "fewer than 20% of the machines on spot: no spot price for Standard_D4s_v5 in westeurope; "
            "fewer copies and autoscalers at quiet times not counted: cannot list "
            f"horizontalpodautoscalers.autoscaling: {ACCESS_DENIED}",
        )

    def test_unread_volumes_are_named_once_with_what_they_leave_in_place(self) -> None:
        """The pods with volume claims stay on their machines, and the row says why."""
        cluster = clusters_of("aks-volumes-not-read").clusters[0]
        self.assertEqual(
            cluster_issues(cluster),
            f"pods with volume claims left in place: cannot list persistentvolumes: {ACCESS_DENIED}",
        )

    def test_a_cluster_with_every_step_counted_names_nothing(self) -> None:
        """The quiet-hours cluster read in full, with spot prices, has no reason to give."""
        self.assertEqual(cluster_issues(clusters_of("aks-quiet-hours").clusters[0]), "")
