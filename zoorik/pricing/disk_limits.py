"""What a disk of each type may be set to, and what it does, from the clouds' documentation."""

# Premium SSD v2: the IOPS and MB/s its price includes, and how far both can be raised.
V2_MIN_IOPS = 3000
V2_MIN_MBPS = 125
V2_MAX_IOPS_PER_GIB = 500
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

# gp3: how far its IOPS and MB/s can be raised above the ones its price includes.
GP3_MAX_IOPS = 80000
GP3_IOPS_PER_GIB = 500
GP3_MAX_MBPS = 2000
GP3_MBPS_PER_IOPS = 0.25
