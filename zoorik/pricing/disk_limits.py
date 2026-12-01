"""What a disk of each type may be set to, and what it does, from the clouds' documentation."""

from typing import Tuple

# Premium SSD v2: the IOPS and MB/s its price includes, and how far both can be raised.
V2_MIN_IOPS = 3000
V2_MIN_MBPS = 125
V2_MAX_IOPS_PER_GIB = 500
V2_MAX_IOPS = 80000
V2_MBPS_PER_IOPS = 0.25
V2_MAX_MBPS = 2000

# Premium SSD: the provisioned IOPS and MB/s of each size in GiB (bursting not counted).
V1_TIER_PERFORMANCE = {
    4: (120, 25),
    8: (120, 25),
    16: (120, 25),
    32: (120, 25),
    64: (240, 50),
    128: (500, 100),
    256: (1100, 125),
    512: (2300, 150),
    1024: (5000, 200),
    2048: (7500, 250),
    4096: (7500, 250),
    8192: (16000, 500),
    16384: (18000, 750),
    32767: (20000, 900),
}

# Premium SSD's bursts, in IOPS and MB/s: by credits up to 512 GiB, and above on demand, where that is on.
V1_BURST = (3500, 170)
V1_BURST_ON_DEMAND = (30000, 1000)

# Standard SSD: the IOPS and MB/s of a disk up to 4,096 GiB and of each larger size, and its bursts up to a size in GiB.
E_PERFORMANCE = (500, 100)
E_LARGE_PERFORMANCE = {8192: (2000, 400), 16384: (4000, 600), 32767: (6000, 750)}
E_BURSTS = ((512, (600, 150)), (1024, (1000, 250)))

# Ultra Disk: the fewest IOPS it can be set to, the fewest for each GiB, and the MB/s its IOPS allow and ask for.
ULTRA_MIN_IOPS = 100
ULTRA_MIN_IOPS_PER_GIB = 1
ULTRA_MAX_MBPS_PER_IOPS = 0.25
ULTRA_MIN_MBPS_PER_IOPS = 0.004096

# gp3: how far its IOPS and MB/s can be raised above the ones its price includes.
GP3_MAX_IOPS = 80000
GP3_IOPS_PER_GIB = 500
GP3_MAX_MBPS = 2000
GP3_MBPS_PER_IOPS = 0.25

# gp2: the IOPS it has for each GiB, the fewest and the most it has or bursts to, and its MB/s up to a size and above.
GP2_IOPS_PER_GIB = 3
GP2_MIN_IOPS = 3000
GP2_MAX_IOPS = 16000
GP2_SMALL_GIB = 170
GP2_SMALL_MBPS = 128
GP2_MBPS = 250

# io1 and io2: the fewest IOPS they can be set to, and the MB/s that their IOPS give. Those of io1 stop at the first of
# its figures, and go on above 32,000 IOPS.
PIOPS_MIN_IOPS = 100
PIOPS_MBPS_PER_IOPS = 0.25
IO1_MBPS = 500
IO1_FAST_MBPS_PER_IOPS = 1 / 64
IO2_MAX_MBPS = 4000

# AWS's volumes on hard disks: the most IOPS and MB/s of st1 and of magnetic volumes, with bursts; the MB/s that st1 and
# sc1 have for each TiB without bursts, of which an operation takes at most 1; and the size in GiB they start at.
ST1_MOST = (500, 500)
MAGNETIC_MOST = (200, 90)
ST1_MBPS_PER_TIB = 40
SC1_MBPS_PER_TIB = 12
HARD_DISK_MIN_GIB = 125


def gp2_most(size_gib: int) -> Tuple[int, int]:
    """Give the most IOPS and MB/s that a gp2 volume of a size does, with its bursts."""
    iops = max(GP2_MIN_IOPS, min(GP2_MAX_IOPS, GP2_IOPS_PER_GIB * size_gib))
    return iops, GP2_SMALL_MBPS if size_gib <= GP2_SMALL_GIB else GP2_MBPS
