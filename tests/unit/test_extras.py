"""What a machine costs besides its price, over the pools a new machine may be of."""

import unittest

from zoorik.kubernetes.extras import Extra, dearest, together


class DearestTest(unittest.TestCase):
    """dearest gives the most a new machine costs in any of a part's pools."""

    def test_the_dearest_disk_counts(self) -> None:
        """A P10 of $21.68 in one pool and a P15 of $41.81 in the other: $41.81."""
        self.assertEqual(dearest([Extra(21.68), Extra(41.81), Extra()]), Extra(41.81))

    def test_a_pool_that_does_not_tell_leaves_none(self) -> None:
        """A disk with no price in one of the pools may be dearer than any; so may all when there is no pool."""
        self.assertIsNone(dearest([Extra(21.68), None]))
        self.assertIsNone(dearest([]))

    def test_the_least_uncounted_holds(self) -> None:
        """The machine can be one of the pool whose disk is known, and of the pool with no fee that isn't."""
        with_fee = Extra(21.68, uncounted=(1, 4))
        self.assertEqual(dearest([with_fee, Extra(9.6, uncounted=(0, 4))]), Extra(21.68, uncounted=(0, 4)))
        self.assertEqual(dearest([with_fee, Extra(9.6, uncounted=(1, 0))]), Extra(21.68, uncounted=(1, 0)))

    def test_the_dearest_fee_counts_beside_the_dearest_disk(self) -> None:
        """A fee of $0.0128 with a $5 disk in one pool, none with a $10 disk in the other: $0.0128 and $10."""
        self.assertEqual(dearest([Extra(5.0, 0.0128), Extra(10.0)]), Extra(10.0, 0.0128))


class TogetherTest(unittest.TestCase):
    """together gives what a machine costs with a disk and a fee."""

    def test_a_disk_and_a_fee_count_both(self) -> None:
        """A disk of $10 with a fee of $0.0128, and one of each that has no price: one disk and 4 vCPUs uncounted."""
        self.assertEqual(together(Extra(10.0), Extra(fee=0.0128)), Extra(10.0, 0.0128))
        unknown = together(Extra(uncounted=(1, 0)), Extra(uncounted=(0, 4)))
        self.assertEqual(unknown, Extra(uncounted=(1, 4)))
