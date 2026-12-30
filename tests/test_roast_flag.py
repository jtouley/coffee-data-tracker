"""The roast check's rule and its sealed scoring (eval/roast_check/roast_flag.py), on made-up places."""

from __future__ import annotations

import json

import pytest

from eval.roast_check import roast_flag as rf


def site(outcome="read", roast=False, bags=True):
    return {"outcome": outcome, "roast_phrases": [{"phrase": "we roast"}] if roast else [],
            "sells_bags": {"by": "catalog:shopify"} if bags else None}  # fmt: skip


@pytest.mark.parametrize(
    ("facts", "search", "want"),
    [
        (site(roast=True), None, True),
        (site(roast=True), {"roasts": "no"}, True),
        (site(), {"roasts": "yes"}, True),
        (site(), {"roasts": "unsure"}, False),
        (site(), None, False),
        (site(roast=True, bags=False), {"roasts": "yes"}, False),
        (site("closed", roast=True), {"roasts": "yes"}, False),
        (site("refused"), {"roasts": "yes"}, False),
    ],
)
def test_the_rule(facts, search, want):
    assert rf.flag(facts, search) is want


def test_only_an_open_shop_that_does_not_say_it_roasts_is_searched():
    assert rf.needs_search(site())
    assert not any(map(rf.needs_search, (site(roast=True), site(bags=False), site("empty"))))
    with pytest.raises(SystemExit):
        rf.flagged_in({"a": site()}, {})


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
