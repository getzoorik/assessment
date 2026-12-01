"""AWS's metrics of EC2 instances and their EBS volumes, on made-up answers of CloudWatch."""

from typing import AbstractSet, List, Mapping, Sequence

from tests.replay.disks import (
    CLOUDWATCH_HOUR,
    cloudwatch,
    metric_data,
    metric_data_args,
    types_call,
)
from tests.replay.recording import Call
from tests.replay.scenarios import ACCOUNT, EU, Json, aws_call, aws_failure, instance, instances_args
from tests.unit.clis import CloudTestCase, WatchingRunner
from zoorik.cloud.aws import AwsCli
from zoorik.cloud.started import StartedCommands
from zoorik.errors import CommandFailed, NotMeasured
from zoorik.metrics.aws import AwsUse
from zoorik.metrics.model import Load, MachineUse, MetricKey, metric_window

GIB = 2**30
LATER = "2026-01-04T11:00:00+00:00"
# An instance's start before the metric window, and in it.
BEFORE = "2025-12-22T08:59:59+00:00"
WITHIN = "2025-12-22T09:00:01+00:00"
ONE = MetricKey("i-01", ACCOUNT, EU)
AGENTS = ["cloudwatch", "list-metrics", "--namespace", "CWAgent", "--metric-name", "mem_used_percent", "--region", EU]
TYPES = ["ec2", "describe-instance-types", "--region", EU]
# The agent's series of one instance, as it reports it.
AGENT = {"InstanceId": "i-01", "InstanceType": "m6i.2xlarge"}


def instances(*records: Json) -> List[Call]:
    """Make the answers that list a region's instances and its instance types: m6i.2xlarge, and m4.xlarge on Xen."""
    return [
        aws_call(instances_args(EU), {"Reservations": [{"ReservationId": "r-01", "Instances": list(records)}]}),
        types_call(),
    ]


def agents(*dimensions: Mapping[str, str]) -> Call:
    """Make CloudWatch's answer of the memory series its agents report."""
    metrics = [
        {
            "Namespace": "CWAgent",
            "MetricName": "mem_used_percent",
            "Dimensions": [{"Name": name, "Value": value} for name, value in found.items()],
        }
        for found in dimensions
    ]
    return aws_call(AGENTS, {"Metrics": metrics})


def machine(cpu: Mapping[str, float], *figures: Mapping[str, float], short: AbstractSet[str] = frozenset()) -> Call:
    """Make CloudWatch's answer about i-01: its CPU, network in and out, and its agent's series for each figure more."""
    asked = [("AWS/EC2", name, {"InstanceId": "i-01"}) for name in ("CPUUtilization", "NetworkIn", "NetworkOut")]
    agent = [("CWAgent", "mem_used_percent", AGENT) for _ in figures[2:]]
    return aws_call(metric_data_args([*asked, *agent], short), metric_data([cpu, *figures]))


def every_5_minutes(hour: int, *minutes: int) -> Mapping[str, float]:
    """Make CPU figures of an hour's times, each of 5 minutes and 10%."""
    return {f"2026-01-04T{hour}:{minute:02}:00+00:00": 10.0 for minute in minutes}


class AwsUseCase(CloudTestCase):
    """A test that reads metrics through one AwsUse, on made-up answers."""

    runner: WatchingRunner

    def use(self, *calls: Call) -> AwsUse:
        """Read the region's instances and volumes on calls."""
        host, self.runner = self.host(calls)
        return AwsUse(AwsCli(host, StartedCommands()))

    def machine(self, *calls: Call, launched: str = BEFORE) -> MachineUse:
        """Give what i-01, an m6i.2xlarge of 32 GiB started at a time, did on calls."""
        listed = instances({**instance(1, "m6i.2xlarge", []), "LaunchTime": launched})
        return self.use(*listed, *calls).machine(ONE, metric_window(self.clock))


class VolumesTest(AwsUseCase):
    """AwsUse.disk."""

    def test_an_hours_maximum_is_its_busiest_minute_so_a_sixtieth_is_per_second(self) -> None:
        """6,000 reads and 6,000 writes in the busiest minute are 100 a second each; bytes alike."""
        listed = instances(instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01")]))
        use = self.use(*listed, cloudwatch({"vol-01": (6000, 6000, 600e6, 300e6), "vol-root-01": ()}))
        window = metric_window(self.clock)
        self.assertEqual(use.disk("vol-01", ONE, 0, window), {CLOUDWATCH_HOUR: Load(200, 15e6, 100, 5e6)})
        self.assertEqual(use.disk("vol-root-01", ONE, -1, window), {})
        self.assertEqual(len(self.runner.runs), 3)

    def test_volumes_are_read_25_a_call(self) -> None:
        """26 instances have 26 root volumes: the first 25 in one call of 100 series, the last in one of 4."""
        names = [f"vol-root-0{number}" for number in range(100, 126)]
        calls = [cloudwatch(dict.fromkeys(part, ())) for part in (names[:25], names[25:])]
        use = self.use(*instances(*(instance(number, "m6i.2xlarge", []) for number in range(100, 126))), *calls)
        window = metric_window(self.clock)
        self.assertEqual([use.disk(name, ONE, 0, window) for name in names], [{}] * 26)

    def test_a_volume_on_an_older_instance_type_is_not_measured(self) -> None:
        """AWS gives no busiest minute on a type that isn't Nitro, so nothing is asked of CloudWatch."""
        use = self.use(*instances(instance(1, "m4.xlarge", [("/dev/sdf", "vol-01")])))
        with self.assertRaises(NotMeasured) as caught:
            use.disk("vol-01", ONE, 0, metric_window(self.clock))
        self.assertEqual(str(caught.exception), "AWS gives a volume's busiest minute only on a Nitro instance type")

    def test_a_volume_cloudwatch_fails_on_leaves_out_only_itself(self) -> None:
        """One of vol-01's four series failed; the root volume is measured."""
        answered = metric_data([{CLOUDWATCH_HOUR: 60.0}] * 8)
        results = answered["MetricDataResults"]
        assert isinstance(results, list)
        results[1]["StatusCode"] = "InternalError"
        asked = cloudwatch({"vol-01": (), "vol-root-01": ()})
        listed = instances(instance(1, "m6i.2xlarge", [("/dev/sdf", "vol-01")]))
        use = self.use(*listed, aws_call(asked.argv[1:-2], answered))
        window = metric_window(self.clock)
        with self.assertRaisesRegex(CommandFailed, r"^CloudWatch gave no figures \(InternalError\)$"):
            use.disk("vol-01", ONE, 0, window)
        self.assertEqual(use.disk("vol-root-01", ONE, -1, window), {CLOUDWATCH_HOUR: Load(2, 2, 1, 1)})


class MachineTest(AwsUseCase):
    """AwsUse.machine."""

    def test_a_machine_is_its_busiest_minutes_and_the_hours_it_ran(self) -> None:
        """Two hours with CPU figures, 70% at most; 12,000,000 bytes out in the busiest minute, 200,000 a second."""
        found = self.machine(
            agents(), machine({CLOUDWATCH_HOUR: 70.0, LATER: 5.0}, {LATER: 6e6}, {CLOUDWATCH_HOUR: 12e6})
        )
        self.assertEqual(found, MachineUse(2, 70.0, None, "", 2e5, None, {}, {}))

    def test_an_instance_that_started_in_the_window_ran_the_times_between_its_first_and_its_last(self) -> None:
        """It ran some of the 5 minutes at 10:55 and at 11:20, and all of the 4 between: 20 minutes."""
        figures = {**every_5_minutes(10, 55), **every_5_minutes(11, 0, 5, 10, 15, 20)}
        call = machine(figures, {}, {}, short={"CPUUtilization"})
        for launched in (WITHIN, ""):
            with self.subTest(launched=launched):
                found = self.machine(agents(), call, launched=launched)
                self.assertEqual((found.hours, found.cpu), (1 / 3, 10.0))

    def test_an_instance_that_starts_each_hour_for_minutes_did_not_run_all_day(self) -> None:
        """In each of 14 hours it has the figures of two times, neither of which it is sure to have run all of."""
        figures = {stamp: cpu for hour in range(10, 24) for stamp, cpu in every_5_minutes(hour, 0, 5).items()}
        found = self.machine(agents(), machine(figures, {}, {}, short={"CPUUtilization"}), launched=WITHIN)
        self.assertEqual(found.hours, 0)

    def test_an_instance_ran_no_time_beside_the_first_or_the_last_there_is(self) -> None:
        """Nothing comes before the year 1 or after the year 9999, and nothing is written as a time that isn't one."""
        for stamp in ("0001-01-01T00:00:00+00:00", "9999-12-31T23:55:00+00:00", "2026-01-04T11:00Z", "now"):
            figures = {**every_5_minutes(11, 0, 5, 10), stamp: 10.0}
            with self.subTest(stamp):
                call = machine(figures, {}, {}, short={"CPUUtilization"})
                self.assertEqual(self.machine(agents(), call, launched=WITHIN).hours, 1 / 12)

    def test_an_agent_covers_the_hours_of_an_instance_that_started_in_the_window(self) -> None:
        """Its memory is read by hours, and its CPU every 5 minutes: 75% used in the only hour leaves 8 GiB."""
        calls = (
            agents(AGENT),
            machine(every_5_minutes(11, 0, 5), {}, {}, {LATER: 75.0}, short={"CPUUtilization"}),
        )
        self.assertEqual(self.machine(*calls, launched=WITHIN).memory_left, 8.0 * GIB)

    def test_the_network_is_the_larger_of_what_came_in_and_went_out(self) -> None:
        """18,000,000 bytes in and 6,000,000 out: 300,000 a second."""
        self.assertEqual(self.machine(agents(), machine({}, {LATER: 18e6}, {LATER: 6e6})).sent, 3e5)

    def test_an_instance_with_no_figures_has_none(self) -> None:
        """It didn't run in the window."""
        found = self.machine(agents(), machine({}, {}, {}))
        self.assertEqual(found, MachineUse(0, None, None, "", None, None, {}, {}))

    def test_an_agents_memory_is_what_its_tightest_minute_left(self) -> None:
        """75% used at most of the type's 32 GiB leaves 8 GiB; another instance's agent says nothing of this one."""
        other = {"InstanceId": "i-02"}
        hours = {CLOUDWATCH_HOUR: 40.0, LATER: 10.0}
        found = self.machine(agents(AGENT, other, {}), machine(hours, {}, {}, {CLOUDWATCH_HOUR: 75.0, LATER: 20.0}))
        self.assertEqual(found.memory_left, 8.0 * GIB)

    def test_an_agent_with_two_series_gives_the_fuller_one(self) -> None:
        """It reported 50% under some dimensions and 75% under others, each in an hour of its own."""
        hours = {CLOUDWATCH_HOUR: 40.0, LATER: 10.0}
        calls = (agents(AGENT, AGENT), machine(hours, {}, {}, {CLOUDWATCH_HOUR: 50.0}, {LATER: 75.0}))
        self.assertEqual(self.machine(*calls).memory_left, 8.0 * GIB)

    def test_an_agent_with_two_series_of_one_hour_gives_the_fuller_one(self) -> None:
        """Both reported the one hour the instance ran: 50% and 75%."""
        calls = (agents(AGENT, AGENT), machine({LATER: 40.0}, {}, {}, {LATER: 75.0}, {LATER: 50.0}))
        self.assertEqual(self.machine(*calls).memory_left, 8.0 * GIB)

    def test_an_agent_that_missed_hours_says_nothing_of_the_memory(self) -> None:
        """It was installed after the first hour, whose memory nobody knows."""
        hours = {CLOUDWATCH_HOUR: 40.0, LATER: 10.0}
        self.assertIsNone(self.machine(agents(AGENT), machine(hours, {}, {}, {LATER: 20.0})).memory_left)

    def test_agents_that_cant_be_listed_leave_out_the_memory_alone(self) -> None:
        """The reason is kept, and the rest is measured."""
        refused = aws_failure(AGENTS, "An error occurred (AccessDenied) when calling ListMetrics\n")
        found = self.machine(refused, machine({LATER: 10.0}, {}, {}))
        self.assertEqual((found.cpu, found.memory_left), (10.0, None))
        self.assertEqual(found.memory_note, "memory use not readable: access denied")

    def test_an_agent_cloudwatch_fails_on_leaves_out_the_memory_alone(self) -> None:
        """The reason is kept, and the rest is measured."""
        call = machine({LATER: 10.0}, {}, {}, {LATER: 20.0})
        answered = metric_data([{LATER: 10.0}, {}, {}, {LATER: 20.0}])
        results = answered["MetricDataResults"]
        assert isinstance(results, list)
        results[3]["StatusCode"] = "InternalError"
        found = self.machine(agents(AGENT), aws_call(call.argv[1:-2], answered))
        self.assertEqual((found.hours, found.cpu, found.memory_left), (1, 10.0, None))
        self.assertEqual(found.memory_note, "memory use not readable: CloudWatch gave no figures (InternalError)")

    def test_types_that_cant_be_listed_leave_out_the_memory_alone(self) -> None:
        """How much memory the instance has isn't known, so no agent is asked; the rest is measured."""
        listed = instances({**instance(1, "m6i.2xlarge", []), "LaunchTime": BEFORE})[0]
        refused = aws_failure(TYPES, "An error occurred (UnauthorizedOperation) when calling DescribeInstanceTypes\n")
        use = self.use(listed, refused, machine({LATER: 10.0}, {}, {}))
        found = use.machine(ONE, metric_window(self.clock))
        self.assertEqual((found.hours, found.cpu, found.memory_left), (1, 10.0, None))
        self.assertEqual(found.memory_note, "memory use not readable: access denied")

    def test_an_instance_cloudwatch_fails_on_is_not_measured(self) -> None:
        """One of its three series failed."""
        answered = metric_data([{LATER: 10.0}, {}, {}])
        results = answered["MetricDataResults"]
        assert isinstance(results, list)
        results[0]["StatusCode"] = "InternalError"
        call = aws_call(machine({LATER: 10.0}, {}, {}).argv[1:-2], answered)
        with self.assertRaisesRegex(CommandFailed, r"^CloudWatch gave no figures \(InternalError\)$"):
            self.machine(agents(), call)

    def test_an_instance_of_a_type_that_is_not_listed_has_the_rest_measured(self) -> None:
        """Its agent says what share of its memory is in use, and nothing says of how much."""
        listed = instances({**instance(1, "x9.large", []), "LaunchTime": BEFORE})
        use = self.use(*listed, agents(AGENT), machine({LATER: 10.0}, {}, {}, {LATER: 75.0}))
        found = use.machine(ONE, metric_window(self.clock))
        self.assertEqual((found.hours, found.cpu, found.memory_left), (1, 10.0, None))

    def test_instances_are_read_25_a_call(self) -> None:
        """26 instances are a call of 25 with 3 series each, and one of 1."""
        ids = [f"i-0{number}" for number in range(100, 126)]

        def answered(part: Sequence[str]) -> Call:
            names = ("CPUUtilization", "NetworkIn", "NetworkOut")
            asked = [("AWS/EC2", name, {"InstanceId": item}) for item in part for name in names]
            call = metric_data_args(asked, {"CPUUtilization"})
            return aws_call(call, metric_data([{LATER: 1.0} for _ in asked]))

        listed = instances(*(instance(number, "m6i.2xlarge", []) for number in range(100, 126)))
        use = self.use(*listed, agents(), answered(ids[:25]), answered(ids[25:]))
        window = metric_window(self.clock)
        found = [use.machine(MetricKey(item, ACCOUNT, EU), window).cpu for item in ids]
        self.assertEqual(found, [1.0] * 26)
