"""What each VM's size allows its data disks, as the disk method counts them.

Azure's limits come from the Compute SKUs of the VM's subscription and region; AWS's from the instance types of its
region.
"""

import re
from typing import Optional, Sequence

from zoorik.cloud.aws import NITRO_ATTACHMENTS, Ec2Instance, InstanceType
from zoorik.cloud.azure import RegionSkus
from zoorik.cloud.premium_v2 import takes_premium_v2
from zoorik.disks.model import AzureLimits, DataDisk, EbsLimits, Vm

# EBS slots as the disk method counts them: the device names /dev/sdf to /dev/sdz, within the type's attachments.
EBS_DEVICE_NAMES = 21
SLOT_DEVICE = re.compile(r"/dev/(?:sd|xvd)([f-z])")


def azure_limits(vm: Vm, skus: RegionSkus) -> Optional[AzureLimits]:
    """Give what the VM's size allows in its region; None when the region's SKUs don't list the size's data disks."""
    sku = skus.vm_sizes.get(vm.size.lower())
    slots = None if sku is None else sku.max_data_disks
    if sku is None or slots is None:
        return None
    return AzureLimits(
        slots=slots,
        uncached_iops=positive(sku.uncached_iops),
        uncached_mbps=positive(sku.uncached_mbps),
        premium=sku.premium_io is True,
        v2=takes_premium_v2(skus, vm.zone, vm.region, vm.in_set),
    )


def ebs_limits(instance: Ec2Instance, data: Sequence[DataDisk], kind: InstanceType) -> EbsLimits:
    """Give the instance's data-volume slots and EBS limits.

    The slots are the type's attachment limit less the root volume and, where the limit is shared, the network
    interfaces after the first, within the device names /dev/sdf to /dev/sdz. A limit AWS lists already leaves out the
    first interface and the NVMe instance-store disks; a type that lists none shares 28 with them too.
    """
    limit = kind.max_attachments
    shared = limit is None or (kind.attachment_limit is not None and kind.attachment_limit.lower() == "shared")
    if limit is None:
        limit = NITRO_ATTACHMENTS - 1 - (0 if kind.store_nvme == "unsupported" else kind.store_disks)
    slots = min(EBS_DEVICE_NAMES, limit - 1 - (max(0, instance.interfaces - 1) if shared else 0))
    held = [ord(match.group(1)) - ord("f") for match in (SLOT_DEVICE.fullmatch(disk.device) for disk in data) if match]
    free = max(0, min(slots - len(data), EBS_DEVICE_NAMES - 1 - max(held, default=-1)))
    return EbsLimits(
        slots=len(data) + free,
        free_slots=free,
        uncached_iops=positive(kind.baseline_iops),
        uncached_mbps=positive(kind.baseline_mbps),
        nitro=kind.nitro,
    )


def positive(figure: Optional[float]) -> Optional[int]:
    """Give a listed limit in whole units; None when it is not listed, or listed as none."""
    if figure is None or int(figure) <= 0:
        return None
    return int(figure)
