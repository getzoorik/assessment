"""The keys the clouds are told apart by: of each cloud itself, and of what a platform puts on a cluster's machines."""

AZURE = "azure"
AWS = "aws"
CLOUD_NAMES = {AZURE: "Azure", AWS: "AWS"}
# Each cloud's Kubernetes service, whose clusters the run assesses.
PLATFORMS = {AZURE: "AKS", AWS: "EKS"}

# A label or taint whose key is of one of these domains, or below one, is the platform's: it says what a machine is.
PLATFORM_DOMAINS = (
    "kubernetes.io",
    "k8s.io",
    "karpenter.sh",
    "azure.com",
    "amazonaws.com",
    "aws",
    "aws.com",
    "nvidia.com",
    "amd.com",
    "intel.com",
)
# So is one of a machine's topology, a CSI driver's own among them, such as topology.example.test/zone.
TOPOLOGY_DOMAINS = ("topology.", "failure-domain.beta.kubernetes.io")
# The platform's labels that only name the pool a machine is in.
POOL_LABELS = frozenset(
    {
        "agentpool",
        "kubernetes.azure.com/agentpool",
        "kubernetes.azure.com/mode",
        "karpenter.sh/nodepool",
        "karpenter.sh/provisioner-name",
        "karpenter.azure.com/aksnodeclass",
        "karpenter.k8s.aws/ec2nodeclass",
        "eks.amazonaws.com/nodegroup",
        "eks.amazonaws.com/nodeclass",
        "alpha.eksctl.io/nodegroup-name",
    }
)
# So do those that start so: a pool's machines have one role.
ROLE_LABELS = "node-role.kubernetes.io/"
# What the platforms' labels say of a machine on spot.
SPOT_LABELS = {
    "karpenter.sh/capacity-type": "spot",
    "eks.amazonaws.com/capacityType": "SPOT",
    "kubernetes.azure.com/scalesetpriority": "spot",
}
# The taints the cluster autoscaler puts on a machine it removes.
HELD_TAINTS = frozenset({"ToBeDeletedByClusterAutoscaler", "DeletionCandidateOfClusterAutoscaler"})
# What has a bill of its own on each cloud.
BILLED = {AZURE: "subscription", AWS: "AWS account"}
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
