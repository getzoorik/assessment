"""Typed reads of JSON answers."""

import unittest
from typing import Callable, List, Tuple

from zoorik.cloud.fields import Listed, Record, decimal, listed, numbers_of, parse_json, records_of, texts_of
from zoorik.errors import AccessDenied, UnexpectedResponse

ANSWER = {
    "name": "cluster-one",
    "count": 3,
    "price": 0.5,
    "private": True,
    "zones": ["1", "2"],
    "labels": {"team": "one"},
    "sizes": [1, 2.5],
    "tags": {"env": "dev", "empty": "", "odd": None, "nested": {}},
    "profile": {"mode": "System"},
    "pools": [{"name": "system"}, {"name": "user"}],
    "terms": {"term-one": {"unit": "Hrs"}},
    "flags": [1, True],
    "nothing": None,
    "most": "1.5",
}


class ParseTest(unittest.TestCase):
    """parse_json, records_of and texts_of."""

    def test_json_is_parsed(self) -> None:
        """A whole JSON answer is parsed."""
        self.assertEqual(parse_json('{"a": [1, 2]}', "az"), {"a": [1, 2]})

    def test_half_a_character_is_a_question_mark(self) -> None:
        """A name cut inside a character holds half of it, which nothing can write; a whole one stays as it is."""
        self.assertEqual(parse_json('{"a": "cut \\ud83d", "b": "\\uDE00\\ud83d"}', "az"), {"a": "cut ?", "b": "??"})
        self.assertEqual(parse_json('{"a": "\\ud83d\\ude00", "b": 0.1}', "az"), {"a": "\U0001f600", "b": 0.1})

    def test_an_empty_or_malformed_answer_is_unexpected(self) -> None:
        """An answer that is not JSON names its source."""
        for text in ("", "not json", '{"a": '):
            with self.assertRaisesRegex(UnexpectedResponse, r"^unexpected answer: az gave no JSON$"):
                parse_json(text, "az")

    def test_a_list_of_objects_is_read(self) -> None:
        """Each object of a list is a record named by its place."""
        records = records_of([{"name": "a"}, {"name": "b"}], "az aks list")
        self.assertEqual([record.text("name") for record in records], ["a", "b"])
        self.assertEqual(records[1].path, "az aks list[1]")

    def test_a_list_of_another_shape_is_unexpected(self) -> None:
        """A value that is not a list, or holds something other than objects or texts, is named."""
        with self.assertRaisesRegex(UnexpectedResponse, r"az aks list is not a list$"):
            records_of({"name": "a"}, "az aks list")
        with self.assertRaisesRegex(UnexpectedResponse, r"az aks list\[1\] is not an object$"):
            records_of([{"name": "a"}, "b"], "az aks list")
        with self.assertRaisesRegex(UnexpectedResponse, r"regions is not a list of texts$"):
            texts_of(["eu-west-1", 2], "regions")
        with self.assertRaisesRegex(UnexpectedResponse, r"values is not a list of numbers$"):
            numbers_of([1, True], "values")
        self.assertEqual(texts_of(["eu-west-1"], "regions"), ["eu-west-1"])
        self.assertEqual(numbers_of([1, 0.5], "values"), [1.0, 0.5])


class ListedTest(unittest.TestCase):
    """listed."""

    def read(self, *answers: object) -> Listed[str]:
        """Read the location of each of the answers of a list."""
        return listed(records_of(list(answers), "az aks list"), lambda record: record.record("place").text("location"))

    def test_a_record_that_cant_be_read_leaves_out_only_itself(self) -> None:
        """The other records of its list are read, in their order, and it is kept with its reason."""
        first, third = {"place": {"location": "eastus"}}, {"place": {"location": "westus"}}
        clusters = self.read(first, {"name": "cluster-two", "place": {}}, third)
        self.assertEqual(clusters.read, ("eastus", "westus"))
        (unreadable,) = clusters.unreadable
        self.assertEqual(unreadable.reason, "its record can't be read: place.location is missing")
        self.assertEqual(unreadable.record.path, "az aks list[1]")
        self.assertEqual(unreadable.record.known_text("name"), "cluster-two")

    def test_a_list_whose_records_can_all_be_read_leaves_none_out(self) -> None:
        """A list of good records, and an empty one, give no unreadable record."""
        self.assertEqual(self.read({"place": {"location": "eastus"}}), Listed(("eastus",), ()))
        self.assertEqual(self.read(), Listed((), ()))

    def test_a_failure_of_another_kind_is_not_a_records(self) -> None:
        """Only an answer of another shape leaves a record out; every other failure still ends the read."""

        def denied(record: Record) -> str:
            raise AccessDenied(f"access denied: {record.path}")

        with self.assertRaisesRegex(AccessDenied, r"^access denied: az aks list\[0\]$"):
            listed(records_of([{}], "az aks list"), denied)


class TableTest(unittest.TestCase):
    """Record.table."""

    def test_each_row_is_read_by_its_columns_names(self) -> None:
        """The columns say what each value of a row is, in their order; a short row lacks the columns it ends before."""
        table = {"columns": [{"name": "cost"}, {"name": "meter"}], "rows": [[1.5, "m-one"], [2, None], [3.0]]}
        first, second, short = Record(table, "answer").table("columns", "rows")
        self.assertEqual((first.number("cost"), first.text("meter")), (1.5, "m-one"))
        self.assertEqual((second.number("cost"), second.optional_text("meter")), (2.0, None))
        with self.assertRaisesRegex(UnexpectedResponse, r"^unexpected answer: answer\.rows\[2\]\.meter is missing$"):
            short.text("meter")

    def test_a_table_of_another_shape_is_unexpected(self) -> None:
        """Its columns, its rows or one of them aren't what the API documents."""
        columns = [{"name": "cost"}]
        for table, message in (
            ({"rows": []}, r"answer\.columns is missing$"),
            ({"columns": [{}], "rows": []}, r"answer\.columns\[0\]\.name is missing$"),
            ({"columns": columns}, r"answer\.rows is not a list$"),
            ({"columns": columns, "rows": [[1.0], {"cost": 1.0}]}, r"answer\.rows\[1\] is not a list$"),
        ):
            with self.assertRaisesRegex(UnexpectedResponse, message):
                Record(table, "answer").table("columns", "rows")


class RecordTest(unittest.TestCase):
    """Record."""

    def setUp(self) -> None:
        """Read the made-up answer."""
        self.record = Record(ANSWER, "answer")

    def test_required_fields_are_read_as_their_type(self) -> None:
        """Each reader gives its field as the API documents it."""
        record = self.record
        self.assertEqual(record.text("name"), "cluster-one")
        self.assertEqual(record.integer("count"), 3)
        self.assertEqual(record.number("price"), 0.5)
        self.assertEqual(record.number("count"), 3.0)
        self.assertEqual(record.decimal("most"), 1.5)
        self.assertIs(record.flag("private"), True)
        self.assertEqual(record.texts("zones"), ["1", "2"])
        self.assertEqual(record.text_map("labels"), {"team": "one"})
        self.assertEqual(record.numbers("sizes"), [1.0, 2.5])
        self.assertEqual(record.record("profile").text("mode"), "System")
        self.assertEqual([pool.text("name") for pool in record.records("pools")], ["system", "user"])
        self.assertEqual([term.text("unit") for term in record.keyed_records("terms")], ["Hrs"])

    def test_a_missing_or_null_required_field_is_unexpected(self) -> None:
        """A required field that is left out or null is named by its path."""
        for key in ("absent", "nothing"):
            with self.assertRaisesRegex(UnexpectedResponse, rf"^unexpected answer: answer\.{key} is missing$"):
                self.record.text(key)

    def test_an_optional_field_that_is_missing_or_null_is_none(self) -> None:
        """An optional field reads as None whether it is left out or sent as null."""
        record = self.record
        for key in ("absent", "nothing"):
            self.assertIsNone(record.optional_text(key))
            self.assertIsNone(record.optional_integer(key))
            self.assertIsNone(record.optional_number(key))
            self.assertIsNone(record.optional_flag(key))
            self.assertIsNone(record.optional_record(key))
            self.assertIsNone(record.optional_records(key))
            self.assertIsNone(record.optional_texts(key))
            self.assertIsNone(record.optional_keyed_records(key))
            self.assertIsNone(record.optional_text_map(key))

    def test_a_field_of_another_type_is_unexpected(self) -> None:
        """A field of the wrong type is named with the type it should have; true is not a number."""
        record = self.record
        cases: List[Tuple[Callable[[], object], str]] = [
            (lambda: record.text("count"), r"answer\.count is not a text"),
            (lambda: record.integer("private"), r"answer\.private is not a whole number"),
            (lambda: record.integer("price"), r"answer\.price is not a whole number"),
            (lambda: record.number("private"), r"answer\.private is not a number"),
            (lambda: record.decimal("name"), r"answer\.name is not a number"),
            (lambda: record.decimal("price"), r"answer\.price is not a text"),
            (lambda: record.decimal("nothing"), r"answer\.nothing is missing"),
            (lambda: record.flag("name"), r"answer\.name is not true or false"),
            (lambda: record.record("name"), r"answer\.name is not an object"),
            (lambda: record.records("profile"), r"answer\.profile is not a list"),
            (lambda: record.keyed_records("zones"), r"answer\.zones is not an object"),
            (lambda: record.text_map("terms"), r"answer\.terms is not an object of texts"),
            (lambda: record.numbers("zones"), r"answer\.zones is not a list of numbers"),
            (lambda: record.numbers("labels"), r"answer\.labels is not a list"),
            (lambda: record.numbers("flags"), r"answer\.flags is not a list of numbers"),
            (lambda: record.numbers("nothing"), r"answer\.nothing is missing"),
        ]
        for read, message in cases:
            with self.assertRaisesRegex(UnexpectedResponse, message):
                read()

    def test_a_number_that_is_no_number_or_past_64_bits_is_unexpected(self) -> None:
        """JSON may hold either, and no API gives one: a figure worked out of it would be none."""
        whole, number = r"answer\.count is not a whole number$", r"answer\.count is not a number$"
        for written in ("NaN", "Infinity", "-Infinity", "1e400", "9223372036854775809", "-" + "9" * 400, "9" * 400):
            record = Record(parse_json(f'{{"count": {written}, "counts": [1, {written}]}}', "az"), "answer")
            with self.subTest(written[:20]):
                with self.assertRaisesRegex(UnexpectedResponse, whole):
                    record.integer("count")
                with self.assertRaisesRegex(UnexpectedResponse, number):
                    record.number("count")
                with self.assertRaisesRegex(UnexpectedResponse, r"answer\.counts is not a list of numbers$"):
                    record.numbers("counts")
        for count in (2**63, -(2**63)):
            record = Record({"count": count, "counts": [count]}, "answer")
            with self.subTest(count):
                self.assertEqual((record.integer("count"), record.number("count")), (count, float(count)))
                self.assertEqual(record.numbers("counts"), [float(count)])

    def test_a_text_that_is_no_number_or_one_past_64_bits_is_none(self) -> None:
        """Python reads "nan", "inf" and 1e400 as numbers, and a figure worked out of them would be none."""
        unread = ("nan", "inf", "-Infinity", "1e400", "1e19", "-" + "9" * 400, "9" * 5000, "", " ", "many", "1,5")
        for text in unread:
            with self.subTest(text[:20]):
                self.assertIsNone(decimal(text))
        read = (("0.0880000000", 0.088), ("-1.5", -1.5), ("100", 100.0), ("9E-7", 0.0000009), ("1e18", 10.0**18))
        for text, number in read:
            with self.subTest(text):
                self.assertEqual(decimal(text), number)

    def test_a_record_that_cant_be_read_is_named_by_the_texts_it_gives(self) -> None:
        """A text names the record; a field that is missing, null or of another type gives an empty name."""
        names = [self.record.known_text(key) for key in ("name", "absent", "nothing", "count")]
        self.assertEqual(names, ["cluster-one", "", "", ""])

    def test_a_known_field_is_read_whatever_the_record_holds(self) -> None:
        """A number, a flag, an object or a list that is missing, null or of another type is empty; true is none."""
        numbers = [self.record.known_integer(key) for key in ("count", "absent", "nothing", "private", "price", "name")]
        self.assertEqual(numbers, [3, 0, 0, 0, 0, 0])
        flags = [self.record.known_flag(key) for key in ("private", "absent", "nothing", "count", "name", "profile")]
        self.assertEqual(flags, [True, False, False, False, False, False])
        self.assertFalse(Record({"private": False}, "cluster-one").known_flag("private"))
        self.assertEqual(self.record.known_record("profile").text("mode"), "System")
        for key in ("absent", "nothing", "pools", "name"):
            self.assertEqual(self.record.known_record(key).known_text("mode"), "")
        self.assertEqual([pool.text("name") for pool in self.record.known_records("pools")], ["system", "user"])
        for key in ("absent", "nothing", "profile", "zones"):
            self.assertEqual(self.record.known_records(key), [])

    def test_the_texts_an_object_holds_are_read_whatever_else_it_holds(self) -> None:
        """A tag that isn't a text leaves out only itself; an object that is missing, null or not one holds none."""
        self.assertEqual(self.record.known_texts("tags"), {"env": "dev", "empty": ""})
        for key in ("absent", "nothing", "name", "zones"):
            self.assertEqual(self.record.known_texts(key), {})

    def test_a_record_must_be_an_object(self) -> None:
        """A value that is not an object can't be read as a record."""
        with self.assertRaisesRegex(UnexpectedResponse, r"^unexpected answer: az account show is not an object$"):
            Record(["sub-one"], "az account show")
