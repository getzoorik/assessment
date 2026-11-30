"""The key that names each cloud in what the run reads, and the cloud's name as the run writes it."""

AZURE = "azure"
AWS = "aws"
CLOUD_NAMES = {AZURE: "Azure", AWS: "AWS"}
# Each cloud's Kubernetes service, whose clusters the run assesses.
PLATFORMS = {AZURE: "AKS", AWS: "EKS"}
# The namespaces that Kubernetes and the clouds' own add-ons run in, on either cloud.
PLATFORM_NAMESPACES = frozenset(
    {
        "kube-system",
        "kube-public",
        "kube-node-lease",
        "gatekeeper-system",
        "calico-system",
        "calico-apiserver",
        "tigera-operator",
        "app-routing-system",
        "aks-command",
        "aks-istio-system",
        "aks-istio-ingress",
        "aks-istio-egress",
        "amazon-guardduty",
        "amazon-cloudwatch",
    }
)
