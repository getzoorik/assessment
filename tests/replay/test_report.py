"""The report on the parts' results: page 1's sums, rows and headline, and why a cluster's steps weren't all counted."""

import unittest
from dataclasses import replace

from tests.replay.test_disks import result_of as disks_of
from tests.replay.test_kubernetes import ACCESS_DENIED
from tests.replay.test_kubernetes import result_of as clusters_of
from zoorik.cloud.keys import AZURE
from zoorik.kubernetes.discovery import NO_NAME
from zoorik.kubernetes.model import KubernetesResult, WorkloadResult
from zoorik.kubernetes.steps import SHARED_ASSUMPTION, SHARED_ROW, bare_pods, gp3_disks, quiet_times, spot, startup
from zoorik.report.blocks import Cell
from zoorik.report.closing import LeftOut, cluster_issues, left_out
from zoorik.report.figures import saving_cell
from zoorik.report.kubernetes_pages import NO_ROOM, RAISED, pool_row, workload_row
from zoorik.report.names import Names
from zoorik.report.pdf import MUTED
from zoorik.report.summary import DISKS_ROW, Row, Summary, saved_by, summary

NAMES = Names("0123456789abcdef", anonymize=False)
NO_CLUSTERS = KubernetesResult((), (), (), {})


class PageOneTest(unittest.TestCase):
    """summary and saved_by, on the parts' results for made-up estates."""

    def test_today_is_the_machines_of_the_clusters_plus_the_disks(self) -> None:
        """The cost today is the Kubernetes total plus DisksResult.today: $830 + $200, and $244 + $24 after."""
        clusters, disks = clusters_of("aks-public"), disks_of("linux-vm")
        figures = summary(clusters, disks)
        self.assertEqual((figures.today, figures.after), (clusters.today + disks.today, clusters.after + disks.after))
        self.assertEqual((figures.today, figures.after, figures.saving, figures.share), (1030, 268, 762, 74))

    def test_the_rows_add_up_to_the_saving(self) -> None:
        """Each row the steps count in, then disks: together exactly the saving."""
        for kubernetes, disk in (
            ("aks-public", "linux-vm"),
            ("aks-quiet-hours", "linux-vm"),
            ("eks-node-kinds", "ebs-types"),
            ("aks-private", "declined"),
        ):
            with self.subTest(kubernetes=kubernetes, disks=disk):
                figures = summary(clusters_of(kubernetes), disks_of(disk))
                self.assertEqual(sum(row.saving for row in figures.rows), figures.saving)

    def test_a_part_with_no_cost_today_has_no_row(self) -> None:
        """A stopped cluster costs nothing today, so only the disks row applies."""
        figures = summary(clusters_of("aks-stopped"), disks_of("linux-vm"))
        self.assertEqual(figures.rows, (Row(DISKS_ROW, 176, ""),))

    def test_the_rows_that_rest_on_an_assumption_state_it(self) -> None:
        """One big pool, steps 5 to 8 and step 10 rest on an assumption each, which their rows carry; no other does."""
        figures = summary(clusters_of("aks-quiet-hours"), disks_of("linux-vm"))
        self.assertEqual(
            figures.rows,
            (
                Row(SHARED_ROW, 498, SHARED_ASSUMPTION),
                Row("cheaper machine types", 0, ""),
                Row(startup.ROW, 0, startup.ASSUMPTION),
                Row(bare_pods.ROW, 0, bare_pods.ASSUMPTION),
                Row(quiet_times.COPIES_ROW, 83, quiet_times.COPIES_ASSUMPTION),
                Row(quiet_times.AUTOSCALERS_ROW, 83, quiet_times.AUTOSCALERS_ASSUMPTION),
                Row(gp3_disks.ROW, 0, ""),
                Row(spot.ROW, 117, spot.ASSUMPTION),
                Row(DISKS_ROW, 176, ""),
            ),
        )

    def test_the_share_rounds_halves_up(self) -> None:
        """$1 of $8 is 12.5%, written 13%; rounding halves to even would write 12%."""
        self.assertEqual(Summary(8, 7, (Row(DISKS_ROW, 1, ""),)).share, 13)

    def test_the_headline_names_only_the_rows_that_saved_something(self) -> None:
        """A private cluster saves on its bare pods and on spot, beside a VM that saves; the public one in four rows.

        The quiet-hours cluster saves in every row but cheaper machine types and start-up containers.
        """
        private = saved_by(summary(clusters_of("aks-private"), disks_of("linux-vm")).rows)
        self.assertEqual(private, "pods that nothing recreates, spot, and disks")
        public = saved_by(summary(clusters_of("aks-public"), disks_of("linux-vm")).rows)
        self.assertEqual(
            public,
            "smaller pods, spare machines and one big pool, cheaper machine types, fewer copies at quiet times, spot, "
            "and disks",
        )
        quiet = saved_by(summary(clusters_of("aks-quiet-hours"), disks_of("linux-vm")).rows)
        self.assertEqual(
            quiet,
            "smaller pods, spare machines and one big pool, fewer copies at quiet times, autoscalers at quiet times, "
            "spot, and disks",
        )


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
