"""The command-invoke read: one az aks command invoke per cluster, every kind and the window's peaks in one answer.

The script runs inside the cluster. It lists each kind through the jq filter generated from the allowlist, takes the
cluster's time, then the window's kubectl top samples and reduces them there to one table of each container's peak, so
the answer holds one table whatever the window. Everything goes back packed, in base64.
"""

import base64
import dataclasses
import gzip
import zlib
from datetime import datetime, timedelta
from importlib import import_module
from importlib.util import find_spec
from typing import Callable, Dict, FrozenSet, List, Optional, Set, Union

from zoorik.cloud.azure import COMMAND_POLL_SECONDS, AksCluster, AzureCli, Invoked
from zoorik.cloud.cli import utc_time
from zoorik.cloud.fields import parse_json
from zoorik.errors import AssessmentError, ClusterUnreadable, UnexpectedResponse
from zoorik.kubectl.api import PAGE_SIZE, REQUEST_TIMEOUT, REQUEST_TIMEOUT_SECONDS, Snapshot, snapshot
from zoorik.kubectl.direct import failure, listing_failure
from zoorik.kubectl.objects import KINDS, OPTIONAL_KINDS, Json, Kind, jq_filter
from zoorik.kubectl.usage import SAMPLE_INTERVAL, SampleWindow, Usage, top_table, usage_of

# The time the reads take besides the samples: every kind's list, and the answer's way back through Azure.
INVOKE_READ_SECONDS = 600
# The command-invoke pod runs in this namespace; it is Azure's pod, not the customer's.
INVOKE_NAMESPACE = "aks-command"
TOO_LARGE = "its inventory is larger than command invoke can return (512 KB)"
MARK = "@@"
BEGIN = f"{MARK}begin"
END = f"{MARK}end"
# What data that xz packed begins with.
XZ_MAGIC = b"\xfd7zXZ\x00"
# A Python can be built without what reads xz.
READS_XZ = find_spec("_lzma") is not None
NOW = "now"
USAGE = "usage"
# Writes the time as the cluster's objects have it.
DATE = "date -u +%Y-%m-%dT%H:%M:%SZ"
# Runs a command as one section: its name, then what it printed, or ! and the start of its error when it failed.
SECTION = (
    r's(){ echo "@@$1"; shift; if "$@" >"$d/o" 2>"$d/e"; then cat "$d/o"; '
    r"""else printf '!%s\n' "$(head -c 300 "$d/e" | tr '\n' ' ')"; fi; }"""
)
# Lists one kind, with the option it needs, if any, and keeps of it what its jq filter keeps.
LIST = (
    f'g(){{ kubectl get "$1" -A -o json --chunk-size={PAGE_SIZE} --request-timeout={REQUEST_TIMEOUT} $3 >"$d/j" '
    f'&& jq -c "$2" "$d/j"; }}'
)
# Keeps each container's highest CPU and memory over the samples. kubectl top always writes CPU in m and memory in Mi,
# so any other line is left out.
PEAK_AWK = (
    'NF == 5 && $4 ~ /^[0-9]+m$/ && $5 ~ /^[0-9]+Mi$/ { k = $1 " " $2 " " $3; '
    "c = substr($4, 1, length($4) - 1) + 0; m = substr($5, 1, length($5) - 2) + 0; "
    "if (!(k in cpu) || c > cpu[k]) cpu[k] = c; if (!(k in mem) || m > mem[k]) mem[k] = m } "
    'END { for (k in cpu) printf "%s %dm %dMi\\n", k, cpu[k], mem[k] }'
)


def sampler(window: SampleWindow) -> str:
    """Write the shell function that takes window's samples and prints their peaks, or fails when none answered.

    The peaks are sorted, so that they take less of the answer's room once zipped.
    """
    top = f"kubectl top pods -A --containers --no-headers --request-timeout={REQUEST_TIMEOUT}"
    return (
        f't(){{ a=; i=1; while :; do if {top} >"$d/t" 2>"$d/f"; then cat "$d/t" >>"$d/u"; a=1; fi; '
        f'[ "$i" -ge {window.samples} ] && break; i=$((i+1)); sleep {SAMPLE_INTERVAL}; done; '
        f'[ -n "$a" ] || {{ cat "$d/f" >&2; return 1; }}; awk \'{PEAK_AWK}\' "$d/u" | sort; }}'
    )


def packer(xz: bool) -> str:
    """Write the shell function that packs what it reads, with what the pod has of xz and gzip, or not at all.

    Azure's image has had gzip alone, and xz alone.
    """
    tools = (*(["xz -2"] if xz else []), "gzip")
    tries = "; el".join(f"if command -v {tool.split()[0]} >/dev/null; then {tool} -c" for tool in tools)
    return f"p(){{ {tries}; else cat; fi; }}"


def unpacked(data: bytes) -> bytes:
    """Unpack what the script packed; its first bytes tell how. What begins with the mark came as it is."""
    if data.startswith(XZ_MAGIC):
        unpack: Callable[[bytes], bytes] = import_module("lzma").decompress
        try:
            return unpack(data)
        except import_module("lzma").LZMAError:
            raise ValueError from None
    return data if data.startswith(MARK.encode()) else gzip.decompress(data)


def script(window: SampleWindow, xz: bool = READS_XZ) -> str:
    """Write the one shell line that reads every kind and the window's peaks and prints them packed, in base64."""
    sections = [
        f"s {kind.name} g {kind.versioned} '{jq_filter(kind)}' {kind.option}" for kind in (*KINDS, *OPTIONAL_KINDS)
    ]
    body = "; ".join([*sections, f"s {NOW} {DATE}", f"s {USAGE} t"])
    return "; ".join(
        [
            "d=$(mktemp -d) || exit 1",
            SECTION,
            LIST,
            sampler(window),
            f"b(){{ {body}; }}",
            packer(xz),
            f"echo {BEGIN}",
            "b | p | base64",
            f"echo {END}",
            'rm -rf "$d"',
        ]
    )


def sections_of(logs: str) -> Dict[str, str]:
    """Read the sections out of command invoke's logs: gzip in base64 between the begin and end marks."""
    lines = [line.strip() for line in logs.splitlines()]
    if BEGIN not in lines:
        raise UnexpectedResponse("unexpected answer: command invoke gave no inventory")
    start = lines.index(BEGIN) + 1
    if END not in lines[start:]:
        # Azure keeps at most 512 KB of command invoke's logs, so a larger answer has no end mark.
        raise ClusterUnreadable(TOO_LARGE)
    payload = "".join(lines[start : lines.index(END, start)])
    try:
        # The script may cut an error in the middle of a character.
        text = unpacked(base64.b64decode(payload)).decode("utf-8", errors="replace")
    except (ValueError, OSError, EOFError, zlib.error):
        raise UnexpectedResponse("unexpected answer: command invoke gave an inventory that does not decode") from None
    sections: Dict[str, List[str]] = {}
    current: Optional[List[str]] = None
    for line in text.splitlines():
        if line.startswith(MARK):
            current = sections.setdefault(line[len(MARK) :], [])
        elif current is None:
            raise UnexpectedResponse("unexpected answer: command invoke gave output before its first section")
        else:
            current.append(line)
    return {name: "\n".join(body).strip() for name, body in sections.items()}


def section(sections: Dict[str, str], name: str) -> str:
    """Give one section's text; a missing section is unexpected."""
    if name not in sections:
        raise UnexpectedResponse(f"unexpected answer: command invoke gave no {name} section")
    return sections[name]


def kind_items(kind: Kind, text: str) -> List[Json]:
    """Read one kind's section: its kept items, or the failure it names."""
    if text.startswith("!"):
        raise listing_failure(kind, text[1:])
    items = parse_json(text, "command invoke")
    if not isinstance(items, list):
        raise UnexpectedResponse(f"unexpected answer: command invoke's {kind.name} section is not a list")
    return items


def items_or_reason(kind: Kind, text: str) -> Union[List[Json], str]:
    """Read the section of a kind the cluster is read without: its kept items, or the reason it couldn't be listed."""
    try:
        return kind_items(kind, text)
    except AssessmentError as error:
        return str(error)


def time_section(text: str) -> datetime:
    """Read the now section: the cluster's time, in UTC."""
    moment = utc_time(text)
    if moment is None:
        raise UnexpectedResponse(f"unexpected answer: command invoke's {NOW} section is not a time")
    return moment


def usage_section(text: str) -> Usage:
    """Read the usage section: the window's peaks, outside the command-invoke pod's namespace, or why there are none."""
    if text.startswith("!"):
        return usage_of([], str(failure(text[1:])))
    table = {key: peak for key, peak in top_table(text).items() if key.namespace != INVOKE_NAMESPACE}
    return usage_of([table], None)


def added_for(invoked: Invoked, read: Snapshot) -> FrozenSet[str]:
    """Name the node that came to make room for the command's pod: it came while the pod waited, and has no other app.

    Every node has the DaemonSets' pods and its own static ones.
    """
    own = f"command-{invoked.command}"
    for pod in read.pods:
        if pod.namespace == INVOKE_NAMESPACE and pod.name == own and pod.started is not None and invoked.waited > 0:
            # The result is read every few seconds, so the wait may have ended that much later.
            since = pod.started - timedelta(seconds=invoked.waited + COMMAND_POLL_SECONDS)
            came = {node.name for node in read.nodes if node.created is not None and node.created >= since}
            return frozenset({pod.node or ""} & (came - nodes_with_apps(read, but=own)))
    return frozenset()


def nodes_with_apps(read: Snapshot, but: str) -> Set[str]:
    """Name the nodes with a pod that isn't a DaemonSet's, a static one or the command's own."""
    return {
        pod.node or ""
        for pod in read.pods
        if not pod.static
        and (pod.controller is None or pod.controller.kind != "DaemonSet")
        and (pod.namespace, pod.name) != (INVOKE_NAMESPACE, but)
    }


class InvokeKubeApi:
    """A cluster read through az aks command invoke, for an AKS cluster whose API server is private or IP-limited."""

    def __init__(self, azure: AzureCli, cluster: AksCluster) -> None:
        """Read cluster through azure."""
        self._azure = azure
        self._cluster = cluster

    def read(self, window: SampleWindow) -> Snapshot:
        """Read every kind and sample usage over window in one command invoke.

        It has the window, the time each sample's request may take, and the reads' own time.
        """
        timeout = window.seconds + window.samples * REQUEST_TIMEOUT_SECONDS + INVOKE_READ_SECONDS
        invoked = self._azure.invoke(self._cluster, script(window), timeout)
        sections = sections_of(invoked.logs)
        items = {kind.name: kind_items(kind, section(sections, kind.name)) for kind in KINDS}
        optional = {kind.name: items_or_reason(kind, section(sections, kind.name)) for kind in OPTIONAL_KINDS}
        usage, read_at = usage_section(section(sections, USAGE)), time_section(section(sections, NOW))
        read = snapshot(items, optional, usage, read_at)
        pods = tuple(pod for pod in read.pods if pod.namespace != INVOKE_NAMESPACE)
        return dataclasses.replace(read, pods=pods, passing=added_for(invoked, read))
