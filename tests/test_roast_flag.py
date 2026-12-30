"""The roast check's rule and its sealed scoring (eval/roast_check/roast_flag.py), on made-up places."""

from __future__ import annotations

import json

import pytest

from coffeedata import screen_rules
from eval.roast_check import roast_flag as rf
from eval.roast_check.whose_coffee import whose


def site(outcome="read", roast=False, bags=True):
    return {"outcome": outcome, "roast_phrases": [{"phrase": "we roast"}] if roast else [],
            "sells_bags": {"by": "catalog:shopify"} if bags else None}  # fmt: skip


YES, NO = {"roasts": "yes"}, {"roasts": "no"}


@pytest.mark.parametrize(
    ("facts", "search", "name", "want"),
    [
        (site(roast=True), None, "own", True),
        (site(roast=True), NO, "own", True),
        (site(), YES, "own", True),
        (site(), {"roasts": "unsure"}, "own", False),
        # no name on the coffee: the site's own word isn't enough
        (site(roast=True), NO, "none", False),
        (site(roast=True), YES, "none", True),
        (site(), YES, "no_list", True),
        # another roaster's coffee, or no coffee at all, whatever else is said
        (site(roast=True), YES, "other", False),
        (site(roast=True), YES, "no_coffee", False),
        (site(roast=True, bags=False), YES, "own", False),
        (site("closed", roast=True), YES, "own", False),
    ],
)
def test_the_rule(facts, search, name, want):
    assert rf.flag(facts, search, name) is want


def test_only_places_a_search_can_change_are_searched():
    assert rf.needs_search(site(), "own") and rf.needs_search(site(roast=True), "none")
    assert not rf.needs_search(site(roast=True), "own")
    assert not any(rf.needs_search(site(), w) for w in ("other", "no_coffee"))
    with pytest.raises(SystemExit):
        rf.flagged_in({"a": site()}, {}, {}, [{"id": "a", "name": "A", "domain": "a.com"}])


def coffee(vendor, title="House Blend Coffee"):
    return {"title": title, "vendor": vendor, "product_type": "Coffee", "tags": [],
            "variants": [{"title": "12 oz", "price": 18.0, "grams": 340}]}  # fmt: skip


KNOWN = screen_rules.KnownRoasters(["Madcap Coffee Company", "Intelligentsia Coffee"])


@pytest.mark.parametrize(
    ("vendor", "want"),
    [
        ("Made Up Coffee", "own"),
        ("Made Up Coffee Company", "own"),
        ("made-up", "own"),
        ("Madcap Coffee Company", "other"),
        ("Intelligentsia", "other"),
        ("A Brand Nobody Knows", "other"),
        ("My Store", "none"),
        ("", "none"),
    ],
)
def test_whose_name_is_on_the_coffee(vendor, want):
    assert whose([coffee(vendor)], "The Made Up Cafe", "madeup.com", KNOWN) == want


def test_the_name_on_most_of_the_coffee_counts():
    own, madcap, mug = (
        coffee("Made Up"),
        coffee("Madcap Coffee"),
        coffee("Made Up", "Logo Mug") | {"product_type": "Mug"},
    )
    assert whose([own, own, madcap], "Made Up", "a.com", KNOWN) == "own"
    assert whose([own, madcap, madcap], "Made Up", "a.com", KNOWN) == "other"
    assert whose([mug], "Made Up", "a.com", KNOWN) == "no_coffee"
    # a word in common isn't the same name
    assert whose([coffee("Counter Culture Coffee")], "The Counter", "thecounter.com", KNOWN) == "other"


def test_a_store_on_a_platforms_address_goes_by_its_own_name():
    s = site() | {"id": "a"}
    got = {"a": {"outcome": "read", "products": [coffee("Dobson Hill")]}}
    place = {"id": "a", "name": "City Depot", "domain": "dobson-hill-coffee.myshopify.com"}
    assert rf.names({"a": s}, got, [place]) == {"a": "own"}


@pytest.mark.parametrize(
    ("host", "want"),
    [
        ("shop.a.com", "a.com"),
        ("shop.a.co.uk", "a.co.uk"),
        ("shop.made-up.myshopify.com", "made-up.myshopify.com"),
        ("made-up.square.site", "made-up.square.site"),
    ],
)
def test_one_business_is_one_group(host, want):
    assert rf.group(host) == want


@pytest.fixture
def drawn(tmp_path, monkeypatch):
    monkeypatch.setattr(rf, "D", tmp_path)
    frame = {f"coffee{n}.com": [["Coffee", "coffee_shop", "", "Town", "OH"]] for n in range(900)}
    frame |= {f"place{n}.com": [["Place", "cafe", "", "Town", "OH"]] for n in range(900)}
    frame["coffee-dc.com"] = [["Coffee", "coffee_shop", "", "Washington", "DC"]]
    (tmp_path / "frame.json").write_text(json.dumps(frame))
    rf.draw(str(tmp_path / "frame.json"))
    return rf.items(tmp_path / "items_test.json")


def test_the_draw_is_the_test_partition_only_and_repeats(drawn, tmp_path):
    assert drawn and all(rf.in_test(i["domain"]) and i["state"] != "DC" for i in drawn)
    rf.draw(str(tmp_path / "frame.json"))
    assert rf.items(tmp_path / "items_test.json") == drawn


def test_the_weights_stand_for_every_candidate(drawn):
    flagged = {i["id"] for i in drawn[:30]}
    weight = rf.to_label(flagged)
    assert flagged <= set(weight)
    assert sum(weight.values()) == pytest.approx(1800)


def test_weights_count_in_a_share_and_widen_its_interval():
    p, low, high, _ = rf.share([(True, 1.0)] * 50 + [(False, 1.0)] * 50)
    assert p == 0.5
    weighted = rf.share([(True, 9.0)] * 50 + [(False, 1.0)] * 50)
    assert weighted[0] == 0.9
    assert weighted[2] - weighted[1] > rf.wilson(0.9, 100)[1] - rf.wilson(0.9, 100)[0]
    assert low < 0.5 < high


def test_the_frozen_rule_keeps_its_validation_numbers():
    """The reused labels the numbers in README.md rest on are still there."""
    assert sum(r["label"] == "in_scope" for r in rf.labels("validation").values()) == 36
