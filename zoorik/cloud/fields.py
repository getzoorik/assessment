"""Typed reads of JSON answers: each field as its API documents it, and UnexpectedResponse for any other shape."""

import json
import re
from dataclasses import dataclass
from typing import Callable, Dict, Generic, Iterable, List, Mapping, Optional, Tuple, TypeVar

from zoorik.errors import UnexpectedResponse

Value = TypeVar("Value")

# No API gives a number past 64 bits.
MOST = 2**63
# How JSON may write half of a character outside the first 65,536: a name cut inside one holds a half alone.
HALF = re.compile(r"\\u[dD][89a-fA-F]")


def parse_json(text: str, source: str) -> object:
    """Parse a whole answer from source, with ? for half a character; an empty or malformed answer is unexpected."""
    try:
        value: object = json.loads(text)
        if HALF.search(text):
            # Nothing can write a half alone, so a name that held one would stop the run.
            value = json.loads(json.dumps(value, ensure_ascii=False).encode("utf-8", "replace"))
    except ValueError:
        raise UnexpectedResponse(f"unexpected answer: {source} gave no JSON") from None
    return value


def records_of(value: object, path: str) -> List["Record"]:
    """Read an answer that is a list of objects."""
    return [Record(item, f"{path}[{index}]") for index, item in enumerate(_list(value, path))]


def texts_of(value: object, path: str) -> List[str]:
    """Read an answer that is a list of texts."""
    items = _list(value, path)
    if not all(isinstance(item, str) for item in items):
        raise UnexpectedResponse(f"unexpected answer: {path} is not a list of texts")
    return [str(item) for item in items]


def numbers_of(value: object, path: str) -> List[float]:
    """Read an answer that is a list of numbers."""
    items = _list(value, path)
    numbers = [float(item) for item in items if isinstance(item, (int, float)) and _is_number(item)]
    if len(numbers) != len(items):
        raise UnexpectedResponse(f"unexpected answer: {path} is not a list of numbers")
    return numbers


@dataclass(frozen=True)
class Unreadable:
    """A record of a list that isn't as its API documents it, and why."""

    record: "Record"
    # Such as "its record can't be read: location is missing".
    reason: str


@dataclass(frozen=True)
class Listed(Generic[Value]):
    """What the records of a list gave, and those that couldn't be read."""

    read: Tuple[Value, ...]
    unreadable: Tuple[Unreadable, ...]


def listed(records: Iterable["Record"], read: Callable[["Record"], Value]) -> Listed[Value]:
    """Read each record of a list apart, so that one that can't be read leaves out only itself."""
    values: List[Value] = []
    unreadable: List[Unreadable] = []
    for record in records:
        try:
            values.append(read(record))
        except UnexpectedResponse as error:
            # The field's place inside the record says what is wrong; its place in the list says nothing to the reader.
            reason = str(error).replace(f"unexpected answer: {record.path}.", "its record can't be read: ", 1)
            unreadable.append(Unreadable(record, reason))
    return Listed(tuple(values), tuple(unreadable))


def decimal(text: str) -> Optional[float]:
    """Read a number written as a text; None for NaN, infinity, a number past 64 bits and any other text."""
    try:
        number = float(text)
    except ValueError:
        return None
    return number if _is_number(number) else None


def _is_number(value: float) -> bool:
    """Tell whether a value is a number; true and false are whole numbers to Python, and NaN is within no limits."""
    return not isinstance(value, bool) and -MOST <= value <= MOST


def _list(value: object, path: str) -> List[object]:
    """Give value as a list, or raise UnexpectedResponse naming path."""
    if not isinstance(value, list):
        raise UnexpectedResponse(f"unexpected answer: {path} is not a list")
    return list(value)


class Record:
    """One JSON object of an answer, read field by field.

    A required field that is missing or null, or any field of another type, raises UnexpectedResponse naming its path.
    A number past 64 bits is of another type. An optional field, one the API documents as left out or sent as null when
    it doesn't apply, reads as None. A known field, one the record is read without, reads as empty when it is missing,
    null or of another type.
    """

    def __init__(self, value: object, path: str) -> None:
        """Read value, which must be an object; path names it in a failure, such as az aks list[2]."""
        if not isinstance(value, dict):
            raise UnexpectedResponse(f"unexpected answer: {path} is not an object")
        self._fields: Mapping[str, object] = value
        self.path = path

    def text(self, key: str) -> str:
        """Read a required text."""
        return self._present(key, self.optional_text(key))

    def optional_text(self, key: str) -> Optional[str]:
        """Read an optional text."""
        value = self._fields.get(key)
        if value is None or isinstance(value, str):
            return value
        raise self._wrong(key, "a text")

    def known_text(self, key: str) -> str:
        """Read a known text; "" when the record gives none."""
        value = self._fields.get(key)
        return value if isinstance(value, str) else ""

    def integer(self, key: str) -> int:
        """Read a required whole number."""
        return self._present(key, self.optional_integer(key))

    def optional_integer(self, key: str) -> Optional[int]:
        """Read an optional whole number."""
        value = self._fields.get(key)
        if value is None or (isinstance(value, int) and _is_number(value)):
            return value
        raise self._wrong(key, "a whole number")

    def number(self, key: str) -> float:
        """Read a required number."""
        return self._present(key, self.optional_number(key))

    def optional_number(self, key: str) -> Optional[float]:
        """Read an optional number."""
        value = self._fields.get(key)
        if value is None:
            return None
        if isinstance(value, (int, float)) and _is_number(value):
            return float(value)
        raise self._wrong(key, "a number")

    def decimal(self, key: str) -> float:
        """Read a required number that is given as a text, such as a price."""
        number = decimal(self.text(key))
        if number is None:
            raise self._wrong(key, "a number")
        return number

    def flag(self, key: str) -> bool:
        """Read a required true or false."""
        return self._present(key, self.optional_flag(key))

    def optional_flag(self, key: str) -> Optional[bool]:
        """Read an optional true or false."""
        value = self._fields.get(key)
        if value is None or isinstance(value, bool):
            return value
        raise self._wrong(key, "true or false")

    def record(self, key: str) -> "Record":
        """Read a required object."""
        return self._present(key, self.optional_record(key))

    def optional_record(self, key: str) -> Optional["Record"]:
        """Read an optional object."""
        value = self._fields.get(key)
        return None if value is None else Record(value, f"{self.path}.{key}")

    def records(self, key: str) -> List["Record"]:
        """Read a required list of objects."""
        return self._present(key, self.optional_records(key))

    def optional_records(self, key: str) -> Optional[List["Record"]]:
        """Read an optional list of objects."""
        value = self._fields.get(key)
        return None if value is None else records_of(value, f"{self.path}.{key}")

    def any_records(self, key: str) -> List["Record"]:
        """Read a list of objects that isn't there when it is empty."""
        return self.optional_records(key) or []

    def texts(self, key: str) -> List[str]:
        """Read a required list of texts."""
        return self._present(key, self.optional_texts(key))

    def optional_texts(self, key: str) -> Optional[List[str]]:
        """Read an optional list of texts."""
        value = self._fields.get(key)
        return None if value is None else texts_of(value, f"{self.path}.{key}")

    def numbers(self, key: str) -> List[float]:
        """Read a required list of numbers."""
        return numbers_of(self._present(key, self._fields.get(key)), f"{self.path}.{key}")

    def known_integer(self, key: str) -> int:
        """Read a known whole number; 0 when the record gives none."""
        value = self._fields.get(key)
        return value if isinstance(value, int) and _is_number(value) else 0

    def known_flag(self, key: str) -> bool:
        """Read a known true or false; False when the record gives none."""
        return self._fields.get(key) is True

    def known_record(self, key: str) -> "Record":
        """Read a known object; an empty one when the record gives none."""
        value = self._fields.get(key)
        return Record(value if isinstance(value, dict) else {}, f"{self.path}.{key}")

    def known_records(self, key: str) -> List["Record"]:
        """Read the objects of a known list, leaving out anything else; none when the record gives no list."""
        value = self._fields.get(key)
        items = value if isinstance(value, list) else []
        return [Record(item, f"{self.path}.{key}") for item in items if isinstance(item, dict)]

    def keyed_records(self, key: str) -> List["Record"]:
        """Read a required object whose values are objects under ids, as the AWS Price List's terms are."""
        return self._present(key, self.optional_keyed_records(key))

    def optional_keyed_records(self, key: str) -> Optional[List["Record"]]:
        """Read an optional object whose values are objects under ids, as a list of those objects."""
        value = self._fields.get(key)
        if value is None:
            return None
        if not isinstance(value, dict):
            raise self._wrong(key, "an object")
        return [Record(item, f"{self.path}.{key}.{name}") for name, item in value.items()]

    def text_map(self, key: str) -> Dict[str, str]:
        """Read a required object whose values are all texts."""
        return self._present(key, self.optional_text_map(key))

    def optional_text_map(self, key: str) -> Optional[Dict[str, str]]:
        """Read an optional object whose values are all texts, such as labels."""
        value = self._fields.get(key)
        if value is None:
            return None
        if isinstance(value, dict) and all(isinstance(item, str) for item in value.values()):
            return {str(name): str(item) for name, item in value.items()}
        raise self._wrong(key, "an object of texts")

    def known_texts(self, key: str) -> Dict[str, str]:
        """Read the texts an object holds under names, such as tags, leaving out anything else; none when it's unset."""
        value = self._fields.get(key)
        items = value.items() if isinstance(value, dict) else ()
        return {str(name): item for name, item in items if isinstance(item, str)}

    def table(self, columns: str, rows: str) -> List["Record"]:
        """Read a required list of rows, each a list of values in the order of the columns, as objects by column."""
        names = [column.text("name") for column in self.records(columns)]
        path = f"{self.path}.{rows}"
        return [
            Record(dict(zip(names, _list(row, f"{path}[{index}]"))), f"{path}[{index}]")
            for index, row in enumerate(_list(self._fields.get(rows), path))
        ]

    def _present(self, key: str, value: Optional[Value]) -> Value:
        """Give a required field's value; a missing or null one is unexpected."""
        if value is None:
            raise UnexpectedResponse(f"unexpected answer: {self.path}.{key} is missing")
        return value

    def _wrong(self, key: str, kind: str) -> UnexpectedResponse:
        """Make the failure for a field of the wrong type."""
        return UnexpectedResponse(f"unexpected answer: {self.path}.{key} is not {kind}")
