"""The GPUs a machine type has whole, as both clouds' records give them."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Gpus:
    """A machine type's GPUs, all of one kind: who makes it, its name, each one's memory, and how many the type has."""

    manufacturer: str
    name: str
    memory_mib: int
    count: int
