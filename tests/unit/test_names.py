"""Names: no file, folder or text of the tree names Coral or Amoeba, and k8s stands only in label keys."""

import os
import re
import unittest
from typing import Iterator, List, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SELF = "tests/unit/test_names.py"
# .github is the tree's one hidden folder; every other one, such as .git, belongs to a tool.
HIDDEN_KEPT = ".github"
# Folders that hold builds, caches or installed packages, none of them the project's own files.
SKIPPED = frozenset({"__pycache__", "build", "dist", "node_modules"})
# A file with a NUL byte in its first 8,000 bytes is binary, such as the README's banner, as git counts it.
BINARY_PROBE = 8000
README = "README.md"
# The internal code name and the product that is no longer Zoorik's; the product is Zoorik.
PRODUCTS = re.compile(r"\b(coral|amoeba)\b", re.IGNORECASE)
NAMED = re.compile(r"coral|amoeba|k8s", re.IGNORECASE)
# k8s is allowed only inside the label keys k8s.io and k8s.aws.
K8S = re.compile(r"k8s(?!\.io\b|\.aws\b)", re.IGNORECASE)


def kept(folder: str) -> bool:
    """Tell whether a folder holds the project's own files."""
    if folder.startswith("."):
        return folder == HIDDEN_KEPT
    return folder not in SKIPPED and not folder.endswith(".egg-info")


def paths() -> Iterator[str]:
    """Give the path of each file of the tree from the repository root, with /, in a fixed order."""
    for folder, subfolders, names in os.walk(ROOT):
        subfolders[:] = sorted(name for name in subfolders if kept(name))
        for name in sorted(names):
            yield os.path.relpath(os.path.join(folder, name), ROOT).replace(os.sep, "/")


def files() -> Iterator[Tuple[str, str]]:
    """Give each text file of the tree: its path and its text."""
    for path in paths():
        with open(os.path.join(ROOT, path), "rb") as source:
            data = source.read()
        if b"\0" not in data[:BINARY_PROBE]:
            yield path, data.decode("utf-8")


def lines_matching(pattern: "re.Pattern[str]", skip: Tuple[str, ...]) -> List[str]:
    """Name each line, as path:number, where pattern matches, in the files not under skip."""
    return [
        f"{path}:{number}"
        for path, text in files()
        if not path.startswith(skip)
        for number, line in enumerate(text.splitlines(), 1)
        if pattern.search(line)
    ]


class NamesTest(unittest.TestCase):
    """File names and the full text of every text file of the tree."""

    def test_no_file_or_folder_is_named_for_a_product_or_k8s(self) -> None:
        """No file or folder name holds coral, amoeba or k8s."""
        self.assertEqual([path for path in paths() if NAMED.search(path)], [])

    def test_no_text_names_coral_or_amoeba(self) -> None:
        """Code, docs, settings, the goldens and the README name the product as Zoorik alone."""
        self.assertEqual(lines_matching(PRODUCTS, (SELF,)), [])

    def test_k8s_appears_only_in_label_keys(self) -> None:
        """k8s appears only as part of k8s.io and k8s.aws."""
        self.assertEqual(lines_matching(K8S, (SELF,)), [])


class DetectorsTest(unittest.TestCase):
    """Each detector finds what it looks for, so no rule passes by finding nothing."""

    def test_the_tree_is_read_from_its_root(self) -> None:
        """The scan reaches the README, the package, the tests, the workflows and the launcher."""
        found = set(paths())
        for path in (README, "zoorik/cli.py", SELF, ".github/workflows/ci.yaml", "npm/bin/zoorik.js"):
            self.assertIn(path, found)

    def test_either_name_is_found_as_a_word_in_any_case(self) -> None:
        """Coral and AMOEBA are found; a longer word that holds one is not."""
        found = [bool(PRODUCTS.search(text)) for text in ("Coral saves", "AMOEBA", "corals", "coralline")]
        self.assertEqual(found, [True, True, False, False])
