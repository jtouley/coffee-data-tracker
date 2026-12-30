"""Adding many roasters at once (roaster_list, `add-roaster --list` and the "Add several roasters" form)."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from coffeedata import cli, decisions, discover, registry, roaster_list
from coffeedata.lake import Lake

ROOT = Path(__file__).resolve().parents[1]
LIST = """
https://www.newroaster.example/, New Roaster, OR, Portland

shop.second.example, "Second, Bean and Co", Vermont
"""


@pytest.fixture
def asked(tmp_path, monkeypatch) -> list[str]:
    """The sites the probe was sent to: none is fetched. The lake is a local folder."""
    monkeypatch.setenv("COFFEEDATA_LAKE", str(tmp_path / "lake"))
    sites: list[str] = []

    def probe(domains, workers=16, deadline_s=None, paced=False):
        assert paced or len(domains) == 1  # a list never goes out faster than Shopify's budget
        sites.extend(domains)
        now = datetime.now(UTC).replace(microsecond=0)
        return [
            {"run_date": now.date(), "probed_at": now, "roaster_id": d, "status": "ok", "http_status": 200,
             "final_host": d, "platform": "shopify"}
            for d in domains if d != "slow.example"
        ]  # fmt: skip

    monkeypatch.setattr(discover, "probe", probe)
    return sites


def run(tmp_path, text: str, *flags: str) -> None:
    path = tmp_path / "list.csv"
    path.write_text(text)
    cli.main(["add-roaster", "--list", str(path), *flags])


def known(**row) -> None:
    Lake().write("registry", f"registry/source={row['source']}/{row['roaster_id']}.parquet",
                 [{"added_at": datetime.now(UTC), "name": "Known", "state": "OR"} | row])  # fmt: skip


def files(table: str) -> list[Path]:
    return [p for p in (Lake().root / table).rglob("*.parquet") if "schema" not in p.name]


def test_the_list_is_read():
    assert roaster_list.parse(LIST) == [
        roaster_list.Entry("newroaster.example", "New Roaster", "OR", "Portland"),
        roaster_list.Entry("second.example", "Second, Bean and Co", "VT"),
    ]


@pytest.mark.parametrize(
    ("line", "why"),
    [
        ("a.example, A", "expected website, name, state, city"),
        ("a.example, Hex Coffee, Wine, and Kitchen, NC", "a name with a comma goes in quotes"),
        ("instagram.com/a, A, OR", "not a roaster website"),
        ("127.0.0.1, A, OR", "not a roaster website"),
        ("a.example, A, Ontario", "not a US state"),
        ("a.example, A, ", "the state is missing"),
        ("a.example, , OR", "the name is missing"),
        ("a.example, Hex Coffee, Co., OR", "a name with a comma goes in quotes"),
        ("a.example, Wash, Washington, DC", "a name with a comma goes in quotes"),
        ("a.example, A, KS, Kansas City MO", "has a state in the city's place"),
        ("a.example, A, KS, Kansas City MO.", "has a state in the city's place"),
        ('a.example, A, KS, "Kansas City,MO"', "has a state in the city's place"),
        ("a.example, A, DC, Washington D.C.", "has a state in the city's place"),
        ("[a.example](https://a.example), A, OR", "not a roaster website"),
        ("St. Mark Coffee, stmark.example, OR", "not a roaster website"),
        ("info@a.example, A, OR", "not a roaster website"),
        ("www.newroaster.example, Again, OR", "newroaster.example is already on line 2"),
    ],
)
def test_one_bad_line_stops_the_whole_list(line, why, asked, tmp_path):
    with pytest.raises(SystemExit) as e:
        run(tmp_path, LIST + line)
    assert why in str(e.value) and "line 5" in str(e.value) and "\n" not in str(e.value)
    assert asked == [] and not files("registry")


def test_a_long_list_of_bad_lines_names_the_first(asked, tmp_path):
    with pytest.raises(SystemExit, match=r"line 20: .*; and 680 more$"):
        run(tmp_path, "a.example\n" * 700)


@pytest.mark.parametrize("city", ["St. Louis", "Winston-Salem", "Coeur d'Alene", "Port O'Connor", ""])
def test_a_real_city_is_taken(city):
    assert roaster_list.parse(f"a.example, A, OR, {city}")[0].city == city


def test_every_bad_line_is_named(asked, tmp_path):
    with pytest.raises(SystemExit, match=r"line 1: .*line 2: "):
        run(tmp_path, "nodot, A, OR\nb.example, B, Nowhere")


@pytest.mark.parametrize("text", ["", "\n \n"])
def test_an_empty_list_is_an_error(text):
    with pytest.raises(roaster_list.ListError, match="empty"):
        roaster_list.parse(text)


def test_the_roasters_are_recorded_in_one_file_and_probed_once(asked, tmp_path, capsys):
    run(tmp_path, LIST + "slow.example, Slow, OR")
    assert asked == ["newroaster.example", "second.example", "slow.example"]
    assert len(files("registry")) == len(files("probes")) == 1
    state = {s.roaster.roaster_id: s for s in registry.current(Lake())}
    new = state["newroaster.example"]
    assert (new.roaster.name, new.roaster.city, new.roaster.state) == ("New Roaster", "Portland", "OR")
    assert new.roaster.platform == "shopify"
    out = capsys.readouterr().out
    assert "Added 3 of 3 roasters" in out
    assert (
        "| New Roaster | `newroaster.example` | Portland, OR | added; probe `ok`, platform `shopify` |" in out
    )
    assert "`slow.example` | OR | added; its site wasn't asked yet" in out


def test_a_roaster_that_opted_out_is_never_added_or_fetched(asked, tmp_path, capsys):
    known(source="manual", roaster_id="newroaster.example", opted_out=True)
    run(tmp_path, LIST)
    assert asked == ["second.example"]
    assert "`newroaster.example` | Portland, OR | not added: opted out" in capsys.readouterr().out


@pytest.mark.parametrize(
    "website", ["newroaster.example", "me@newroaster.example", "newroaster.example#shop"]
)
def test_the_one_roaster_form_never_fetches_an_opted_out_site(website, asked, tmp_path):
    known(source="manual", roaster_id="newroaster.example", opted_out=True)
    form = tmp_path / "issue.md"
    form.write_text(f"### Name\n\nNew Roaster\n\n### Website\n\n{website}\n\n### State\n\nOR\n")
    with pytest.raises(SystemExit, match="opted out|not a roaster website"):
        cli.main(["add-roaster", "--file", str(form)])
    assert asked == []


def test_a_known_roaster_is_skipped_unless_only_openstreetmap_has_it(asked, tmp_path, capsys):
    known(source="overture-2026-11-18.0", roaster_id="newroaster.example")
    redirects("newroaster.example", "newroaster.example")  # its shop has answered
    known(source="osm", roaster_id="second.example")
    run(tmp_path, LIST + "vividcoffee.com, Vivid, VT")  # vividcoffee.com is in the seed
    assert asked == ["second.example"]
    out = capsys.readouterr().out
    assert "Added 1 of 3" in out and out.count("already in the registry") == 2


def redirects(rid: str, host: str) -> None:
    now = datetime.now(UTC)
    Lake().write_partition("probes", "2026-11-02", f"b-{rid}", [
        {"run_date": now.date(), "probed_at": now, "roaster_id": rid, "status": "ok", "final_host": host}
    ])  # fmt: skip


def test_a_known_roaster_whose_shop_never_answered_is_asked_again(asked, tmp_path, capsys):
    """2026-12-30: Shopify refused 175 roasters' first probe, so the crawl couldn't read them, and the weekly probe
    would have waited until January 18."""
    known(source="manual", roaster_id="newroaster.example")
    refused("newroaster.example", "newroaster.example")
    run(tmp_path, "newroaster.example, New Roaster, OR, Portland")
    assert asked == ["newroaster.example"] and not [f for f in files("registry") if "list-" in f.name]
    assert {s.roaster.roaster_id: s.status for s in registry.current(Lake())}[
        "newroaster.example"
    ] == "pending"
    out = capsys.readouterr().out
    assert "Added 0 of 1 roasters. 1 already in the registry had never answered: 1 asked again." in out
    assert "not added: already in the registry; asked again: probe `ok`, platform `shopify` |" in out
    run(tmp_path, "newroaster.example, New Roaster, OR, Portland")
    assert asked == ["newroaster.example"]  # it has answered: never asked again from a list


def refused(rid: str, host: str) -> None:
    now = datetime.now(UTC)
    Lake().write_partition("probes", "2026-12-30", f"b-{rid}", [
        {"run_date": now.date(), "probed_at": now, "roaster_id": rid, "status": "blocked", "final_host": host,
         "platform": "", "http_status": 429}
    ])  # fmt: skip


def test_one_whose_address_leads_to_an_opted_out_store_is_never_asked_again(asked, tmp_path):
    known(source="manual", roaster_id="newroaster.example")
    refused("newroaster.example", "www.gone.example")
    known(source="manual", roaster_id="gone.example", opted_out=True)
    run(tmp_path, "newroaster.example, New Roaster, OR")
    assert asked == []


def test_a_refusal_is_reported_but_never_recorded(asked, tmp_path, monkeypatch, capsys):
    """Recorded, it would put the roaster's next weekly probe off by two weeks, and a second one by four."""

    def probe(domains, deadline_s=None, paced=False):
        return [{"roaster_id": domains[0], "status": "blocked", "platform": "", "final_host": domains[0]}]

    monkeypatch.setattr(discover, "probe", probe)
    known(source="manual", roaster_id="second.example")
    run(tmp_path, LIST)
    assert not files("probes")
    out = capsys.readouterr().out
    assert "added; probe `blocked`, platform `unknown` |" in out
    assert "1 already in the registry had never answered: 0 asked again." in out
    assert "its site wasn't asked again yet: send it again |" in out


def test_a_second_address_of_a_known_store_is_that_store(asked, tmp_path, capsys):
    """An opted-out store isn't fetched at the address its site moved to either; one still listed isn't added twice."""
    known(source="manual", roaster_id="old.example", opted_out=True)
    redirects("old.example", "www.newroaster.example")
    known(source="manual", roaster_id="other.example")
    redirects("other.example", "shop.second.example")
    run(tmp_path, LIST)
    out = capsys.readouterr().out
    assert asked == [] and "not added: opted out" in out
    assert "not added: already in the registry as other.example" in out


def test_a_shared_host_says_nothing_about_whose_store_it_is(asked, tmp_path):
    known(source="manual", roaster_id="old.example", opted_out=True)
    redirects("old.example", "www.bigcartel.com")  # a closed store sent on to its platform
    run(tmp_path, "bigcartel.com, Other, OR")
    assert asked == ["bigcartel.com"]


def test_a_file_saved_by_excel(asked, tmp_path):
    path = tmp_path / "list.csv"
    path.write_bytes("\ufeffa.example, A, OR\r\nb.example, B, OR\r\n".encode())
    cli.main(["add-roaster", "--list", str(path)])
    assert asked == ["a.example", "b.example"]


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_the_footer_of_an_issue_claude_opened_is_no_roaster(eol, asked, tmp_path):
    body = "### Roasters\n\na.example, A, OR\nb.example, B, VT\n\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_\n"
    form = tmp_path / "issue.md"
    form.write_bytes(body.replace("\n", eol).encode())
    cli.main(["add-roaster", "--file", str(form)])
    assert asked == ["a.example", "b.example"]


def test_the_footer_is_no_part_of_the_one_roaster_form(asked, tmp_path):
    form = tmp_path / "issue.md"
    form.write_text("### Name\n\nA\n\n### Website\n\na.example\n\n### State\n\nOR\n\n"
                    "---\n_Generated by [Claude Code](https://claude.ai/code)_")  # fmt: skip
    cli.main(["add-roaster", "--file", str(form)])
    assert asked == ["a.example"]


def test_a_heading_in_the_forms_list_stops_it(asked, tmp_path):
    form = tmp_path / "issue.md"
    form.write_text("### Roasters\n\na.example, A, OR\n### Vermont\nb.example, B, VT\n")
    with pytest.raises(SystemExit, match="heading"):
        cli.main(["add-roaster", "--file", str(form)])
    assert asked == []


def test_a_list_too_long_for_one_reply_is_refused():
    with pytest.raises(roaster_list.ListError, match="at most 300"):
        roaster_list.parse("\n".join(f"a{i}.example, A, OR" for i in range(301)))


def test_a_run_that_stops_while_probing_has_added_the_roasters(asked, tmp_path, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(Lake, "publish", lambda self, message, **k: sent.append(message))

    def crash(*a, **k):
        assert sent == ["add 2 roasters"]
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(discover, "probe", crash)
        with pytest.raises(KeyboardInterrupt):
            run(tmp_path, LIST)
    run(tmp_path, LIST)  # nothing is new, but a run whose upload failed left files to send
    assert sent == ["add 2 roasters", "add 0 roasters", "probe 2 listed roasters"]
    assert asked == ["newroaster.example", "second.example"]  # the sites the stopped run didn't reach


def test_flags_that_cant_be_read_stop_the_list(asked, tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "read_served", lambda lake: False)
    with pytest.raises(SystemExit, match="couldn't be read"):
        run(tmp_path, LIST)
    assert asked == [] and not files("registry")


def test_the_owners_flags_are_kept(asked, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(registry, "read_served", lambda lake: {})
    monkeypatch.setattr(decisions, "source_roasters", lambda doc: ["second.example"])
    monkeypatch.setattr(decisions, "not_roasters", lambda doc: ["newroaster.example"])
    run(tmp_path, LIST)
    out = capsys.readouterr().out
    assert asked == ["second.example"]  # one the owner flagged Roaster, whose shop no probe has found
    assert not files("registry")
    assert "marked not a roaster in the admin" in out and "already in the registry" in out


def test_a_dry_run_writes_and_fetches_nothing(asked, tmp_path, capsys):
    known(source="manual", roaster_id="third.example")
    run(tmp_path, "third.example, Third, OR", "--dry-run")
    assert "its site would be asked again" in capsys.readouterr().out
    (Lake().root / "registry").rename(tmp_path / "registry-before")
    run(tmp_path, LIST, "--dry-run")
    assert asked == [] and not files("registry")
    assert "Would add 2 of 2" in capsys.readouterr().out


def test_the_form_reaches_the_list(asked, tmp_path, capsys):
    """The form's one field is the section the command looks for, and its label starts the workflow."""
    form = yaml.safe_load((ROOT / ".github/ISSUE_TEMPLATE/add-roasters.yml").read_text())
    [field] = form["body"]
    assert form["labels"] == ["roaster"] and field["type"] == "textarea"
    roaster_list.parse(field["attributes"]["placeholder"])
    issue = tmp_path / "issue.md"
    issue.write_text(f"### {field['attributes']['label']}\n\n{LIST.strip()}\n")
    cli.main(["add-roaster", "--file", str(issue)])
    assert asked == ["newroaster.example", "second.example"]
    assert "Added 2 of 2" in capsys.readouterr().out
