"""Who sets an autoscaler's minimum: each mark of something that would set it again, and what is left to a person."""

import unittest
from dataclasses import replace
from typing import List

from tests.replay.clusters import CONTROLLER, autoscaler, kept_autoscaler, owner, writer
from zoorik.kubectl.objects import MANAGED_BY, TOOL_ANNOTATIONS, TOOL_LABELS, Autoscaler, Json
from zoorik.kubernetes.autoscalers import Autoscaled, autoscaled, managed
from zoorik.kubernetes.model import Workload

WEB = Workload("Deployment", "shop", "web")
LABELLED: Json = {"f:metadata": {"f:labels": {"f:team": {}}}}


def made(minimum: int = 4, **changes: Json) -> Autoscaler:
    """Read web's autoscaler, as kubectl autoscale made it, with changes to its metadata."""
    return replace(kept_autoscaler(autoscaler("shop", "web", **changes)), minimum=minimum)


def written(*writers: Json) -> bool:
    """Tell whether something else sets the minimum of an autoscaler these programs wrote."""
    return managed(made(managedFields=list(writers)))


class ManagedTest(unittest.TestCase):
    """managed, one mark at a time."""

    def test_an_autoscaler_kubectl_autoscale_made_is_a_persons(self) -> None:
        """It has no mark, its minimum is as the command wrote it, and its controller writes only its status."""
        self.assertFalse(managed(made()))

    def test_a_label_that_names_a_tool_is_a_tools(self) -> None:
        """Whatever the tool and its case: Helm's, KEDA's, or one the run doesn't know."""
        for tool in ("Helm", "helm", "argocd", "flux", "keda-operator", "spinnaker", "Zoorik", "ours"):
            with self.subTest(tool=tool):
                self.assertTrue(managed(made(labels={MANAGED_BY: tool})))

    def test_a_label_or_an_annotation_a_tool_leaves_is_a_tools(self) -> None:
        """Argo CD's, Flux's, Helm's and kubectl apply's, each alone, on one whose record names only a command."""
        for key in TOOL_LABELS:
            with self.subTest(key=key):
                self.assertTrue(managed(made(labels={key: "shop"})))
        for key in TOOL_ANNOTATIONS:
            with self.subTest(key=key):
                self.assertTrue(managed(made(annotations={key: "shop"})))

    def test_an_owner_sets_what_it_owns(self) -> None:
        """KEDA owns each autoscaler it makes, and so does any other controller."""
        for kind, controller in (("ScaledObject", True), ("Gateway", True), ("Deployment", False)):
            with self.subTest(kind=kind):
                self.assertTrue(managed(made(ownerReferences=[owner(kind, "web", controller=controller)])))

    def test_only_a_persons_commands_and_consoles_write_for_a_person(self) -> None:
        """Each of kubectl's commands that change an object once, and a console; by any other name it's unknown."""
        commands = ["kubectl", "kubectl.exe", "kubectl-autoscale", "kubectl-create", "kubectl-edit", "kubectl-patch"]
        for name in (*commands, "Mozilla", "dashboard", "Headlamp 0.38.0 (linux"):
            with self.subTest(name=name):
                self.assertFalse(written(writer(name), CONTROLLER))
        tools = [
            "argocd-controller",
            "argocd-application-controller",
            "kustomize-controller",
            "helm-controller",
            "helm",
        ]
        files = ["kubectl-client-side-apply", "kubectl-replace", "kubectl-last-applied", "HashiCorp", "Terraform"]
        unknown = ["pulumi-kubernetes", "before-first-apply", "ancient-changes", "OpenAPI-Generator", "Kubectl", ""]
        unknown += ["dashboard-operator", "Headlamp"]
        for name in (*tools, *files, *unknown):
            with self.subTest(name=name):
                self.assertTrue(written(writer(name), CONTROLLER))

    def test_a_label_or_a_note_a_person_adds_changes_nothing(self) -> None:
        """A person's kubectl label and kubectl annotate write only an autoscaler's metadata."""
        for name in ("kubectl-label", "kubectl-annotate"):
            with self.subTest(name=name):
                self.assertFalse(written(writer("kubectl-create"), writer(name, fields=LABELLED)))

    def test_a_tool_that_wrote_any_part_is_a_tools(self) -> None:
        """A tool that replaces an autoscaler with the same one and its own label is recorded on that label alone."""
        for writers in (
            (writer("kubectl-create"), writer("argocd-application-controller", fields=LABELLED)),
            (writer("argocd-application-controller", fields=LABELLED), writer("kubectl-create")),
            (writer("kubectl-edit"), writer("HashiCorp", fields={"f:spec": {"f:maxReplicas": {}}})),
        ):
            with self.subTest(writers=[each["manager"] for each in writers]):
                self.assertTrue(written(*writers, CONTROLLER))

    def test_an_autoscaler_applied_from_a_file_is_the_files(self) -> None:
        """Server-side, kubectl apply is named kubectl, as its older versions' commands are, but it applies."""
        for name in ("kubectl", "kubectl-edit", "Mozilla", "Headlamp 0.38.0 (linux", "terraform", "eks", ""):
            with self.subTest(name=name):
                self.assertTrue(written(writer(name, "Apply")))

    def test_a_minimum_the_record_gives_to_no_one_is_something_elses(self) -> None:
        """The record was cleared, or left out, or begins after the minimum was set."""
        no_one: List[List[Json]] = [
            [],
            [{}],
            [CONTROLLER],
            [writer("kube-controller-manager")],
            [writer("kubectl-label", fields=LABELLED), CONTROLLER],
            [writer("kubectl-edit", fields={"f:spec": {"f:maxReplicas": {}}})],
        ]
        for writers in no_one:
            with self.subTest(writers=writers):
                self.assertTrue(written(*writers))
        self.assertTrue(managed(made(managedFields=None)))

    def test_what_zoorik_made_or_took_over_is_zooriks(self) -> None:
        """One it made has its label, and the app as owner; one it took over has a person's record and its own."""
        label = {MANAGED_BY: "zoorik"}
        self.assertFalse(
            managed(
                made(
                    labels=label,
                    ownerReferences=[owner("Deployment", "web", controller=False)],
                    managedFields=[writer("zoorik-hpa", "Apply")],
                )
            )
        )
        created: Json = {"f:spec": {"f:maxReplicas": {}}}
        self.assertFalse(written(writer("kubectl-autoscale", fields=created), writer("zoorik-hpa"), CONTROLLER))
        self.assertFalse(written(writer("zoorik-agent", "Apply")))
        self.assertTrue(written(writer("argocd-controller", fields=created), writer("zoorik-hpa")))
        self.assertTrue(written(writer("zoorik")))

    def test_a_metric_from_outside_its_pods_is_set_elsewhere(self) -> None:
        """Pods' CPU and memory, or a container's, are Kubernetes' own; an external, pod or object metric isn't."""
        for metrics in ((), ("Resource",), ("ContainerResource",), ("Resource", "ContainerResource")):
            with self.subTest(metrics=metrics):
                self.assertFalse(managed(replace(made(), metrics=metrics)))
        for metric in ("External", "Pods", "Object", "New", ""):
            with self.subTest(metric=metric):
                self.assertTrue(managed(replace(made(), metrics=("Resource", metric))))

    def test_one_told_never_to_scale_down_waits_for_who_told_it(self) -> None:
        """With a minimum of 4 and 4 copies, a minimum of 2 leaves all 4; every other policy lets it scale down."""
        raw = autoscaler("shop", "web")
        for policy, waits in (("Disabled", True), ("Max", False), ("Min", False), (None, False)):
            raw["spec"]["behavior"] = {"scaleUp": {"selectPolicy": "Disabled"}, "scaleDown": {"selectPolicy": policy}}
            with self.subTest(policy=policy):
                self.assertEqual(managed(kept_autoscaler(raw)), waits)
        for behavior in (None, {}, {"scaleUp": {"selectPolicy": "Disabled"}}):
            raw["spec"]["behavior"] = behavior
            with self.subTest(behavior=behavior):
                self.assertFalse(managed(kept_autoscaler(raw)))

    def test_one_of_zooriks_waits_for_whoever_gives_it_a_metric_or_stops_its_scale_down(self) -> None:
        """With 4 copies at its minimum of 4, all 4 run on at a minimum of 2: nothing scales them down."""
        ours = made(labels={MANAGED_BY: "zoorik"})
        self.assertFalse(managed(ours))
        self.assertTrue(managed(replace(ours, scales_down=False)))
        self.assertTrue(managed(replace(ours, metrics=("Resource", "External"))))


class AutoscaledTest(unittest.TestCase):
    """autoscaled: each app's autoscalers as one."""

    def test_each_app_gives_its_minimum_and_whether_something_else_sets_it(self) -> None:
        """A person sets web's 4 and Helm api's 3; an app is told by its kind, its namespace and its name."""
        helm = {MANAGED_BY: "Helm"}
        found = autoscaled(
            [
                made(),
                replace(made(3, labels=helm), name="api"),
                replace(made(5), kind="Rollout"),
                replace(made(6), namespace="other"),
            ]
        )
        self.assertEqual(
            found,
            {
                WEB: Autoscaled(4, False),
                Workload("Deployment", "shop", "api"): Autoscaled(3, True),
                Workload("Rollout", "shop", "web"): Autoscaled(5, False),
                Workload("Deployment", "other", "web"): Autoscaled(6, False),
            },
        )
        self.assertEqual(autoscaled([]), {})

    def test_an_app_two_autoscalers_hold_waits_for_a_person(self) -> None:
        """Minimums 3 and 5 give 3, in either order, and Kubernetes scales it by neither, so it isn't a person's yet."""
        owned = made(5, ownerReferences=[owner("ScaledObject", "web")])
        for pair in ([made(3), made(5)], [made(5), made(3)], [made(3), owned], [owned, made(3)]):
            with self.subTest(minimums=[each.minimum for each in pair]):
                self.assertEqual(autoscaled(pair), {WEB: Autoscaled(3, True)})

    def test_a_third_autoscaler_changes_neither(self) -> None:
        """Minimums 5, 3 and 4 give 3."""
        self.assertEqual(autoscaled([made(5), made(3), made(4)]), {WEB: Autoscaled(3, True)})
