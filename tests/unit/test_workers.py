"""Parallel reads."""

import threading
import time
import unittest
from typing import Dict, List, Tuple, Union

from zoorik.errors import AccessDenied, AssessmentError
from zoorik.system.workers import WORKERS, parallel, side_by_side, spread


def no_progress(done: int, total: int) -> None:
    """Drop the progress."""


class Read:
    """Work whose outcome for each item is set in a table."""

    def __init__(self, table: Dict[int, Union[int, Exception]]) -> None:
        """Answer from table."""
        self._table = table

    def __call__(self, item: int) -> int:
        """Return or raise the item's outcome."""
        outcome = self._table[item]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class ParallelTest(unittest.TestCase):
    """parallel."""

    def test_results_keep_the_items_order(self) -> None:
        """Results come back in the items' order, whatever order the items finish in."""

        def slower_first(item: int) -> int:
            time.sleep((5 - item) * 0.02)
            return item * 10

        self.assertEqual(parallel(slower_first, [0, 1, 2, 3, 4], no_progress), [0, 10, 20, 30, 40])

    def test_a_typed_failure_is_that_items_result(self) -> None:
        """A typed failure becomes the item's result, and the other items still run."""
        denied = AccessDenied("access denied")
        results: List[Union[int, AssessmentError]] = parallel(Read({1: 1, 2: denied, 3: 3}), [1, 2, 3], no_progress)
        self.assertEqual(results, [1, denied, 3])

    def test_any_other_exception_stops_the_run(self) -> None:
        """An exception that is not a typed failure is a defect, and comes out of parallel."""
        with self.assertRaisesRegex(ValueError, "a defect"):
            parallel(Read({1: 1, 2: ValueError("a defect"), 3: 3}), [1, 2, 3], no_progress)

    def test_progress_counts_up_to_the_total(self) -> None:
        """The progress starts at 0, then counts one more after each item."""
        calls: List[Tuple[int, int]] = []
        parallel(Read({1: 1, 2: 2, 3: 3}), [1, 2, 3], lambda done, total: calls.append((done, total)))
        self.assertEqual(calls, [(0, 3), (1, 3), (2, 3), (3, 3)])

    def test_no_items_no_progress(self) -> None:
        """With no items there is nothing to run and nothing to show."""
        calls: List[Tuple[int, int]] = []
        self.assertEqual(parallel(Read({}), [], lambda done, total: calls.append((done, total))), [])
        self.assertEqual(calls, [])

    def test_at_most_workers_items_run_at_once(self) -> None:
        """No more than WORKERS items run at the same time, and more than one does."""
        lock = threading.Lock()
        running = [0]
        most = [0]

        def track(item: int) -> int:
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            time.sleep(0.02)
            with lock:
                running[0] -= 1
            return item

        parallel(track, list(range(WORKERS * 3)), no_progress)
        self.assertLessEqual(most[0], WORKERS)
        self.assertGreater(most[0], 1)


class SideBySideTest(unittest.TestCase):
    """side_by_side."""

    def test_the_calls_run_at_the_same_time_and_keep_their_order(self) -> None:
        """Each waits for the others to begin; the first one ends last."""
        both = threading.Barrier(2, timeout=10)

        def first() -> str:
            both.wait()
            time.sleep(0.05)
            return "first"

        def second() -> int:
            both.wait()
            return 2

        self.assertEqual(side_by_side(first, second), ("first", 2))

    def test_a_failure_is_raised_at_once(self) -> None:
        """Whether or not the other calls have ended, and whatever its place."""
        end = threading.Event()
        self.addCleanup(end.set)
        ended: List[str] = []

        def waits() -> None:
            end.wait(5)
            ended.append("waits")

        def fails() -> None:
            raise AccessDenied("not allowed")

        with self.assertRaisesRegex(AccessDenied, "not allowed"):
            side_by_side(waits, fails)
        self.assertEqual(ended, [])

    def test_no_calls_give_nothing(self) -> None:
        """A run with no VM to read inside has none."""
        self.assertEqual(side_by_side(), ())


class SpreadTest(unittest.TestCase):
    """spread."""

    def test_each_worker_starts_in_a_stretch_of_its_own(self) -> None:
        """20 items are 7 stretches of 3 (the last of 2): one of each first, then the second of each, then the third."""
        order = [0, 3, 6, 9, 12, 15, 18, 1, 4, 7, 10, 13, 16, 19, 2, 5, 8, 11, 14, 17]
        self.assertEqual(spread(list(range(20))), order)

    def test_no_items_and_few_items_keep_their_order(self) -> None:
        """Up to a worker's share of one item each, the order stays."""
        self.assertEqual(spread(list(range(WORKERS))), list(range(WORKERS)))
        self.assertEqual(spread([]), [])
