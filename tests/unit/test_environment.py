"""What says whether a thing is production."""

import unittest
from typing import Dict

from zoorik.environment import Labels, may_not_be_production, non_production, tag_texts, words

SAY_NOT = ("dev", "vm-dev01", "apiDev", "e2e-test", "UAT_2", "qa", "stage", "my-staging", "sandbox.eu", "demo1")
SAY_NOTHING = ("device", "latest", "contest", "demolition", "qatar", "delivery", "products", "nonstop", "web01")
SAY_IT = ("prod01", "PROD", "web01-prod", "prd-eu", "live-demo", "prod-test-runner", "presto-prod", "Production")


def named(*names: str, offer: bool = False) -> bool:
    """Tell whether a thing whose levels are one text each isn't production."""
    return non_production(Labels(tuple((name,) for name in names), offer))


def tagged(tags: Dict[str, str]) -> bool:
    """Tell whether a thing with these tags and nothing else isn't production."""
    return non_production(Labels((tag_texts(tags),), False))


class WordsTest(unittest.TestCase):
    """The words of a name."""

    def test_non_production_words(self) -> None:
        """A whole word says it; digits, marks and capitals end a word."""
        for name in SAY_NOT:
            self.assertTrue(named(name), name)

    def test_words_that_only_look_like_it(self) -> None:
        """Part of a word says nothing, so the thing is production."""
        for name in SAY_NOTHING:
            self.assertFalse(named(name), name)

    def test_production_words(self) -> None:
        """A name that says production is production, whatever else it says."""
        for name in SAY_IT:
            self.assertFalse(named(name), name)
            self.assertFalse(named(name, "dev-rg", offer=True), name)

    def test_non_and_pre_join_their_word(self) -> None:
        """Every way to write non-production and pre-production is one word."""
        for name in ("non-prod", "Non_Production", "nonprod", "nonproduction", "nonprd", "NonProd", "non.prd"):
            self.assertEqual(words(name), {"nonprod"}, name)
        for name in ("preProd", "pre-production", "pre prod", "Pre-Production", "preprod2"):
            self.assertEqual(words(name), {"preprod"}, name)


class LevelsTest(unittest.TestCase):
    """The nearest level that says something decides."""

    def test_a_level_that_says_nothing_passes_on(self) -> None:
        """Vm web-01 in group dev-rg isn't production; vm prod01 in it is."""
        self.assertTrue(named("web-01", "dev-rg", "prod subscription"))
        self.assertFalse(named("prod01", "dev-rg"))

    def test_nothing_said_is_production(self) -> None:
        """With no word anywhere, only a Dev/Test offer says it isn't production."""
        self.assertFalse(named("web-01", "shop"))
        self.assertTrue(named("web-01", "shop", offer=True))

    def test_what_says_nothing_may_not_be_production(self) -> None:
        """It may be either, so only a thing that says it is production is sure to be."""
        for name, expected in (("vm-dev", True), ("web-01", True), ("vm-prod", False), ("dev-prod", False)):
            self.assertIs(may_not_be_production(Labels(((name,),), False)), expected, name)

    def test_a_tag_wins_over_a_name(self) -> None:
        """Tag env: prod on a VM called dev-vm is production."""
        self.assertFalse(non_production(Labels((tag_texts({"env": "prod"}), ("dev-vm",)), True)))


class TagsTest(unittest.TestCase):
    """Which tags speak."""

    def test_an_environment_key(self) -> None:
        """Its value says it, whatever the key is written like."""
        for tags in ({"acme.com/environment": "dev"}, {"envType": "uat"}, {"ENV": "Non-Production"}, {"Stage": "qa"}):
            self.assertTrue(tagged(tags), tags)

    def test_a_key_set_to_yes(self) -> None:
        """A mark speaks by its key."""
        self.assertTrue(tagged({"nonprod": "true"}))
        self.assertFalse(tagged({"production": "yes", "env": "dev"}))
        self.assertEqual(tag_texts({"sandbox": "no"}), ())

    def test_the_domain_of_a_label_says_nothing(self) -> None:
        """It says whose the label is. A path before a key is part of it, and two owners' keys of a name both speak."""
        self.assertEqual(tag_texts({"policy.example.dev/include": "true", "env.example.com/team": "qa"}), ("include",))
        self.assertEqual(tag_texts({"env/team": "qa", "example/test": "1"}), ("qa", "example/test"))
        self.assertFalse(tagged({"one.example.com/env": "prod", "two.example.com/env": "dev"}))

    def test_other_tags_say_nothing(self) -> None:
        """A team called dev runs production too."""
        for tags in ({"team": "dev"}, {"owner": "qa-guild"}, {"test-owner": "anna"}):
            self.assertEqual(tag_texts(tags), (), tags)


if __name__ == "__main__":
    unittest.main()
