"""The run's terminal: whole lines from any thread, one shared status line, and lines held during a question."""

import os
import re
import threading
from contextlib import contextmanager
from functools import partial
from typing import Callable, ContextManager, Dict, Iterator, List, TextIO, Tuple

STATUS_SEPARATOR = " · "
# The part name the run's own lines carry; the parts are named in capitals, such as Kubernetes and Disks.
RUN = "run"

# The characters that move a terminal's cursor, colour its text or end its line.
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# Progress of a read, for the status line: done and total.
Progress = Callable[[int, int], None]


def printable(text: str) -> str:
    """Write text with a space for each of its control characters: a name may hold any, to rewrite what is shown."""
    return CONTROL.sub(" ", text)


class Console:
    """Writes whole lines under one lock, so lines from different threads never mix.

    On a terminal one status line sits below the lines and is redrawn as the parts report progress; elsewhere, such as
    a pipe, a file or CI, it is never drawn. While a question is open, every other line waits, then follows the answer.
    """

    def __init__(self, out: TextIO, *, terminal: bool) -> None:
        """Write to out, drawing the status line only when out is a terminal."""
        self._out = out
        self._terminal = terminal
        self._lock = threading.Lock()
        self._parts: List[str] = []
        # Each part's reads by what they read: how far each one is, and whether it goes on.
        self._progress: Dict[str, Dict[str, Tuple[str, bool]]] = {}
        self._drawn = 0
        self._asking = False
        self._held: List[Tuple[str, str]] = []

    def part(self, name: str) -> "ConsolePart":
        """Give a part of the run its own lines and its place on the status line, in the order the parts are made."""
        with self._lock:
            self._parts.append(name)
        return ConsolePart(self, name)

    def line(self, text: str = "") -> None:
        """Write one of the run's own lines, such as the start line or the report's path."""
        self._line(RUN, text)

    def clear_status(self) -> None:
        """Take the status line away, before the closing lines."""
        with self._lock:
            self._erase_status()
            self._progress.clear()

    def note(self, text: str) -> None:
        """Write the note a stop ends the run with, at once, on a line of its own below the status line or a question.

        A stop's handler runs in the main thread, which may be holding the lock or be inside a write, and the process
        ends right after it. So the note goes straight to the file descriptor, past the lock and any held lines.
        """
        os.write(self._out.fileno(), f"\n{text}\n".encode(self._out.encoding, errors="replace"))

    @contextmanager
    def question(self) -> Iterator[None]:
        """Hold every other line, and the status line, while the caller asks on the terminal."""
        with self._lock:
            self._erase_status()
            self._asking = True
        try:
            yield
        finally:
            with self._lock:
                self._asking = False
                held, self._held = self._held, []
                for part, text in held:
                    self._emit(part, text)
                self._draw_status()

    def _line(self, part: str, text: str) -> None:
        """Write one whole line for a part, or hold it while a question is open."""
        with self._lock:
            if self._asking:
                self._held.append((part, text))
                return
            self._erase_status()
            self._emit(part, text)
            self._draw_status()

    def _status(self, part: str, noun: str, done: int, total: int) -> None:
        """Set the progress of one of a part's reads on the status line, where those of its reads that ended make way.

        The part's last read stays there when it ends, until the part reads something else.
        """
        with self._lock:
            others = self._progress.get(part, {})
            reads = {other: read for other, read in others.items() if read[1] or other == noun}
            reads[noun] = (f"{done}/{total} {noun}", done < total)
            self._progress[part] = reads
            if not self._asking:
                self._draw_status()

    def _emit(self, part: str, text: str) -> None:
        """Write one line; the lock is held. The part isn't printed: a test's console overrides this to keep it."""
        self._out.write(printable(text) + "\n")
        self._out.flush()

    def _draw_status(self) -> None:
        """Draw the status line below the lines, on a terminal only; the lock is held."""
        if not self._terminal:
            return
        text = STATUS_SEPARATOR.join(
            f"{part} {', '.join(read for read, _ in self._progress[part].values())}"
            for part in self._parts
            if part in self._progress
        )
        if not text and not self._drawn:
            return
        # Back to the line's start; the padding covers what a longer status left behind.
        self._out.write("\r" + text.ljust(self._drawn))
        self._out.flush()
        self._drawn = len(text)

    def _erase_status(self) -> None:
        """Blank the status line, so a line or a question can take its place; the lock is held."""
        if self._drawn:
            self._out.write("\r" + " " * self._drawn + "\r")
            self._out.flush()
            self._drawn = 0


class ConsolePart:
    """One part's handle on the console: its lines, its progress on the status line and its questions."""

    def __init__(self, console: Console, name: str) -> None:
        """Speak for the part called name on console."""
        self._console = console
        self._name = name

    def line(self, text: str = "") -> None:
        """Write one of this part's lines."""
        self._console._line(self._name, text)

    def progress(self, noun: str) -> Progress:
        """Give the progress of a read of nouns, which the status line shows for this part, such as 12/40 VMs."""
        return partial(self._console._status, self._name, noun)

    def question(self) -> ContextManager[None]:
        """Hold every other line while this part asks on the terminal."""
        return self._console.question()
