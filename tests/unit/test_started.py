"""The commands the run starts inside the user's clusters."""

import unittest

from zoorik.cloud.started import StartedCommands


class StartedCommandsTest(unittest.TestCase):
    """StartedCommands."""

    def test_nothing_started_is_said_plainly(self) -> None:
        """With nothing started, the note says nothing in the cloud was changed."""
        self.assertEqual(StartedCommands().note(), "Nothing in your cloud was changed.")

    def test_each_cluster_is_counted_once_with_where_it_shows(self) -> None:
        """Command invoke counts the clusters it started in, once each, and says where its starts show."""
        started = StartedCommands()
        started.invoke("cluster-one")
        started.invoke("cluster-one")
        started.invoke("cluster-two")
        self.assertEqual(
            started.note(),
            "az aks command invoke had already started in 2 clusters (see the activity log); "
            "nothing else in your cloud was changed.",
        )
