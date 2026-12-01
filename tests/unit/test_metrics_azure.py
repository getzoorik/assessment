"""Azure's metrics of VMs and their disks, on made-up answers of Azure Monitor."""

import json
from typing import List, Mapping, Sequence

from tests.replay.disks import (
    AZURE_CLOUD,
    HOUR_ONE,
    HOUR_TWO,
    changes,
    data_metrics,
    disk_id,
    graph_args,
    hour,
    monitor,
    monitor_args,
    series,
    set_id,
    vm_id,
    vm_metrics,
    vm_row,
)
from tests.replay.recording import Call
from tests.replay.scenarios import AZURE_SCOPE, REGION, SUB, Json, az_call, az_failure
from tests.unit.clis import CloudTestCase, WatchingRunner
from zoorik.cloud import azure as azure_cloud
from zoorik.cloud.azure import AzureCli
from zoorik.cloud.started import StartedCommands
from zoorik.errors import AccessDenied, AssessmentError, CommandFailed, NotMeasured
from zoorik.metrics.azure import DATA_METRICS, DETACHED, MACHINE_METRICS, MEMORY, AzureUse
from zoorik.metrics.model import OS_DISK, Average, Load, MachineUse, MetricKey, metric_window, peak_of

GIB = 2**30
FIGURES = "Maximum,Minimum,Average,Count"
DISK = disk_id("data-one")


def key(vm: str) -> MetricKey:
    """Name a VM whose metrics are read, as its record writes its id."""
    return MetricKey(vm_id(vm), SUB, REGION)


def listing(*vms: str) -> List[Call]:
    """Make Resource Graph's answers that list the VMs, each with a data disk or not."""
    return [
        az_call(graph_args(azure_cloud.SUBSCRIPTIONS_QUERY), {"data": [{"subscriptionId": SUB}]}),
        az_call(graph_args(azure_cloud.VM_QUERY), {"data": [vm_row(vm, []) for vm in vms]}),
    ]


def point(stamp: str, **figures: float) -> Json:
    """Make one point of a metric."""
    return {"timeStamp": stamp, **figures}


def metric(name: str, *points: Json) -> Json:
    """Make a metric that has no LUN, with its points."""
    return series(name, {None: points})


# The CPU of a VM that ran for a whole hour.
CPU_HOUR = metric("Percentage CPU", point(HOUR_ONE, maximum=5.0, count=120))


def machines(values: Mapping[str, Sequence[Json]]) -> Call:
    """Make Azure Monitor's answer about VMs, their data disks apart: the metrics given of each, and no other."""
    args = monitor_args(list(values), MACHINE_METRICS, aggregation=FIGURES)
    return az_call(args, {"values": [vm_metrics(vm, metrics) for vm, metrics in values.items()]})


def memory_by_minutes(values: Mapping[str, Sequence[float]]) -> Call:
    """Make Azure Monitor's answer about the memory left in each minute, of some VMs."""
    args = monitor_args(list(values), (MEMORY,), interval="PT1M", aggregation="Minimum")
    found = {
        vm: [point(f"2026-01-04T10:{minute:02}:00Z", minimum=value) for minute, value in enumerate(minutes)]
        for vm, minutes in values.items()
    }
    return az_call(args, {"values": [vm_metrics(vm, [metric(MEMORY, *points)]) for vm, points in found.items()]})


class AzureUseCase(CloudTestCase):
    """A test that reads metrics through one AzureUse, on made-up answers."""

    runner: WatchingRunner

    def use(self, *calls: Call) -> AzureUse:
        """Read the subscription's VMs on calls."""
        host, self.runner = self.host(calls)
        return AzureUse(AzureCli(host, StartedCommands()), AZURE_SCOPE)

    def machine(self, *calls: Call, vm: str = "vm-one") -> MachineUse:
        """Give what a VM did, on calls."""
        return self.use(*calls).machine(key(vm), metric_window(self.clock))


class DisksTest(AzureUseCase):
    """AzureUse.disk."""

    def test_the_busiest_minute_counts_and_not_the_hours_average(self) -> None:
        """Minutes of 100, 2,561 and 90 reads a second: the hour's busiest is 2,561, and its mean is 917.

        (100 + 2,561 + 90) / 3 = 917.
        """
        busy = {name: {**points, "average": 0.0} for name, points in hour(HOUR_ONE, (2561, 0), (0, 0)).items()}
        busy[DATA_METRICS[0]] = point(HOUR_ONE, maximum=2561, average=917)
        use = self.use(*listing("vm-one"), *monitor({"vm-one": {0: [busy]}}))
        self.assertEqual(use.disk(DISK, key("vm-one"), 0, metric_window(self.clock)), {HOUR_ONE: Load(2561, 0, 0, 0)})

    def test_an_hour_adds_reads_and_writes_and_an_hour_with_no_maximum_is_left_out(self) -> None:
        """The busiest minute of each metric adds up; an hour that has only an Average had no Maximum."""
        quiet = hour(HOUR_TWO, (9000, 9000), (9e8, 9e8), field="average")
        hours = [hour(HOUR_ONE, (300, 200), (20e6, 10e6)), quiet]
        use = self.use(*listing("vm-one"), *monitor({"vm-one": {0: hours}}))
        hourly = use.disk(DISK, key("vm-one"), 0, metric_window(self.clock))
        self.assertEqual(hourly, {HOUR_ONE: Load(500, 30e6, 200, 10e6)})

    def test_each_lun_has_its_own_hours_however_the_answer_writes_the_dimension(self) -> None:
        """The made-up answer writes Lun for the first disk and LUN for the second.

        Busy in different hours at 700 and 900 IOPS, their peak is 900 + 10 and not 700 + 900.
        """
        first = [hour(HOUR_ONE, (700, 0), (0, 0)), hour(HOUR_TWO, (10, 0), (0, 0))]
        second = [hour(HOUR_ONE, (20, 0), (0, 0)), hour(HOUR_TWO, (900, 0), (0, 0))]
        use = self.use(*listing("vm-one"), *monitor({"vm-one": {0: first, 1: second}}))
        window = metric_window(self.clock)
        found = [use.disk(DISK, key("vm-one"), lun, window) for lun in (0, 1)]
        self.assertEqual([hours[HOUR_TWO].iops for hours in found], [10, 900])
        self.assertEqual(peak_of(found, 1e6).iops, 910)

    def test_figures_of_no_lun_are_no_disks(self) -> None:
        """Azure Monitor gave a series without one, and one it names oddly."""
        points = [point(HOUR_ONE, maximum=9, average=9)]
        named = series(DATA_METRICS[0], {0: [point(HOUR_ONE, maximum=7, average=7)], None: points})
        odd = json.loads(json.dumps(series(DATA_METRICS[0], {1: points})).replace('"1"', '"one"'))
        args = monitor_args(["vm-one"], DATA_METRICS, aggregation="Maximum,Average", filter="LUN eq '*'", top="500")
        answer = az_call(args, {"values": [vm_metrics("vm-one", [named, odd])]})
        use = self.use(*listing("vm-one"), AZURE_CLOUD, changes(), answer)
        self.assertEqual(
            [use.disk(DISK, key("vm-one"), lun, metric_window(self.clock)) for lun in (0, 1)],
            [{HOUR_ONE: Load(7, 0, 0, 0)}, {}],
        )

    def test_a_lun_with_no_figures_has_none(self) -> None:
        """Nothing was at LUN 5 in the window."""
        use = self.use(*listing("vm-one"), *monitor({"vm-one": {0: [hour(HOUR_ONE, (1, 1), (1, 1))]}}))
        self.assertEqual(use.disk(DISK, key("vm-one"), 5, metric_window(self.clock)), {})

    def test_the_os_disk_is_measured_by_the_vms_own_metrics(self) -> None:
        """Its busiest minutes of an hour: 40 reads and 60 writes a second, 1 MB and 2 MB."""
        names = ("Read Operations/Sec", "Write Operations/Sec", "Read Bytes/sec", "Write Bytes/sec")
        found = [metric(f"OS Disk {name}", point(HOUR_ONE, maximum=n)) for name, n in zip(names, (40, 60, 1e6, 2e6))]
        use = self.use(*listing("vm-one"), AZURE_CLOUD, changes(), machines({"vm-one": found}))
        hourly = use.disk(DISK, key("vm-one"), OS_DISK, metric_window(self.clock))
        self.assertEqual(hourly, {HOUR_ONE: Load(100, 3e6, 60, 2e6)})

    def test_a_disk_that_a_vm_let_go_in_the_window_is_not_measured(self) -> None:
        """Whatever case its record writes its id in; a disk that was only attached is measured, as is any other."""
        let_go: Json = {"id": DISK.lower(), "heldBy": vm_id("vm-two")}
        taken: Json = {"id": disk_id("data-two").lower(), "heldBy": ""}
        hours = {0: [hour(HOUR_ONE, (1, 0), (0, 0))], 1: [hour(HOUR_ONE, (2, 0), (0, 0))]}
        use = self.use(*listing("vm-one"), *monitor({"vm-one": hours}, let_go, taken))
        window = metric_window(self.clock)
        with self.assertRaises(NotMeasured) as caught:
            use.disk(DISK.upper(), key("vm-one"), 0, window)
        self.assertEqual(str(caught.exception), DETACHED)
        self.assertEqual(DETACHED, "its disk was detached in the last 14 days, so its activity is not known")
        self.assertEqual(use.disk(disk_id("data-two"), key("vm-one"), 1, window)[HOUR_ONE].iops, 2)

    def test_where_the_changes_cant_be_read_no_disk_is_measured(self) -> None:
        """Which disks moved can't be told, so each disk gives the reason, and the query is made once."""
        refused = az_failure(graph_args(azure_cloud.CHANGES_QUERY), "ERROR: (AuthorizationFailed) no access\n")
        use = self.use(*listing("vm-one"), refused)
        for lun in (0, 1):
            with self.assertRaisesRegex(AccessDenied, "^access denied$"):
                use.disk(DISK, key("vm-one"), lun, metric_window(self.clock))


class BatchesTest(AzureUseCase):
    """Which VMs one call reads."""

    def test_vms_are_read_20_a_call_each_call_once(self) -> None:
        """45 VMs are calls of 20, 20 and 5, by their ids in lowercase; a VM asked twice is read once."""
        names = [f"VM-{number:02}" for number in range(45)]
        calls = [data_metrics({name: {} for name in names[at : at + 20]}) for at in (0, 20, 40)]
        use = self.use(*listing(*names), AZURE_CLOUD, changes(), *calls)
        for name in [*names, *names]:
            self.assertEqual(use.disk(DISK, key(name), 0, metric_window(self.clock)), {})
        bodies = [json.loads(argv[-4]) for argv in self.runner.argvs if "getBatch" in " ".join(argv)]
        self.assertEqual([len(body["resourceids"]) for body in bodies], [20, 20, 5])
        self.assertEqual(bodies[2]["resourceids"][0], vm_id("VM-40").lower())

    def test_a_batch_is_of_one_region(self) -> None:
        """The VM of another region isn't asked of this one's Azure Monitor."""
        rows = [vm_row("vm-one", []), vm_row("vm-two", [], location="northeurope")]
        calls = [listing()[0], az_call(graph_args(azure_cloud.VM_QUERY), {"data": rows})]
        use = self.use(*calls, *monitor({"vm-one": {}}))
        self.assertEqual(use.disk(DISK, key("vm-one"), 0, metric_window(self.clock)), {})

    def test_the_vms_of_uniform_scale_sets_are_listed_and_read_apart(self) -> None:
        """They are a type of their own to Azure Monitor, and the other VMs' listing isn't read for them."""
        vm = f"{set_id('web')}/virtualMachines/0"
        listed = az_call(graph_args(azure_cloud.SET_VM_QUERY), {"data": [vm_row("web_0", [], id=vm)]})
        ask = monitor_args(
            [],
            DATA_METRICS,
            metricnamespace="Microsoft.Compute/virtualMachineScaleSets/virtualMachines",
            aggregation="Maximum,Average",
            filter="LUN eq '*'",
            top="500",
        )
        found = series(DATA_METRICS[0], {0: [point(HOUR_ONE, maximum=7)]})
        values = {"values": [{**vm_metrics("web_0", [found]), "resourceid": vm.lower()}]}
        call = az_call([*ask[:-1], json.dumps({"resourceids": [vm.lower()]})], values)
        use = self.use(listing()[0], listed, AZURE_CLOUD, changes(), call)
        hourly = use.disk(DISK, MetricKey(vm, SUB, REGION), 0, metric_window(self.clock))
        self.assertEqual(hourly, {HOUR_ONE: Load(7, 0, 0, 0)})

    def test_a_vm_azure_monitor_leaves_out_or_fails_on_leaves_out_only_itself(self) -> None:
        """One VM isn't in the answer and one has a metric with an error; the third is measured."""
        failed = {**series(DATA_METRICS[0], {}), "errorCode": "InternalError"}
        good = [series(DATA_METRICS[0], {0: [point(HOUR_ONE, maximum=7)]})]
        args = monitor_args(
            ["vm-a", "vm-b", "vm-c"], DATA_METRICS, aggregation="Maximum,Average", filter="LUN eq '*'", top="500"
        )
        values = {"values": [vm_metrics("vm-b", [failed]), vm_metrics("vm-c", good)]}
        use = self.use(*listing("vm-a", "vm-b", "vm-c"), AZURE_CLOUD, changes(), az_call(args, values))

        def asked(vm: str) -> str:
            try:
                hours = use.disk(DISK, key(vm), 0, metric_window(self.clock))
            except AssessmentError as error:
                self.assertIsInstance(error, CommandFailed)
                return str(error)
            return str(hours[HOUR_ONE].iops)

        self.assertEqual(
            [asked(vm) for vm in ("vm-a", "vm-b", "vm-c")],
            ["Azure Monitor gave no metrics", "Azure Monitor gave no metrics (InternalError)", "7.0"],
        )

    def test_a_vm_azure_monitor_leaves_out_takes_no_other_with_it(self) -> None:
        """What the VMs did, their data disks apart, says nothing of vm-a."""
        args = monitor_args(["vm-a", "vm-b"], MACHINE_METRICS, aggregation=FIGURES)
        values = {"values": [vm_metrics("vm-b", [metric("Percentage CPU", point(HOUR_ONE, maximum=7, count=120))])]}
        data = data_metrics({"vm-a": {}, "vm-b": {}})
        use = self.use(*listing("vm-a", "vm-b"), AZURE_CLOUD, az_call(args, values), data)
        with self.assertRaisesRegex(CommandFailed, "^Azure Monitor gave no metrics$"):
            use.machine(key("vm-a"), metric_window(self.clock))
        self.assertEqual(use.machine(key("vm-b"), metric_window(self.clock)).cpu, 7.0)


class MachineTest(AzureUseCase):
    """AzureUse.machine."""

    def reads(self, *metrics: Json) -> List[Call]:
        """Make the answers that measure one VM with no data disk, with the metrics given."""
        return [*listing("vm-one"), AZURE_CLOUD, machines({"vm-one": metrics}), data_metrics({"vm-one": {}})]

    def test_the_metrics_by_their_own_names(self) -> None:
        """Azure Monitor refuses a whole call that names one it doesn't have."""
        of_a_vm = ("Percentage CPU", "Available Memory Bytes", "Network Out Total")
        of_a_disk = ("Read Operations/Sec", "Write Operations/Sec", "Read Bytes/sec", "Write Bytes/sec")
        of_the_os_disk = tuple(f"OS Disk {name}" for name in of_a_disk)
        of_the_temporary_disk = tuple(f"Temp Disk {name}" for name in of_a_disk[:2])
        self.assertEqual(MACHINE_METRICS, (*of_a_vm, *of_the_os_disk, *of_the_temporary_disk))
        self.assertEqual(DATA_METRICS, tuple(f"Data Disk {name}" for name in of_a_disk))

    def test_a_machine_is_its_busiest_and_tightest_minutes_and_the_hours_it_ran(self) -> None:
        """120 CPU samples are an hour and 30 a quarter of one, 55% at most; 4 GiB left at least.

        The network's largest sample is 6,000,000 bytes, one a minute: 100,000 a second.
        """
        found = self.machine(
            *self.reads(
                metric(
                    "Percentage CPU",
                    point(HOUR_ONE, maximum=55.0, count=120),
                    point(HOUR_TWO, maximum=20.0, count=30),
                    point("2026", sum=1),
                ),
                metric(MEMORY, point(HOUR_ONE, minimum=4.0 * GIB), point(HOUR_TWO, minimum=6.0 * GIB)),
                metric("Network Out Total", point(HOUR_ONE, maximum=6e6, count=60), point(HOUR_TWO, count=60)),
            )
        )
        self.assertEqual(found, MachineUse(1.25, 55.0, 4.0 * GIB, "", 1e5, None, {}, {}))

    def test_an_hour_is_at_most_an_hour(self) -> None:
        """It may hold a few samples more than 120."""
        found = self.machine(*self.reads(metric("Percentage CPU", point(HOUR_ONE, maximum=5.0, count=129))))
        self.assertEqual(found.hours, 1.0)

    def test_a_minute_with_several_network_samples_sent_at_most_their_number_times_the_largest(self) -> None:
        """The fullest hour has 110 samples, so 2 a minute at most: 2 x 6,000,000 / 60 = 200,000 a second."""
        points = (point(HOUR_ONE, maximum=6e6, count=110), point(HOUR_TWO, maximum=1e6, count=50))
        self.assertEqual(self.machine(*self.reads(CPU_HOUR, metric("Network Out Total", *points))).sent, 2e5)

    def test_one_sample_more_than_an_hours_minutes_is_a_minute_with_two(self) -> None:
        """61 samples: 2 x 6,000,000 / 60 = 200,000 a second. An hour that doesn't say its number adds nothing.

        An hour with 129 CPU samples has no more than 60 minutes.
        """
        cpu = metric("Percentage CPU", point(HOUR_ONE, maximum=5.0, count=129))
        points = (point(HOUR_ONE, maximum=6e6, count=61), point(HOUR_TWO, maximum=1e6))
        self.assertEqual(self.machine(*self.reads(cpu, metric("Network Out Total", *points))).sent, 2e5)

    def test_an_hour_that_a_vm_ran_in_part_holds_the_samples_of_its_minutes(self) -> None:
        """60 CPU samples are 30 minutes, so 60 of the network are 2 a minute: 2 x 6,000,000 / 60 = 200,000 a second."""
        cpu = metric("Percentage CPU", point(HOUR_ONE, maximum=5.0, count=60), point(HOUR_TWO, maximum=5.0, count=20))
        points = (point(HOUR_ONE, maximum=6e6, count=60), point(HOUR_TWO, maximum=1e6, count=20))
        self.assertEqual(self.machine(*self.reads(cpu, metric("Network Out Total", *points))).sent, 2e5)

    def test_the_network_isnt_known_without_the_samples_a_minute_holds(self) -> None:
        """Azure Monitor gave the largest sample, and not how many there were, or the other way round.

        Or both, and nothing that says how many minutes they were of.
        """
        for points in (point(HOUR_ONE, maximum=6e6), point(HOUR_ONE, count=60)):
            self.assertIsNone(self.machine(*self.reads(CPU_HOUR, metric("Network Out Total", points))).sent)
        both = metric("Network Out Total", point(HOUR_ONE, maximum=6e6, count=60))
        for cpu in ([], [metric("Percentage CPU", point(HOUR_ONE, maximum=5.0))]):
            self.assertIsNone(self.machine(*self.reads(*cpu, both)).sent)

    def test_the_memory_of_a_vm_that_started_is_read_by_minutes(self) -> None:
        """Hours of 0, 4.5 and 5 GiB left: the first is the start's. Its minutes of 0, 4.2 and 4 GiB give 4 GiB."""
        points = [point(f"2026-01-04T{at}:00:00Z", minimum=n * GIB) for at, n in ((10, 0.0), (11, 4.5), (12, 5.0))]
        minutes = memory_by_minutes({"vm-one": (0.0, 4.2 * GIB, 4.0 * GIB, 4.5 * GIB)})
        self.assertEqual(self.machine(*self.reads(metric(MEMORY, *points)), minutes).memory_left, 4.0 * GIB)

    def test_vms_that_started_have_their_memory_read_10_a_call(self) -> None:
        """Of 12 VMs, 11 started, so their minutes are read in calls of 10 and 1; the other's hours are enough."""
        names = [f"vm-{number:02}" for number in range(12)]
        started = {name: [metric(MEMORY, point(HOUR_ONE, minimum=0.0))] for name in names[:11]}
        values = {**started, "vm-11": [metric(MEMORY, point(HOUR_ONE, minimum=1.0))]}
        use = self.use(
            *listing(*names),
            AZURE_CLOUD,
            machines(values),
            data_metrics({name: {} for name in names}),
            memory_by_minutes({name: (0.0, 2.0) for name in names[:10]}),
            memory_by_minutes({"vm-10": (0.0, 3.0)}),
        )
        left = [use.machine(key(name), metric_window(self.clock)).memory_left for name in names]
        self.assertEqual(left, [*([2.0] * 10), 3.0, 1.0])

    def test_a_vm_whose_memory_cant_be_read_by_minutes_has_the_rest_measured(self) -> None:
        """Azure Monitor leaves the VM out of the answer by minutes, or the whole call fails: the reason is kept."""
        args = monitor_args(["vm-one"], (MEMORY,), interval="PT1M", aggregation="Minimum")
        calls = self.reads(
            metric("Percentage CPU", point(HOUR_ONE, maximum=55.0, count=120)),
            metric(MEMORY, point(HOUR_ONE, minimum=0.0)),
        )
        for last, why in (
            (az_call(args, {"values": []}), "Azure Monitor gave no metrics"),
            (az_failure(args, "ERROR: (AuthorizationFailed) no access\n"), "access denied"),
        ):
            found = self.machine(*calls, last)
            with self.subTest(why):
                self.assertEqual((found.hours, found.cpu, found.memory_left), (1.0, 55.0, None))
                self.assertEqual(found.memory_note, f"memory use not readable: {why}")

    def test_a_vm_whose_data_disks_cant_be_read_has_the_rest_measured(self) -> None:
        """Nobody knows what its data disks did, which each of them says for itself."""
        args = monitor_args(["vm-one"], DATA_METRICS, aggregation="Maximum,Average", filter="LUN eq '*'", top="500")
        calls = [
            *listing("vm-one"),
            AZURE_CLOUD,
            machines(
                {
                    "vm-one": [
                        metric("Percentage CPU", point(HOUR_ONE, maximum=55.0, count=120)),
                        metric("OS Disk Read Operations/Sec", point(HOUR_ONE, average=3.0)),
                    ]
                }
            ),
        ]
        for last in (az_call(args, {"values": []}), az_failure(args, "ERROR: (AuthorizationFailed) no access\n")):
            found = self.machine(*calls, last)
            with self.subTest(str(last.outcome)[:40]):
                self.assertEqual((found.hours, found.cpu), (1.0, 55.0))
                self.assertEqual(found.average, {OS_DISK: Average(3.0, 0.0)})

    def test_the_temporary_disks_reads_and_writes_add_up_in_their_hour(self) -> None:
        """30 + 5 in the first hour and 1 + 20 in the second: 35 operations a second in the busiest minute."""
        reads = (point(HOUR_ONE, maximum=30.0), point(HOUR_TWO, maximum=1.0))
        writes = (point(HOUR_ONE, maximum=5.0), point(HOUR_TWO, maximum=20.0))
        found = self.machine(
            *self.reads(
                metric("Temp Disk Read Operations/Sec", *reads), metric("Temp Disk Write Operations/Sec", *writes)
            )
        )
        self.assertEqual(found.local_operations, 35.0)

    def test_a_disks_average_is_over_the_hours_it_has_data_for(self) -> None:
        """LUN 0: (10 + 4) and (2 + 0) operations in two hours, 8 a second; 1,000 bytes in one, 500 over both.

        The OS disk: 3 reads a second in its one hour.
        """
        averages = {
            DATA_METRICS[0]: ((HOUR_ONE, 10.0), (HOUR_TWO, 2.0)),
            DATA_METRICS[1]: ((HOUR_ONE, 4.0), (HOUR_TWO, 0.0)),
            DATA_METRICS[2]: ((HOUR_ONE, 1000.0),),
        }
        values = [
            series(name, {0: [point(stamp, average=value) for stamp, value in points]})
            for name, points in averages.items()
        ]
        args = monitor_args(["vm-one"], DATA_METRICS, aggregation="Maximum,Average", filter="LUN eq '*'", top="500")
        found = self.machine(
            *listing("vm-one"),
            AZURE_CLOUD,
            machines({"vm-one": [metric("OS Disk Read Operations/Sec", point(HOUR_ONE, average=3.0))]}),
            az_call(args, {"values": [vm_metrics("vm-one", values)]}),
        )
        self.assertEqual(found.average, {0: Average(8.0, 500.0), OS_DISK: Average(3.0, 0.0)})
