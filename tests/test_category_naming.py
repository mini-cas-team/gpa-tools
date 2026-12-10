"""Multi-word categories: typed and shown as words, stored as one id joined by _."""

import argparse
import json
from pathlib import Path

import pytest

from browser_view.app import create_app
from category_builder import definer
from category_builder.naming import RULE, category_arg, category_id, category_label
from conftest import FakeDefiner, common_json


# --- the two spellings -------------------------------------------------------------

@pytest.mark.parametrize("typed, cat", [
    ("STEM", "STEM"),
    ("stem", "STEM"),
    ("Business Administration", "BUSINESS_ADMINISTRATION"),
    ("  business   administration ", "BUSINESS_ADMINISTRATION"),
    ("Business_Administration", "BUSINESS_ADMINISTRATION"),  # a typed _ counts as a space
    ("Pre Med 2", "PRE_MED_2"),
    ("A" * 40, "A" * 40),
])
def test_a_typed_name_becomes_its_id(typed, cat):
    assert category_id(typed) == cat
    assert category_label(cat) == " ".join(typed.replace("_", " ").upper().split())
    assert category_id(category_label(cat)) == cat  # the two convert into each other


@pytest.mark.parametrize("typed", ["", "   ", "1ABC", "../x", "R&D", "PRE-MED", "A" * 41,
                                   "LONG " * 9, "é"])
def test_other_names_are_refused_with_the_rule(typed):
    with pytest.raises(ValueError, match="letters, digits and spaces"):
        category_id(typed)


def test_the_command_line_takes_a_quoted_multi_word_name():
    assert category_arg("Business Administration") == "BUSINESS_ADMINISTRATION"
    with pytest.raises(argparse.ArgumentTypeError, match=RULE.split(",")[0]):
        category_arg("R&D")


def test_category_builder_cli_runs_the_id(monkeypatch, tmp_path):
    import category_builder.__main__ as cli

    ran = []
    fake = type("Fake", (), {"load_config": staticmethod(lambda path: {"log": tmp_path}),
                             "run": staticmethod(lambda cfg, cat, limit=None: ran.append(cat))})
    monkeypatch.setattr(cli, "get", lambda name: fake)
    config = tmp_path / "config.yaml"
    config.write_text("work-folder: /w\n")
    assert cli.main(["--category", "Business Administration", "--config", str(config)]) in (0, None)
    assert ran == ["BUSINESS_ADMINISTRATION"]


# --- the AI reads words --------------------------------------------------------------

def test_the_definer_and_direct_scoring_read_the_words(monkeypatch):
    from jev_category.client import JevClient

    fake = FakeDefiner()
    monkeypatch.setitem(definer.PROVIDERS, "gemini", lambda cfg: fake)
    define = dict((name, fn) for name, _, fn in definer.steps(
        {"order": ["gemini"], "retries": 0}))["gemini"]
    assert define("BUSINESS_ADMINISTRATION") == "BUSINESS ADMINISTRATION means science."
    body = JevClient("https://t.test", "jev-test", "k").request_body(
        "BUSINESS_ADMINISTRATION", "Management.", [("ACCT 1", "Accounting")])
    assert body["state"]["category"] == "BUSINESS ADMINISTRATION"


# --- the pages ---------------------------------------------------------------------------

CAT = "BUSINESS_ADMINISTRATION"


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A built BUSINESS_ADMINISTRATION category (business_administration_gpa.csv) and a
    Gemini that drafts."""
    built, pdfs = tmp_path / "work" / "jev", tmp_path / "in" / "transcripts"
    built.mkdir(parents=True)
    pdfs.mkdir(parents=True)
    (pdfs / "ann.pdf").write_bytes(b"%PDF-1.4 ann")
    (built / "business_administration_gpa.csv").write_text(
        f"student,institution,program,{CAT}_GPA,all_courses_GPA,business_administration_courses,"
        "total_courses,business_administration_all_pct,file\n"
        "Ann Lee,TEST UNIVERSITY,Economics,3.7,3.5,4,10,40.0,ann.pdf\n")
    (built / "business_administration_courses.csv").write_text(
        "student,file,term,code,title,grade,credits,gpa_4,is_business_administration\n"
        "Ann Lee,ann.pdf,Fall 2024,ACCT 101,Accounting,A,3.0,4.0,yes\n")
    common_json(tmp_path / "work" / "transcripts", "ann", [("ACCT 101", "Accounting", "A", 3.0, 4.0)])
    config = tmp_path / "config.yaml"
    config.write_text(f"input-folder: {tmp_path / 'in'}\nwork-folder: {tmp_path / 'work'}\n"
                      "run_mode: dev\nactive-category-builder: jev\n")
    gemini = FakeDefiner()
    monkeypatch.setitem(definer.PROVIDERS, "gemini", lambda cfg: gemini)
    return create_app(config).test_client()


def test_add_takes_a_multi_word_name_and_stores_its_id(client):
    draft = client.post("/categories/draft", data={"name": " Business  Administration "}).get_json()
    assert (draft["name"], draft["definition"]) == (CAT, "BUSINESS ADMINISTRATION means science.")
    r = client.post("/categories", data={"name": "Business Administration", "ai": "gemini",
                                         "definition": draft["definition"]}).get_json()
    assert CAT in r["categories"]
    saved = json.loads((Path(client.get("/categories").get_json()["path"]) / f"{CAT}.json").read_text())
    assert saved["category"] == CAT
    bad = client.post("/categories/draft", data={"name": "R&D"})
    assert bad.status_code == 400 and "letters, digits and spaces" in bad.get_json()["error"]


def test_view_shows_the_words_and_reads_the_id_file(client):
    body = client.get("/transcripts/view", query_string={"category": "business administration"}).get_data(as_text=True)
    assert f'<option value="{CAT}" selected>BUSINESS ADMINISTRATION</option>' in body
    assert "<h2>BUSINESS ADMINISTRATION</h2>" in body
    assert ">BUSINESS ADMINISTRATION GPA</button>" in body and "Min BUSINESS ADMINISTRATION courses" in body
    assert "business_administration_gpa.csv" in body and "Ann Lee" in body
    detail = client.get("/transcripts/view/student", query_string={
        "builder": "jev", "category": CAT, "file": "ann.pdf"}).get_json()
    assert detail["courses"] and detail["gpa_capped"] == 3.7


def test_rank_titles_show_the_words(client):
    body = client.get("/view/rank", query_string={"category": CAT}).get_data(as_text=True)
    assert "BUSINESS ADMINISTRATION GPA" in body and "BUSINESS ADMINISTRATION CRS %" in body
    assert "BUSINESS ADMINISTRATION/ALL/%" in body
    assert f'<option value="{CAT}" selected>BUSINESS ADMINISTRATION</option>' in body
    assert "BUSINESS_ADMINISTRATION GPA" not in body
