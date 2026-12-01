"""Made-up accounts for the account part's tests: disks, their activity, real list prices, and what reads them."""

from dataclasses import replace
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from zoorik.account.model import AccountDisk, AccountEstate, DiskState, DiskTrait, Machine
from zoorik.cloud.cli import Window
from zoorik.cloud.keys import AWS, AZURE
from zoorik.console import Progress
from zoorik.errors import AssessmentError, PriceNotFound
from zoorik.metrics.model import MEGABYTE, OS_DISK, Average, Hourly, Load, MachineUse, MetricKey
from zoorik.pricing.aws_ebs import EbsRate, ebs_monthly
from zoorik.pricing.azure_disks import AzureDiskPrices
from zoorik.pricing.disks import DiskSpec
from zoorik.savings import Place

EASTUS = Place(AZURE, "sub-one", "eastus")
VIRGINIA = Place(AWS, "111122223333", "us-east-1")
VM = "/vms/vm-one"

# East US's list prices on 1 Dec 2026: the size tiers' a month, and the hourly meters of the provisioned types.
PREMIUM = "Premium SSD Managed Disks"
STANDARD = "Standard SSD Managed Disks"
HDD = "Standard HDD Managed Disks"
EASTUS_TIERS = {
    PREMIUM: {"P10 LRS": 19.71, "P15 LRS": 38.012142, "P30 LRS": 135.17, "P10 ZRS": 29.565},
    STANDARD: {"E6 LRS": 4.80, "E10 LRS": 9.60, "E10 ZRS": 14.40},
    HDD: {"S10 LRS": 5.888},
}
PREMIUM_V2 = "Azure Premium SSD v2"
ULTRA = "Ultra Disks"
EASTUS_HOURLY = (
    (PREMIUM_V2, "Premium LRS Provisioned Capacity", "1 GiB/Hour", 0, 0.00011),
    (PREMIUM_V2, "Premium LRS Provisioned IOPS", "1/Hour", 0, 0.0),
    (PREMIUM_V2, "Premium LRS Provisioned IOPS", "1/Hour", 3000, 0.000007),
    (PREMIUM_V2, "Premium LRS Provisioned Throughput (MBps)", "1/Hour", 0, 0.0),
    (PREMIUM_V2, "Premium LRS Provisioned Throughput (MBps)", "1/Hour", 125, 0.000055),
    (ULTRA, "Ultra LRS Provisioned Capacity", "1 GiB/Hour", 0, 0.000164),
    (ULTRA, "Ultra LRS Provisioned IOPS", "1/Hour", 0, 0.000068),
    (ULTRA, "Ultra LRS Provisioned Throughput (MBps)", "1/Hour", 0, 0.000479),
)
# What 10,000 operations of a Standard SSD cost there.
EASTUS_OPERATIONS = (
    (STANDARD, "E10 LRS Disk Operations", "10K", 0, 0.002),
    (STANDARD, "Disk Transactions LRS Disk Operations", "10K", 0, 0.002),
    (STANDARD, "Disk Transactions ZRS Disk Operations", "10K", 0, 0.003),
)
# us-east-1's list prices on 1 Dec 2026, a month.
VIRGINIA_PRICES: Mapping[str, EbsRate] = {
    "gp2": EbsRate(0.10),
    "gp3": EbsRate(0.08, {0: 0.005}, 3000, 0.04, 125),
    "io1": EbsRate(0.125, {0: 0.065}),
    "io2": EbsRate(0.125, {0: 0.065, 32000: 0.0455, 64000: 0.03185}),
    "st1": EbsRate(0.045),
    "sc1": EbsRate(0.015),
    "standard": EbsRate(0.05),
}
# What an Azure data disk has when it may become a Premium SSD v2.
TO_V2 = frozenset(
    (
        DiskTrait.DATA,
        DiskTrait.SECTORS_512,
        DiskTrait.NO_IMAGE,
        DiskTrait.NO_ADE,
        DiskTrait.ONE_ENCRYPTION,
        DiskTrait.V2_OFFERED,
        DiskTrait.PREMIUM_VM,
    )
)


def spec(sku: str, size_gb: int, tier: str = "", iops: Optional[int] = None, mbps: Optional[int] = None) -> DiskSpec:
    """Make a disk as its price sees it."""
    return DiskSpec(sku, size_gb, tier, iops, mbps)


def disk(name: str, priced_as: DiskSpec, place: Place, **changes: Any) -> AccountDisk:
    """Make a disk, attached to one VM and the customer's to change unless a test says otherwise."""
    made = AccountDisk(
        id=f"/disks/{name}",
        name=name,
        place=place,
        spec=priced_as,
        state=DiskState.ATTACHED,
        vm=MetricKey(VM, place.account, place.region),
        lun=0,
        cached=False,
        new=False,
        held=None,
        claim="",
        has=frozenset(),
        # What Standard_D4s_v5 lists.
        vm_iops=6400,
        vm_mbps=145,
    )
    return replace(made, **changes)


def free(name: str, priced_as: DiskSpec, place: Place, **changes: Any) -> AccountDisk:
    """Make a disk that is attached to nothing."""
    return disk(name, priced_as, place, state=DiskState.FREE, vm=None, lun=OS_DISK, **changes)


def estate(*disks: AccountDisk, unread: Tuple[str, ...] = (), machines: Tuple[Machine, ...] = ()) -> AccountEstate:
    """Make a cloud's estate of disks and VMs; unread is what couldn't be read of its disks."""
    return AccountEstate(disks, machines, unread, ())


def quiet(done: int, total: int) -> None:
    """Take a read's progress and show nothing."""


class Inventory:
    """A cloud's disks and VMs that are there already."""

    def __init__(self, found: AccountEstate) -> None:
        """Give found."""
        self._found = found
        self.windows: List[Window] = []

    def read(self, window: Window, progress: Progress) -> AccountEstate:
        """Keep the window and give the estate, after one step of progress."""
        self.windows.append(window)
        progress(1, 1)
        return self._found


def busy(place: Place, iops: float, mbps: float) -> Hourly:
    """Make the metrics of a disk whose busiest minute was at iops and mbps."""
    return {"10:00": Load(iops, mbps * MEGABYTE[place.cloud], 0.0, 0.0)}


class Uses:
    """Metrics that are there already: each disk's, by its name, and each VM's averages, or why they can't be read."""

    def __init__(
        self,
        hourly: Mapping[str, Union[Hourly, AssessmentError]],
        average: Union[Mapping[int, Average], AssessmentError, None] = None,
    ) -> None:
        """Give hourly, and no hours for any other disk; a VM's average of each of its disks is by LUN."""
        self._hourly = hourly
        self._average = {} if average is None else average
        self.asked: List[Tuple[str, MetricKey, int, Window]] = []
        self.machines: List[Tuple[MetricKey, Window]] = []

    def machine(self, vm: MetricKey, window: Window) -> MachineUse:
        """Keep what is asked, and give a VM's averages."""
        self.machines.append((vm, window))
        if isinstance(self._average, AssessmentError):
            raise self._average
        return MachineUse(0, None, None, "", None, None, {}, self._average)

    def disk(self, disk: str, vm: MetricKey, lun: int, window: Window) -> Hourly:
        """Keep what is asked, and give a disk's hours."""
        self.asked.append((disk, vm, lun, window))
        found = self._hourly.get(disk.rsplit("/", maxsplit=1)[-1], {})
        if isinstance(found, AssessmentError):
            raise found
        return found


class EastUs:
    """The Azure Retail Prices API, which gives East US's items whatever it is asked."""

    def get_json(self, url: str) -> object:
        """Give every item of the region's managed disks."""
        tiers = [
            retail_item(product, f"{tier} Disk", "1/Month", 0, price)
            for product, prices in EASTUS_TIERS.items()
            for tier, price in prices.items()
        ]
        return {"Items": [*tiers, *(retail_item(*each) for each in (*EASTUS_HOURLY, *EASTUS_OPERATIONS))]}


def retail_item(product: str, meter: str, unit: str, start: float, price: float) -> Dict[str, object]:
    """Make one retail item, whose price starts at start units."""
    return {
        "productName": product,
        "meterName": meter,
        "unitOfMeasure": unit,
        "unitPrice": price,
        "tierMinimumUnits": start,
    }


def azure_prices() -> AzureDiskPrices:
    """Make East US's managed-disk price list."""
    return AzureDiskPrices(EastUs())


class EbsPrices:
    """us-east-1's EBS price list."""

    def monthly(self, region: str, disk: DiskSpec) -> float:
        """Give a volume's list price a month, or say that its type has none."""
        rate = VIRGINIA_PRICES.get(disk.sku)
        if rate is None:
            raise PriceNotFound(f"no {disk.sku} list price in {region}")
        return ebs_monthly(rate, disk)
