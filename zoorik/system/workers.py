"""Reads at the same time: different ones side by side, and the items of one a few at a time.

Of a read's items, a typed failure is that item's result, and the progress goes on the status line.
"""

from concurrent import futures
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Sequence, Tuple, TypeVar, Union, overload

from zoorik.console import Progress
from zoorik.errors import AssessmentError

Item = TypeVar("Item")
Result = TypeVar("Result")
First = TypeVar("First")
Second = TypeVar("Second")
Third = TypeVar("Third")

# Enough reads at once to hide each call's wait, few enough that the clouds don't throttle the run.
WORKERS = 8
# How often a thread that waits for others wakes, so a stop signal's handler runs at once on every system.
WAIT_SECONDS = 0.25


@overload
def side_by_side(first: Callable[[], First], second: Callable[[], Second], /) -> Tuple[First, Second]: ...


@overload
def side_by_side(
    first: Callable[[], First], second: Callable[[], Second], third: Callable[[], Third], /
) -> Tuple[First, Second, Third]: ...


@overload
def side_by_side(*calls: Callable[[], First]) -> Tuple[First, ...]: ...


def side_by_side(*calls: Callable[[], Any]) -> Tuple[Any, ...]:
    """Run calls in a thread each and give their results; a failure in any is raised at once.

    The thread that asks only waits, waking every WAIT_SECONDS. A stop signal's handler runs in the main thread, so it
    must hold no lock the handler takes, and the short waits let the handler run at once on Windows too.
    """
    if not calls:
        return ()
    executor = ThreadPoolExecutor(len(calls))
    try:
        started = [executor.submit(call) for call in calls]
        waiting = set(started)
        while waiting:
            done, waiting = futures.wait(waiting, WAIT_SECONDS, futures.FIRST_EXCEPTION)
            for future in done:
                # A thread's failure is raised as soon as it is done, whether or not the others are.
                future.result()
        return tuple(future.result() for future in started)
    finally:
        # A thread still running when another fails is not waited for: the run is ending.
        executor.shutdown(wait=False)


def parallel(
    work: Callable[[Item], Result],
    items: Sequence[Item],
    progress: Progress,
) -> List[Union[Result, AssessmentError]]:
    """Run work on each item, WORKERS at a time, and give the results in the items' order.

    A typed failure becomes that item's result, so one cluster or VM that can't be read never stops the others. Any
    other exception is a defect and stops the run. progress(done, total) is called before the first item and after
    each one.
    """
    if not items:
        return []
    total = len(items)
    progress(0, total)
    results: Dict[int, Union[Result, AssessmentError]] = {}
    executor = ThreadPoolExecutor(WORKERS)
    futures = {executor.submit(_guarded, work, item): index for index, item in enumerate(items)}
    try:
        for future in as_completed(futures):
            results[futures[future]] = future.result()
            progress(len(results), total)
    finally:
        # When an item fails with a defect, the items not started yet are dropped instead of run.
        for future in futures:
            future.cancel()
        executor.shutdown(wait=False)
    return [results[index] for index in range(total)]


def spread(items: Sequence[Item]) -> List[Item]:
    """Give the items in an order that takes one from each of at most WORKERS stretches of them in turn.

    Neighbours read in one batch would keep every worker waiting for it; so each worker starts on a batch of its own.
    """
    stretch = -(-len(items) // WORKERS)
    return [item for start in range(stretch) for item in items[start::stretch]]


def _guarded(work: Callable[[Item], Result], item: Item) -> Union[Result, AssessmentError]:
    """Run work on one item, giving a typed failure back as the item's result."""
    try:
        return work(item)
    except AssessmentError as error:
        return error
