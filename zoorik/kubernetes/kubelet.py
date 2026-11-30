"""What AKS's and EKS's nodes keep of a machine for the kubelet and the system, by each rule its platform documents.

A rule says what a machine keeps of its CPU or its memory, from its size and its max pods: a part for the system, and
of the memory the eviction threshold too, which no pod gets either.
"""

from dataclasses import dataclass
from typing import Callable, Mapping, Optional, Sequence, Tuple

from zoorik.cloud.keys import AWS, AZURE
from zoorik.kubectl.usage import MEBIBYTE
from zoorik.kubernetes.catalogue import MachineType

MILLICORES = 1000
GIBIBYTE = 1024 * MEBIBYTE
# AKS keeps 60m of a machine's first core, 40m of the second, 20m each of the third and fourth, and 10m of each other.
AKS_CPU_TIERS: Tuple[Tuple[Optional[int], int], ...] = ((1, 60), (1, 40), (2, 20), (None, 10))
# From Kubernetes 1.29, AKS keeps 20 MiB a pod plus 50 MiB, at most a quarter of the memory, and evicts at 100 MiB.
AKS_NEW_RULE = (1, 29)
AKS_MIB_PER_POD = 20
AKS_MIB_BASE = 50
AKS_MEMORY_CAP = 4
AKS_EVICTION_MIB = 100
# Before 1.29 it keeps 25% of the first 4 GiB, 20% of the next 4, 10% of the next 8, 6% up to 128 GiB and 2% above,
# and evicts at 750 MiB. Such nodes keep a little more, so a node may be off by 1% of its allocatable.
AKS_OLD_MEMORY_TIERS: Tuple[Tuple[Optional[int], int], ...] = (
    (4096, 25),
    (4096, 20),
    (8192, 10),
    (114688, 6),
    (None, 2),
)
AKS_OLD_EVICTION_MIB = 750
AKS_OLD_PERCENT = 1
# Node Hardening keeps 100m more CPU. Of the memory it keeps 35 MiB a pod plus 2% and at least 250 MiB, at most a
# quarter of the memory; 200 MiB, and 100 MiB for each 32 GiB; and 100 MiB more with Azure CNI. It evicts at 250 MiB
# up to 8 GiB, at 375 MiB below 32 GiB and at 512 MiB from there.
HARDENED_MILLICORES = 100
HARDENED_MIB_PER_POD = 35
HARDENED_PERCENT = 2
HARDENED_LEAST_MIB = 250
HARDENED_BASE_MIB = 200
HARDENED_STEP_MIB = 100
HARDENED_STEP_OF_MIB = 32768
HARDENED_CNI_MIB = 100
HARDENED_SMALL_MIB = 8192
HARDENED_EVICTION_SMALL_MIB = 250
HARDENED_EVICTION_MIB = 375
HARDENED_EVICTION_LARGE_MIB = 512
# EKS's node images keep 6% of the first core, 1% of the second, 0.5% of the next two and 0.25% of the rest, in
# hundredths of a percent; 11 MiB a pod plus 255 MiB, for the VPC CNI's max pods or the machine's; and evict at 100 MiB.
EKS_CPU_BOUNDS = (0, 1000, 2000, 4000)
EKS_CPU_SHARES = (600, 100, 50, 25)
EKS_CPU_SCALE = 10000
EKS_MIB_PER_POD = 11
EKS_MIB_BASE = 255
EKS_EVICTION_MIB = 100
# An AKS pool that sets no OS disk size gets one by the machine type, of 128 GB at the least, which gives pods 110 GiB.
AKS_STORAGE = 100 * GIBIBYTE
# Where instance store may be a node's storage, its type decides how much; a 20 GiB volume gives pods almost 17 GiB, and
# no EKS node image has a smaller one, nor a type so little instance store.
EKS_STORAGE = 16 * GIBIBYTE


@dataclass(frozen=True)
class Size:
    """What the rules reckon with: a machine's millicores, and its type's listed memory and VPC CNI max pods."""

    millicores: int
    memory_mib: int
    # 0 on AKS.
    eni_pods: int


@dataclass(frozen=True)
class Rule:
    """One documented way a platform keeps a resource of a machine."""

    # The part for the system, by the machine's size and max pods.
    system: Callable[[Size, int], int]
    eviction: Callable[[Size], int]
    # What a node that follows the rule may keep more or less: an amount, or a percent of its allocatable.
    slack: int
    percent: int

    def total(self, size: Size, pods: int) -> int:
        """Give all that a machine of the size and max pods keeps of the resource."""
        return self.system(size, pods) + self.eviction(size)


@dataclass(frozen=True)
class Kubelet:
    """A platform's rules, and what they leave to its pools."""

    cpu: Tuple[Rule, ...]
    # By the Kubernetes versions of a pool's nodes, None for one that can't be read.
    memory: Callable[[Sequence[Optional[Tuple[int, int]]]], Tuple[Rule, ...]]
    # The ephemeral storage a machine of a type has at the least, where the type decides it; None where the pool does.
    storage: Callable[[MachineType], Optional[int]]


def tiered(amount: int, tiers: Sequence[Tuple[Optional[int], int]]) -> int:
    """Total each tier's rate on the part of amount in it; a tier of None size takes the rest."""
    total, left = 0, amount
    for size, rate in tiers:
        part = left if size is None else min(size, left)
        total += part * rate
        left -= part
    return total


def cpu_rule(system: Callable[[int], int]) -> Rule:
    """Give a rule for CPU, which a node follows to the millicore, from what it keeps of a number of millicores."""
    return Rule(lambda size, _: system(size.millicores), lambda _: 0, 0, 0)


def memory_rule(system: Callable[[Size, int], int], eviction: Callable[[Size], int], percent: int = 0) -> Rule:
    """Give a rule for memory, from the MiB it keeps for the system and evicts at; a node may be off by 1 MiB."""
    return Rule(
        lambda size, pods: system(size, pods) * MEBIBYTE, lambda size: eviction(size) * MEBIBYTE, MEBIBYTE, percent
    )


# ---------------------------------------------------------------- AKS


def aks_millicores(millicores: int) -> int:
    """Give the millicores AKS keeps of a machine's CPU."""
    return tiered(millicores // MILLICORES, AKS_CPU_TIERS)


def aks_mib(size: Size, pods: int) -> int:
    """Give the MiB AKS keeps of a machine's memory from 1.29."""
    return min(AKS_MIB_PER_POD * pods + AKS_MIB_BASE, size.memory_mib // AKS_MEMORY_CAP)


def aks_old_mib(size: Size, _: int) -> int:
    """Give the MiB AKS keeps of a machine's memory before 1.29, whatever its max pods."""
    return tiered(size.memory_mib, AKS_OLD_MEMORY_TIERS) // 100


def hardened_mib(size: Size, pods: int) -> int:
    """Give the MiB Node Hardening keeps of a machine's memory."""
    share = max(HARDENED_LEAST_MIB, size.memory_mib * HARDENED_PERCENT // 100)
    kept = min(HARDENED_MIB_PER_POD * pods + share, size.memory_mib // AKS_MEMORY_CAP)
    return kept + HARDENED_BASE_MIB + HARDENED_STEP_MIB * (size.memory_mib // HARDENED_STEP_OF_MIB)


def hardened_eviction(size: Size) -> int:
    """Give the MiB at which Node Hardening evicts on a machine."""
    if size.memory_mib <= HARDENED_SMALL_MIB:
        return HARDENED_EVICTION_SMALL_MIB
    return HARDENED_EVICTION_MIB if size.memory_mib < HARDENED_STEP_OF_MIB else HARDENED_EVICTION_LARGE_MIB


AKS_CPU = (cpu_rule(aks_millicores), cpu_rule(lambda millicores: aks_millicores(millicores) + HARDENED_MILLICORES))
AKS_MEMORY = (
    memory_rule(aks_mib, lambda _: AKS_EVICTION_MIB),
    memory_rule(hardened_mib, hardened_eviction),
    memory_rule(lambda size, pods: hardened_mib(size, pods) + HARDENED_CNI_MIB, hardened_eviction),
)
AKS_OLD_MEMORY = (memory_rule(aks_old_mib, lambda _: AKS_OLD_EVICTION_MIB, AKS_OLD_PERCENT),)


def aks_memory(versions: Sequence[Optional[Tuple[int, int]]]) -> Tuple[Rule, ...]:
    """Give the rules of a pool of AKS nodes, all before 1.29 or not."""
    old = all(version is not None and version < AKS_NEW_RULE for version in versions)
    return AKS_OLD_MEMORY if old else AKS_MEMORY


# ---------------------------------------------------------------- EKS


def eks_millicores(millicores: int) -> int:
    """Give the millicores EKS's node images keep of a machine's CPU."""
    bounds = (*EKS_CPU_BOUNDS, millicores)
    reserved = 0
    for index, share in enumerate(EKS_CPU_SHARES):
        start, end = bounds[index], bounds[index + 1]
        if millicores > start:
            reserved += (min(millicores, end) - start) * share // EKS_CPU_SCALE
    return reserved


def eks_mib(pods: int) -> int:
    """Give the MiB EKS's node images keep of a machine's memory for a number of pods."""
    return EKS_MIB_PER_POD * pods + EKS_MIB_BASE


EKS_CPU = (cpu_rule(eks_millicores),)
EKS_MEMORY = (
    memory_rule(lambda size, _: eks_mib(size.eni_pods), lambda _: EKS_EVICTION_MIB),
    memory_rule(lambda _, pods: eks_mib(pods), lambda _: EKS_EVICTION_MIB),
)

KUBELETS: Mapping[str, Kubelet] = {
    AZURE: Kubelet(AKS_CPU, aks_memory, lambda _: AKS_STORAGE),
    AWS: Kubelet(EKS_CPU, lambda _: EKS_MEMORY, lambda kind: EKS_STORAGE if kind.store else None),
}
