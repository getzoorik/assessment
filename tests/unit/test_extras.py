"""What a machine costs besides its price, over the pools a new machine may be of."""

import unittest

from zoorik.kubernetes.extras import Extra, dearest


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
        self.assertEqual(dearest([Extra(21.68, (1, 4)), Extra(9.6, (0, 4))]), Extra(21.68, (0, 4)))
        self.assertEqual(dearest([Extra(21.68, (1, 4)), Extra(9.6, (1, 0))]), Extra(21.68, (1, 0)))
