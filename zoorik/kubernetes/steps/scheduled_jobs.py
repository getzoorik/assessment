"""The customer's own step on scheduled jobs: the machines that only they need run for their hours.

The pods of a CronJob that run when the cluster is read count all month in the steps before. Here they go to copies of
their machines, which they have to themselves for part of the week: as many runs as the schedule starts, each as long as
the longest that the cluster keeps, with an hour for the machine to come and go. The other pods are then packed onto as
few of the machines as hold them, and a CronJob that frees no more than its copies cost, once the fleet has settled,
stays as it is.

A machine that comes for a run and goes after it costs only those hours today, so a CronJob counts only where each of
its machines was there a day or more before the run. A pod stays that couldn't run on a machine of its job's own: one
that has to be beside another, asks for its machine by name, or shares a volume with another app.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

from zoorik.kubectl.api import Snapshot
from zoorik.kubectl.objects import CRON_JOBS, CronJob, Node, Run
from zoorik.kubectl.objects import Pod as ApiPod
from zoorik.kubernetes.collect import owners_of, workload_of
from zoorik.kubernetes.manual import Changed
from zoorik.kubernetes.model import JOBS_POOL, WEEK, ClusterState, Machine, Pod, Rate, Workload
from zoorik.kubernetes.placement import HOSTNAME, node_selected
from zoorik.kubernetes.schedule import runs_a_week
from zoorik.kubernetes.shares import asked
from zoorik.kubernetes.steps import Pipeline, grows, month, without
from zoorik.kubernetes.steps.broken_apps import ASSUMPTION, ROW, TODO, customers
from zoorik.kubernetes.steps.packed import OneBigPool
from zoorik.savings import Kind

HOUR = timedelta(hours=1)
A_WEEK = WEEK * HOUR
# A machine that was there this long before a run wasn't made for it.
STANDING = timedelta(days=1)
# Why a pod stays on its machine.
OWN_MACHINE = "its machine runs for its job alone"


def job_pods(snapshot: Snapshot) -> Dict[Workload, List[ApiPod]]:
    """Give the customer's CronJobs that have pods on the cluster's nodes, with those pods."""
    owners = owners_of(snapshot)
    found: Dict[Workload, List[ApiPod]] = {}
    for pod in snapshot.pods:
        job = workload_of(pod, owners)
        if job.kind == CRON_JOBS.item_kind and pod.node is not None and customers(pod):
            found.setdefault(job, []).append(pod)
    return found


def stood(pod: ApiPod, node: Optional[Node]) -> bool:
    """Tell whether a pod's machine was there long before the pod."""
    made = None if node is None else node.created
    return made is not None and pod.started is not None and pod.started - made >= STANDING


def running(job: CronJob, runs: Sequence[Run], read_at: datetime) -> Optional[timedelta]:
    """Give how long a CronJob's machines run in a week; None when its schedule or its runs don't tell.

    A run that failed may have ended early, and how long one takes that hasn't ended isn't known. So some run has to
    have completed, and none that goes on may have gone on for longer than the longest that ended.
    """
    often = None if job.suspended else runs_a_week(job.schedule)
    took = [run.ended - run.started for run in runs if run.ended is not None]
    going = [read_at - run.started for run in runs if run.ended is None]
    if often is None or not any(run.completed for run in runs) or any(each > max(took) for each in going):
        return None
    return often * (max(took) + HOUR)


def job_hours(snapshot: Snapshot) -> Dict[Workload, timedelta]:
    """Give how long the machines of each CronJob with pods run in a week, where that is less than all of it."""
    nodes = {node.name: node for node in snapshot.nodes}
    pods = job_pods(snapshot)
    runs: Dict[Tuple[str, str], List[Run]] = {}
    for run in snapshot.schedules.runs:
        runs.setdefault((run.namespace, run.name), []).append(run)
    found: Dict[Workload, timedelta] = {}
    for each in snapshot.schedules.cron_jobs:
        job = Workload(CRON_JOBS.item_kind, each.namespace, each.name)
        hours = running(each, runs.get((each.namespace, each.name), []), snapshot.read_at)
        there = [stood(pod, nodes.get(pod.node or "")) for pod in pods.get(job, [])]
        if hours is not None and hours < A_WEEK and there and all(there):
            found[job] = hours
    return found


def unread_jobs(snapshot: Snapshot) -> Tuple[str, ...]:
    """Say why no scheduled job of a cluster that runs some is counted."""
    reason = snapshot.schedules.reason
    return () if reason is None or not job_pods(snapshot) else (f"scheduled jobs: {reason}",)


@dataclass(frozen=True)
class Apart:
    """A job's pods that can have machines to themselves, and those machines: copies of the ones they are on."""

    pods: Tuple[Pod, ...]
    machines: Tuple[Machine, ...]


def part_of(rate: Rate, share: float) -> Rate:
    """Give what a machine costs that runs for a share of the week, and at the rate it is bought at."""
    cheaper = rate.cheaper_disk
    return Rate(
        hourly=rate.hourly * share,
        fee=rate.fee * share,
        disk=rate.disk * share,
        uncounted=rate.uncounted,
        cheaper_disk=None if cheaper is None else cheaper * share,
    )


def copy_of(machine: Machine, rate: Rate, job: Workload) -> Machine:
    """Give the machine that a job's pods have to themselves in a machine's place, at a rate."""
    name = f"job/{job.namespace}/{job.name}/{machine.name}"
    labels = {**machine.labels, HOSTNAME: name}
    return replace(machine, name=name, pool=JOBS_POOL, labels=labels, system=False, open=False, rate=rate, hold=None)


def apart(state: ClusterState, hours: Mapping[Workload, timedelta]) -> Dict[Workload, Apart]:
    """Give the machines that each job can have to itself, at their price for the job's hours of the week."""
    rates = {machine.name: (machine, machine.rate) for machine in state.machines}
    users: Dict[str, Set[Workload]] = {}
    for pod in state.pods:
        for volume in pod.volumes:
            users.setdefault(volume.name, set()).add(pod.workload)
    pods: Dict[Workload, List[Pod]] = {}
    copies: Dict[Workload, Dict[str, Machine]] = {}
    for pod in state.pods:
        machine, rate = rates.get(pod.node, (None, None))
        if machine is None or rate is None or pod.workload not in hours:
            continue
        copy = copy_of(machine, part_of(rate, hours[pod.workload] / A_WEEK), pod.workload)
        alone = all(len(users[volume.name]) == 1 for volume in pod.volumes)
        if pod.stays is None and alone and not pod.source.affinity and node_selected(pod.source, copy.labels, ""):
            moved = replace(pod, node=copy.name, pool=copy.pool, stays=OWN_MACHINE)
            pods.setdefault(pod.workload, []).append(moved)
            copies.setdefault(pod.workload, {})[copy.name] = copy
    return {job: Apart(tuple(pods[job]), tuple(copies[job].values())) for job in pods}


def set_apart(state: ClusterState, jobs: Sequence[Apart]) -> ClusterState:
    """Give the state with jobs on machines of their own, and the other pods on as few machines as hold them."""
    moved = {pod.key: pod for job in jobs for pod in job.pods}
    left = without(state, moved.keys())
    machines = (*left.machines, *(machine for job in jobs for machine in job.machines))
    pods = sorted((*left.pods, *moved.values()), key=lambda pod: pod.key)
    return OneBigPool(()).apply(replace(left, machines=machines, pods=tuple(pods)))


class ScheduledJobs:
    """Runs the machines of the scheduled jobs for their hours, where that frees machines that cost more."""

    name = "Scheduled jobs"
    row = ROW
    assumption = ASSUMPTION
    todo = TODO

    def __init__(self, hours: Mapping[Workload, timedelta], unread: Tuple[str, ...], again: Pipeline) -> None:
        """Run each job's machines for its hours of the week, and run again on what is left.

        Unread says why a cluster's jobs couldn't be read.
        """
        self._hours = hours
        self._again = again
        self.unread = unread

    def apply(self, state: ClusterState) -> ClusterState:
        """Give the state with the jobs on machines of their own that together free more than those cost.

        All jobs are set apart first, since several may hold one machine. Then each that saves nothing so goes back.
        """
        found = apart(state, self._hours)
        if not found:
            return state
        jobs = sorted(found, key=lambda job: (job.namespace, job.name))
        left = set_apart(state, list(found.values()))
        cost = self._cost(left)
        for job in tuple(jobs):
            others = [each for each in jobs if each != job]
            back = set_apart(state, [found[each] for each in others])
            less = self._cost(back)
            if less <= cost:
                jobs, left, cost = others, back, less
        if not jobs or cost >= self._cost(state) or grows(left.machines, state.machines):
            return state
        return self._again.repeated(left)

    def _cost(self, state: ClusterState) -> int:
        """Give what a state costs a month once it has settled."""
        return month(self._again.settled(state))

    def changed(self, before: ClusterState, left: ClusterState) -> Mapping[Workload, Changed]:
        """Give the jobs on machines of their own, how long those run, and what the job asks there."""
        moved = asked(pod for pod in left.pods if pod.pool == JOBS_POOL)
        return {job: Changed(Kind.WORKLOAD, weekly(self._hours[job]), moved[job]) for job in moved}


def weekly(hours: timedelta) -> str:
    """Say how long a job's machines run in a week, in whole hours, rounded up."""
    return f"{-(-hours // HOUR)} of {WEEK} hours a week"
