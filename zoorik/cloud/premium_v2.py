"""Where Azure takes Premium SSD v2 disks: the rule for a VM, by its zone, its region and its availability set."""

from typing import Optional

from zoorik.cloud.azure import RegionSkus

PREMIUM_V2 = "PremiumV2_LRS"
# Regions where Azure takes Premium SSD v2 on a VM without an availability zone (nonzonal disks), from Microsoft Learn,
# "Deploy a Premium SSD v2 managed disk", Regional availability (the page of 20 Nov 2026, read on 1 Dec 2026). The
# Compute SKUs list only the zones that offer Premium SSD v2, not this, so a region missing here gets Premium SSD.
V2_NONZONAL_REGIONS = frozenset(
    (
        "australiacentral2",
        "australiasoutheast",
        "brazilsoutheast",
        "canadaeast",
        "germanynorth",
        "northcentralus",
        "norwaywest",
        "southindia",
        "switzerlandwest",
        "taiwannorth",
        "ukwest",
        "usgovarizona",
        "westcentralus",
        "westus",
        "australiaeast",
        "austriaeast",
        "brazilsouth",
        "canadacentral",
        "centralindia",
        "centralus",
        "eastasia",
        "eastus",
        "eastus2",
        "francecentral",
        "germanywestcentral",
        "indiasouthcentral",
        "indonesiacentral",
        "italynorth",
        "japaneast",
        "japanwest",
        "koreacentral",
        "malaysiawest",
        "mexicocentral",
        "newzealandnorth",
        "northeurope",
        "norwayeast",
        "polandcentral",
        "southafricanorth",
        "southcentralus",
        "spaincentral",
        "southeastasia",
        "swedencentral",
        "switzerlandnorth",
        "uksouth",
        "westeurope",
        "westus2",
        "westus3",
    )
)


def takes_premium_v2(skus: RegionSkus, zone: Optional[str], region: str, in_set: bool) -> bool:
    """Tell whether a VM can take Premium SSD v2 disks: in its zone, or, in no zone, in its region.

    A VM in an availability set takes none: Azure supports it only in a few regions, once the subscription registers.
    """
    v2 = skus.disk_types.get(PREMIUM_V2)
    if v2 is None:
        return False
    if zone is not None:
        return zone in v2.zones
    return v2.offered and not in_set and region in V2_NONZONAL_REGIONS
