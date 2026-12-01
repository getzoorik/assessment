"""What EC2 says of an instance and of an instance type that say nothing of their own."""

from zoorik.cloud.aws import InstanceFacts, TypeFacts

NO_FACTS = InstanceFacts(
    launched="",
    operation="",
    zone="",
    outpost="",
    tenancy="",
    placement_group="",
    reservation="",
    hibernation=False,
    enclave=False,
    managed=False,
    ena=False,
    boot_mode="",
    root_on_host=False,
    limited_image=False,
    processor_feature=False,
    network_feature=False,
    tpm=False,
    addresses=0,
    profile="",
)
NO_TYPE_FACTS = TypeFacts(
    current=False,
    clock_ghz=None,
    threads=None,
    hypervisor="",
    boot_modes=(),
    ena=False,
    tpm=False,
    network_gbps=0.0,
    network_burst_gbps=0.0,
    burst_iops=None,
    burst_mbps=None,
    accelerators="",
)
