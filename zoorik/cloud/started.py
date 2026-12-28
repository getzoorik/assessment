"""The commands the run starts inside the user's clusters, kept so a stop can say what had started."""

import threading
from typing import Set

from zoorik.format import count


class StartedCommands:
    """The command invoke calls the run has started, whatever their outcome."""

    def __init__(self) -> None:
        """Start with none."""
        self._lock = threading.Lock()
        self._invoked: Set[str] = set()

    def invoke(self, cluster: str) -> None:
        """Keep that az aks command invoke started in cluster, named by its resource id."""
        with self._lock:
            self._invoked.add(cluster)

    def note(self) -> str:
        """Say what the run had started in the user's cloud, and where each start shows; or that nothing had."""
        with self._lock:
            invoked = len(self._invoked)
        if not invoked:
            return "Nothing in your cloud was changed."
        return (
            f"az aks command invoke had already started in {count(invoked, 'cluster')} (see the activity log); "
            "nothing else in your cloud was changed."
        )
