import io
import threading
import time

import json
from pathlib import Path

import pytest

import browser_view.app as app_module
from browser_view.app import create_app
from category_builder import definer
from category_builder.common import RunError

from conftest import FakeCloud, FakeDefiner, common_json

GPA_HEADER = ("student,institution,program,STEM_GPA,all_courses_GPA,"
              "stem_courses,total_courses,stem_all_pct,file\n")


@pytest.fixture
def folders(tmp_path):
    """work-folder/jev with STEM results, <input-folder>/transcripts with ann.pdf, and config.yaml."""
    built, pdfs = tmp_path / "work" / "jev", tmp_path / "in" / "transcripts"
    built.mkdir(parents=True)
    pdfs.mkdir(parents=True)
    (pdfs / "ann.pdf").write_bytes(b"%PDF-1.4 ann")
    (built / "stem_gpa.csv").write_text(
        GPA_HEADER
        + "Ann Lee,TEST UNIVERSITY,Physics,3.9,3.5,5,10,50.0,ann.pdf\n"
        + "Bob Ray,TEST UNIVERSITY,History,,3.1,1,10,10.0,bob.pdf\n")
    (built / "stem_courses.csv").write_text(
        "student,file,term,code,title,grade,credits,gpa_4,is_stem\n"
        "Ann Lee,ann.pdf,Fall 2024,PHYS 101,Mechanics,A,4.0,4.0,yes\n"
        "Ann Lee,ann.pdf,Fall 2024,ENGL 101,Writing,B,3.0,3.0,no\n"
        "Bob Ray,bob.pdf,Fall 2024,HIST 101,Rome,A,3.0,4.0,no\n")
    config = tmp_path / "config.yaml"
    config.write_text(f"# my settings\ninput-folder: {tmp_path / 'in'}\nout-folder: {tmp_path / 'out'}\n"
                      f"work-folder: {tmp_path / 'work'}\nmin-category-courses: 3\n"
                      "category-definitions:\n  STEM: Science and maths.\n"
                      "log-folder: /nowhere  # keep me\nrun_mode: dev\n")
    return built, config


@pytest.fixture
def client(folders):
    return create_app(folders[1]).test_client()


def courses_for(client, name, category="STEM", builder="jev"):
    return client.get("/transcripts/view/student",
                      query_string={"builder": builder, "category": category, "file": name})


# --- pages ----------------------------------------------------------------------

def test_root_is_the_user_guide(client):
    body = client.get("/").get_data(as_text=True)
    assert body == client.get("/help").get_data(as_text=True)
    assert ">User Guide</a></h1>" in body and 'id="upload-form"' not in body
    nav = body[body.index('<nav class="side"'):body.index("</nav>")]
    assert nav.count('aria-current="page"') == 1 and 'aria-current="page">User Guide</a>' in nav


def test_left_bar_groups_pages_by_action(client):
    body = client.get("/transcripts/view").get_data(as_text=True)
    nav = body[body.index('<nav class="side"'):body.index("</nav>")]
    order = [nav.index(x) for x in ('aria-controls="nav-upload" data-group="upload" title="Show less">Upload<span class="caret" aria-hidden="true">▾</span></button>',
                                    'href="/summary" class="sub">Summary',
                                    '<span class="subgroup">Transcripts</span>',
                                    'href="/transcripts/ftp-upload" class="sub deep">PDF input',
                                    'href="/transcripts/category-build" class="sub deep">Category build',
                                    'href="/letters/ftp-upload" class="sub">Recommendations',
                                    'href="/profiles/upload" class="sub">Profiles',
                                    'aria-controls="nav-view" data-group="view" title="Show less">View<span class="caret" aria-hidden="true">▾</span></button>',
                                    'href="/view/rank" class="sub">Rank',
                                    'href="/transcripts/view" class="sub active" aria-current="page">Transcripts',
                                    'href="/letters/view" class="sub">Recommendations',
                                    'href="/profiles/view" class="sub">Profiles')]
    assert order == sorted(order)


def test_transcript_pages_share_the_transcripts_path(client):
    upload = client.get("/transcripts/ftp-upload").get_data(as_text=True)
    view = client.get("/transcripts/view").get_data(as_text=True)
    for body in (upload, view):
        assert 'href="/transcripts/view"' in body and 'href="/view"' not in body
        # no "Transcripts and Recommendation Letters" title bar on the pages
        assert "Transcripts and Recommendation Letters</a>" not in body and "<h1>" not in body
    assert 'href="/transcripts/ftp-upload" class="sub deep active" aria-current="page">PDF input' in upload
    assert 'action="/transcripts/view"' in view
    assert client.get("/view").status_code == 404


def test_pdf_input_page_has_only_the_upload_form(client, tmp_path):
    body = client.get("/transcripts/ftp-upload").get_data(as_text=True)
    assert 'id="upload-form"' in body and ">Input Transcript PDFs</h2>" in body
    assert str(tmp_path / "in" / "transcripts") in body
    assert "<legend>Output</legend>" not in body and 'class="split"' not in body
    assert 'id="category-heading"' not in body and "const DEV" not in body


def _pdf_state(body):
    line = body[body.index("const state = ") + len("const state = "):]
    return json.loads(line[:line.index(";\n")])


def test_pdf_input_page_names_the_folder_and_counts_it(client, tmp_path):
    body = client.get("/transcripts/ftp-upload").get_data(as_text=True)
    assert "Input student transcript PDFs into the application." in body
    assert f'Put the PDFs in the <code id="pdf-folder">{tmp_path / "in" / "transcripts"}</code>' in body
    assert 'Click <a href="#" id="convert" role="button">here</a> to input.' in body
    state = _pdf_state(body)
    assert (state["folder"], state["exists"]) == (str(tmp_path / "in" / "transcripts"), True)
    assert (state["pdfs"], state["converted"], state["pending"], state["error"]) == (1, 0, 1, None)
    inbox, work = tmp_path / "in" / "transcripts", tmp_path / "work" / "transcripts"
    work.mkdir(parents=True, exist_ok=True)
    for name in ("bob", "cy"):
        (inbox / f"{name}.pdf").write_bytes(b"%PDF")
    (work / "ann.common.json").write_text("{}")
    state = _pdf_state(client.get("/transcripts/ftp-upload").get_data(as_text=True))
    assert (state["pdfs"], state["converted"], state["pending"]) == (3, 1, 2)


def test_pdf_input_page_explains_a_missing_folder_setting(tmp_path):
    body = create_app(tmp_path / "absent.yaml").test_client().get("/transcripts/ftp-upload").get_data(as_text=True)
    assert "The folder is not set up." in body and _pdf_state(body)["error"]


def test_category_build_page_has_only_the_category_panel(client):
    body = client.get("/transcripts/category-build").get_data(as_text=True)
    assert ">Category Build</h2>" in body and 'id="upload-form"' not in body
    assert 'href="/transcripts/category-build" class="sub deep active" aria-current="page">Category build' in body
    order = [body.index(x) for x in ('id="category-select"', 'id="category-update"',
                                     'id="category-add"')]
    assert order == sorted(order)


def test_transcripts_leads_to_the_pdf_input_page(client):
    r = client.get("/transcripts")
    assert r.status_code == 302 and r.headers["Location"].endswith("/transcripts/ftp-upload")
    assert client.get("/transcripts/other").status_code == 404


def test_every_page_links_the_user_guide_above_upload_in_the_left_bar(client):
    for page in ("/", "/transcripts/ftp-upload", "/transcripts/view", "/view/rank", "/summary"):
        body = client.get(page).get_data(as_text=True)
        nav = body[body.index('<nav class="side"'):body.index("</nav>")]
        assert nav.index('href="/help"') < nav.index('data-group="upload"')
    guide = client.get("/help").get_data(as_text=True)
    assert '<a href="/help" class="item help-link active"' in guide
    assert "<h1>" in guide and ">User Guide</a></h1>" in guide
    for section in ('id="purpose"', 'id="input"', 'id="category"', 'id="classify"', 'id="view"'):
        assert section in guide
    for link in ('href="/transcripts/ftp-upload"', 'href="/transcripts/category-build"',
                 'href="/transcripts/view"', 'href="/view/rank"'):
        assert link in guide
    article = guide[guide.index('<article class="guide">'):guide.index("</article>")]
    assert "Recommendation" not in article and "Profile" not in article  # transcripts only


def test_favicon_is_empty(client):
    assert client.get("/favicon.ico").status_code == 204


def test_a_missing_config_still_serves_pages(tmp_path):
    client = create_app(tmp_path / "absent.yaml").test_client()
    assert client.get("/").status_code == 200
    assert client.get("/transcripts/ftp-upload").status_code == 200
    assert client.get("/transcripts/category-build").status_code == 200
    assert client.get("/transcripts/view").status_code == 200


# --- view -----------------------------------------------------------------------

def test_view_shows_every_student_with_a_min_courses_filter(client, folders):
    built, _ = folders
    body = client.get("/transcripts/view").get_data(as_text=True)  # the active builder is the default
    assert f"{built}/stem_gpa.csv" in body
    assert 'data-file="ann.pdf"' in body and "3.900" in body
    # No ranking server-side: Bob is listed; the filter (default from config) hides him.
    assert 'data-file="bob.pdf"' in body and 'data-courses="1"' in body
    assert 'id="min-courses"' in body and 'value="3"' in body
    # No Builder dropdown; the form carries the active builder.
    assert 'id="builder"' not in body and "Builder</label>" not in body
    assert '<input type="hidden" name="builder" value="jev">' in body
    assert "Held back" not in body


def test_view_rows_highlight_and_the_student_link_opens_the_dialog(client, folders):
    body = client.get("/transcripts/view").get_data(as_text=True)
    rows = body.split("<tbody>")[1].split("</tbody>")[0]
    # As on Recommendations → View: the name is the link; the row itself is not a button
    assert '<td><a href="#" class="student-link" data-file="ann.pdf">' in rows
    assert 'class="student"' not in rows and "tabindex" not in rows
    assert 'id="row-tip"' not in body
    assert 'row.classList.add("selected")' in body and 'closest("a.student-link")' in body
    letters = client.get("/letters/view").get_data(as_text=True)
    assert 'row.classList.add("selected")' in letters


def test_view_has_no_recommend_letter_column(client, tmp_path):
    from letter_builder import rank_letters

    letters, ranked = tmp_path / "in" / "letters", tmp_path / "work" / "letters"
    letters.mkdir(parents=True)
    ranked.mkdir(parents=True)
    (letters / "ann_letter1.pdf").write_bytes(b"%PDF")
    rank_letters.write_ranks(ranked / "letter_ranks.csv", [("ann_letter1.txt", "excellent", 0.9)])
    body = client.get("/transcripts/view").get_data(as_text=True)
    table = body[body.index('<table id="ranking">'):body.index("</table>")]
    assert "Recommend letter" not in table  # (the student dialog still gives it)
    ann = body.split('data-file="ann.pdf"')[1].split("</tr>")[0]
    assert ann.count("<td") == 7  # Student, Institution, Program, GPA, All, courses, Total, %

def test_view_picks_the_requested_category(client, folders):
    built, _ = folders
    (built / "law_gpa.csv").write_text(
        GPA_HEADER.replace("STEM", "LAW").replace("stem", "law")
        + "Cy Doe,TEST UNIVERSITY,Law,3.2,3.0,4,8,50.0,cy.pdf\n")
    body = client.get("/transcripts/view", query_string={"category": "law"}).get_data(as_text=True)
    assert 'data-file="cy.pdf"' in body and 'data-file="ann.pdf"' not in body


def test_view_explains_missing_results_and_unknown_builders(client, folders):
    built, _ = folders
    for path in built.iterdir():
        path.unlink()
    assert "has no results" in client.get("/transcripts/view").get_data(as_text=True)
    assert "unknown category builder" in client.get(
        "/transcripts/view", query_string={"builder": "nope"}).get_data(as_text=True)


def test_view_never_reads_out_folder(client, folders, tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "law_gpa.csv").write_text(GPA_HEADER.replace("STEM", "LAW"))
    assert "LAW" not in client.get("/transcripts/view").get_data(as_text=True)


def test_courses_come_from_the_courses_csv(client, folders):
    data = courses_for(client, "ann.pdf").get_json()
    assert data["student"] == "Ann Lee" and data["gpa_capped"] == 3.9
    assert [(c["code"], c["in_category"], c["credits"]) for c in data["courses"]] == [
        ("PHYS 101", True, 4.0), ("ENGL 101", False, 3.0)]
    assert client.get(data["pdf_url"]).data == b"%PDF-1.4 ann"


def test_student_detail_lists_the_students_letters_with_post_ranks(client, tmp_path, folders):
    from letter_builder import rank_letters

    letters, ranked = tmp_path / "in" / "letters", tmp_path / "work" / "letters"
    letters.mkdir(parents=True)
    ranked.mkdir(parents=True)
    for name in ("ann_letter1.pdf", "ann_letter2.pdf", "bob_letter1.pdf"):
        (letters / name).write_bytes(b"%PDF")
    rank_letters.write_ranks(ranked / "letter_ranks.csv", [("ann_letter1.txt", "excellent", 0.5),
                                                            ("ann_letter2.txt", "good", 0.9)])
    data = courses_for(client, "ann.pdf").get_json()
    assert data["letter_rank"] == 80  # excellent at 0.5 is post-ranked good: all good
    assert [{k: l[k] for k in ("file", "rank", "pdf_url")} for l in data["letters"]] == [
        {"file": "ann_letter1.pdf", "rank": "good", "pdf_url": "/letters/pdf?file=ann_letter1.pdf"},
        {"file": "ann_letter2.pdf", "rank": "good", "pdf_url": "/letters/pdf?file=ann_letter2.pdf"}]
    assert client.get(data["letters"][0]["pdf_url"]).status_code == 200
    bob = courses_for(client, "bob.pdf").get_json()
    assert [{k: l[k] for k in ("file", "rank", "pdf_url")} for l in bob["letters"]] == [{"file": "bob_letter1.pdf", "rank": None,
                               "pdf_url": "/letters/pdf?file=bob_letter1.pdf"}]
    assert bob["letter_rank"] is None


def test_a_student_without_a_pdf_still_has_courses(client, folders):
    data = courses_for(client, "bob.pdf").get_json()
    assert data["gpa_capped"] is None and data["category_courses"] == 1
    assert [c["code"] for c in data["courses"]] == ["HIST 101"]
    assert data["pdf_url"] is None


def test_courses_need_the_courses_csv(client, folders):
    built, _ = folders
    (built / "stem_courses.csv").unlink()
    r = courses_for(client, "ann.pdf")
    assert r.status_code == 404 and "no course list" in r.get_json()["error"]


def test_pdf_is_served_from_the_input_folder_only(client, folders, tmp_path):
    r = client.get("/transcripts/view/pdf", query_string={"file": "ann.pdf"})
    assert r.data == b"%PDF-1.4 ann" and r.mimetype == "application/pdf"
    (tmp_path / "work" / "transcripts").mkdir(parents=True)
    (tmp_path / "work" / "transcripts" / "cy.pdf").write_bytes(b"%PDF")  # not input
    assert client.get("/transcripts/view/pdf", query_string={"file": "cy.pdf"}).status_code == 404


def test_view_rejects_paths_unknown_students_categories_and_builders(client, folders):
    for name in ("../config.yaml", "nobody.pdf", ""):
        assert courses_for(client, name).status_code == 404
    assert courses_for(client, "ann.pdf", category="LAW").status_code == 404
    assert courses_for(client, "ann.pdf", builder="nope").status_code == 404
    assert client.get("/transcripts/view/pdf", query_string={"file": "../config.yaml"}).status_code == 404


# --- upload ---------------------------------------------------------------------

@pytest.fixture
def fake_convert(monkeypatch):
    """Stand-in for pdftotext + txt2common: records calls, writes the two files."""
    calls = []

    def convert(pdf, work):
        calls.append(pdf.name)
        if b"scanned" in pdf.read_bytes():
            raise ValueError("no text layer")
        (work / f"{pdf.stem}.txt").write_text("text")
        (work / f"{pdf.stem}.common.json").write_text("{}")
        return {"warnings": ["odd label"] if pdf.stem == "odd" else []}

    monkeypatch.setattr(app_module, "pdf_to_common_json", convert)
    return calls


def upload(client, files):
    return client.post("/upload", data={"pdfs": [(io.BytesIO(b), n) for n, b in files]},
                       content_type="multipart/form-data")


def test_upload_saves_uploads_as_input_and_converts_them_into_work_folder(client, fake_convert, tmp_path):
    data = upload(client, [("a.pdf", b"%PDF a"), ("odd.pdf", b"%PDF odd"),
                           ("s.pdf", b"%PDF scanned")]).get_json()
    assert data["ok"] and data["source"] == "3 uploaded file(s)" and data["pdf_count"] == 3
    assert data["converted"] == [{"file": "a.pdf", "warnings": []},
                                 {"file": "odd.pdf", "warnings": ["odd label"]}]
    assert data["failures"] == [{"file": "s.pdf", "error": "no text layer"}]
    work = tmp_path / "work" / "transcripts"
    assert (work / "a.common.json").is_file() and not (work / "a.pdf").exists()
    assert (tmp_path / "in" / "transcripts" / "a.pdf").read_bytes() == b"%PDF a"  # kept for View


def test_upload_strips_client_paths(client, fake_convert, tmp_path):
    assert upload(client, [("../../evil.pdf", b"%PDF")]).get_json()["ok"]
    assert fake_convert == ["evil.pdf"] and (tmp_path / "in" / "transcripts" / "evil.pdf").is_file()


def test_upload_without_files_converts_the_input_folder(client, fake_convert, tmp_path):
    data = client.post("/upload", data={}, content_type="multipart/form-data").get_json()
    assert data["ok"] and fake_convert == ["ann.pdf"] and data["source"] == str(tmp_path / "in" / "transcripts")
    assert data["work_folder"] == str(tmp_path / "work" / "transcripts")


def test_upload_rejects_non_pdfs(client, fake_convert):
    r = upload(client, [("notes.txt", b"x")])
    assert r.status_code == 400 and "not a PDF" in r.get_json()["error"]
    assert fake_convert == []


def test_upload_reports_when_nothing_converted(client, fake_convert):
    data = upload(client, [("s.pdf", b"scanned")]).get_json()
    assert not data["ok"] and data["error"] == "no PDF could be converted"


def test_upload_needs_a_work_folder(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("input-folder: /x\n")
    r = create_app(config).test_client().post("/upload", data={})
    assert r.status_code == 400 and "work-folder" in r.get_json()["error"]


# --- categories -----------------------------------------------------------------

@pytest.fixture
def fake_gemini(monkeypatch):
    """Gemini drafts; ChatGPT still fails (no browser in tests)."""
    gemini = FakeDefiner()
    monkeypatch.setitem(definer.PROVIDERS, "gemini", lambda c: gemini)
    return gemini


def test_categories_list_the_definitions_repo(client, folders):
    """config.yaml's old category-definitions section is moved into the repo folder."""
    data = client.get("/categories").get_json()
    repo = Path(data["path"])
    assert data == {"categories": {"STEM": "Science and maths."}, "names": ["STEM"],
                    "path": str(repo), "sources": {"STEM": "local"}, "ai": {"STEM": None},
                    "n": None, "cloud": False, "warning": None,
                    "connection": {"state": "off", "detail": "", "email": "", "label": "", "n": None},
                    "builders": ["jev"], "active_builder": "jev",
                    "definer": ["chatgpt (window)", "gemini (window)"],
                    "mode": "dev"}
    assert (repo / "STEM.json").exists()
    text = folders[1].read_text()
    assert "category-definitions" not in text and f"definitions-folder: {repo}" in text
    (repo / "ZOO.json").write_text('{"category": "ZOO", "definition": "Animals.", "origin": "local"}')
    assert client.get("/categories").get_json()["names"] == ["STEM", "ZOO"]


def test_draft_falls_back_to_the_next_site_without_saving(client, fake_gemini, folders):
    data = client.post("/categories/draft", data={"name": " business "}).get_json()
    assert (data["name"], data["definition"], data["source"]) == (
        "BUSINESS", "BUSINESS means science.", "gemini")
    # chatgpt (no browser in tests) fails twice: one try plus one retry
    assert [(a["step"], a["attempt"], a["error"] is None) for a in data["attempts"]] == [
        ("chatgpt", 1, False), ("chatgpt", 2, False), ("gemini", 1, True)]
    assert "no browser in tests" in data["attempts"][0]["error"]
    assert "BUSINESS" not in folders[1].read_text()


def test_draft_reports_every_failed_try(client):
    r = client.post("/categories/draft", data={"name": "LAW"})
    data = r.get_json()
    assert r.status_code == 502 and "every step failed" in data["error"]
    assert [a["step"] for a in data["attempts"]] == ["chatgpt", "chatgpt", "gemini", "gemini"]
    assert "no browser in tests" in data["attempts"][-1]["error"]


def test_draft_rejects_an_unknown_definer_mode(client, folders):
    config = folders[1]
    config.write_text(config.read_text() + "category-definer:\n  mode: nope\n")
    r = client.post("/categories/draft", data={"name": "LAW"})
    assert r.status_code == 400 and "nope" in r.get_json()["error"]
    assert client.get("/categories").get_json()["definer"] == []


def test_add_saves_an_ai_draft_and_leaves_config_alone(client, folders):
    config = folders[1]
    before = client.get("/categories").get_json()  # the first read moves the old section
    text = config.read_text()
    typed = client.post("/categories", data={"name": "business", "definition": "My words."})
    assert typed.status_code == 400 and "an AI's draft" in typed.get_json()["error"]
    r = client.post("/categories", data={"name": "business", "ai": "gemini",
                                         "definition": "  Drafted: management, finance.  "})
    body = r.get_json()
    assert body["categories"] == {"STEM": "Science and maths.",
                                  "BUSINESS": "Drafted: management, finance."}
    assert (body["source"], body["created"]) == ("local", True)  # no cloud in this config
    assert config.read_text() == text
    assert text.startswith("# my settings\ninput-folder:")
    assert "log-folder: /nowhere  # keep me" in text
    saved = json.loads((Path(before["path"]) / "BUSINESS.json").read_text())
    assert (saved["definition"], saved["ai"]) == ("Drafted: management, finance.", "gemini")


def test_confirm_needs_an_existing_category(client, folders):
    r = client.post("/categories/private", data={"name": "stem", "definition": "Edited."})
    assert r.get_json()["categories"] == {"STEM": "Edited."}
    r = client.post("/categories/private", data={"name": "LAW", "definition": "Law."})
    repo = Path(client.get("/categories").get_json()["path"])
    assert r.status_code == 404 and not (repo / "LAW.json").exists()
    r = client.post("/categories/private/reset", data={"name": "STEM"})
    assert r.status_code == 400 and "needs the cloud" in r.get_json()["error"]


@pytest.mark.parametrize("path, form, status", [
    ("/categories/draft", {"name": "../x"}, 400),
    ("/categories/draft", {"name": "1ABC"}, 400),
    ("/categories/draft", {"name": "A" * 41}, 400),
    ("/categories/draft", {"name": "stem"}, 200),  # defined: the existing text, no draft
    ("/categories", {"name": "STEM", "definition": "again", "ai": "gemini"}, 409),
    ("/categories", {"name": "LAW", "definition": " ", "ai": "gemini"}, 400),
    ("/categories/private", {"name": "STEM", "definition": " "}, 400),
])
def test_bad_category_requests_never_reach_the_definer(client, fake_gemini, path, form, status):
    assert client.post(path, data=form).status_code == status
    assert fake_gemini.defined == []


@pytest.fixture
def prod(folders, monkeypatch):
    """run_mode prod in jev cloud mode, signed in, with a cloud that shares STEM and LAW."""
    from category_builder import definitions as defs_module

    config = folders[1]
    config.write_text(config.read_text().replace("run_mode: dev", "run_mode: prod")
                      + "category-builder:\n  jev:\n    mode: cloud\n    cloud-url: https://c.test\n")
    cloud = FakeCloud({"STEM": "Science and maths.", "LAW": "Law and legal studies."})
    monkeypatch.setattr(defs_module, "cloud_for", lambda raw: cloud)
    monkeypatch.setenv("GPA_TOOLS_CLOUD_TOKEN", "gpak_test")  # signed in
    return cloud


def test_prod_follows_the_account_s_definitions_on_the_server(client, prod, folders):
    data = client.get("/categories").get_json()  # the first action connects and downloads
    assert (data["mode"], data["cloud"]) == ("prod", True)
    assert data["connection"]["state"] == "connected" and prod.calls[0] == "connect"
    assert set(data["names"]) == {"STEM", "LAW"}
    assert (data["sources"]["STEM"], data["ai"]["STEM"], data["n"]) == \
        ("shared", "gemini", {"limit": 3, "used": 0, "left": 3})
    # this config.yaml's old STEM went to the server as an Add (the server's text won)
    prod.shared["MATH"] = "Mathematics."  # added by another account later: the next visit has it
    prod.rev += 1
    data = client.get("/categories").get_json()
    assert data["categories"]["MATH"] == "Mathematics."


def test_prod_add_drafts_with_an_ai_and_the_server_s_text_wins(client, prod, fake_gemini):
    draft = client.post("/categories/draft", data={"name": "law"}).get_json()
    assert (draft["existing"], draft["definition"]) == (True, "Law and legal studies.")
    draft = client.post("/categories/draft", data={"name": "dance"}).get_json()
    assert (draft["existing"], draft["source"], draft["definition"]) == (False, "gemini", "DANCE means science.")
    saved = client.post("/categories", data={"name": "DANCE", "definition": draft["definition"],
                                             "ai": "gemini"}).get_json()
    assert (saved["created"], saved["source"]) == (True, "shared") and prod.created == ["DANCE"]
    assert saved["n"] == {"limit": 3, "used": 1, "left": 2}  # a new category uses one N
    prod.shared["ART"] = "Their art."  # another account added ART while this one drafted
    saved = client.post("/categories", data={"name": "ART", "definition": "Mine.", "ai": "gemini"}).get_json()
    assert (saved["created"], saved["definition"], saved["n"]["used"]) == (False, "Their art.", 1)  # free


def test_prod_adds_and_updates_share_one_limit(client, prod, fake_gemini):
    """3 by default: here two Adds and one Update; then neither, and no AI is asked."""
    client.get("/categories")
    for name in ("DANCE", "ART"):
        draft = client.post("/categories/draft", data={"name": name}).get_json()
        assert client.post("/categories", data={"name": name, "definition": draft["definition"],
                                                "ai": "gemini"}).get_json()["created"]
    r = client.post("/categories/private", data={"name": "STEM", "definition": "Mine."}).get_json()
    assert r["n"] == {"limit": 3, "used": 3, "left": 0}
    asked = list(fake_gemini.defined)
    r = client.post("/categories/draft", data={"name": "MUSIC"})
    assert r.status_code == 429 and "no Add or Update left" in r.get_json()["error"]
    assert fake_gemini.defined == asked  # refused before a minute of drafting
    r = client.post("/categories/private", data={"name": "LAW", "definition": "Only law."})
    assert r.status_code == 429
    r = client.post("/categories/draft", data={"name": "LAW"}).get_json()  # one that exists: free
    assert r["existing"] is True
    assert client.get("/categories").get_json()["n"]["left"] == 0


def test_prod_update_confirm_reset_and_the_limit(client, prod):
    prod.n_limit = 1
    client.get("/categories")
    r = client.post("/categories/private", data={"name": "STEM", "definition": "Science, maths, medicine."})
    body = r.get_json()
    assert (r.status_code, body["source"], body["n"]["left"]) == (200, "private", 0)
    data = client.get("/categories").get_json()
    assert (data["categories"]["STEM"], data["sources"]["STEM"], data["n"]["left"]) == \
        ("Science, maths, medicine.", "private", 0)
    over = client.post("/categories/private", data={"name": "LAW", "definition": "Only law."})
    assert over.status_code == 429 and "no Add or Update left" in over.get_json()["error"]
    # changed on another computer of the account since this page showed it
    prod.n_limit = None
    prod.private["STEM"] = "The other computer's."
    r = client.post("/categories/private", data={"name": "STEM", "definition": "Mine again."})
    assert r.status_code == 409 and r.get_json()["definition"] == "The other computer's."
    assert client.post("/categories/private", data={"name": "STEM", "definition": "Mine again."}).status_code == 200
    r = client.post("/categories/private/reset", data={"name": "STEM"}).get_json()
    assert (r["source"], r["definition"]) == ("shared", "Science and maths.")


def test_prod_another_computer_has_the_account(client, prod, folders):
    prod.in_use = True
    data = client.get("/categories").get_json()
    assert data["connection"]["state"] == "busy" and "in use on pc2" in data["connection"]["detail"]
    page = client.get("/transcripts/ftp-upload").get_data(as_text=True)
    assert "in use on pc2" in page  # the side bar says so
    r = client.post("/categories/private", data={"name": "STEM", "definition": "Mine."})
    assert r.status_code == 423 and "in use on pc2" in r.get_json()["error"]
    prod.in_use = None
    # the next action, RETRY seconds later, connects again
    client.application.cloud_session.last_try = 0
    assert client.get("/categories").get_json()["connection"]["state"] == "connected"


def test_the_connection_goes_idle_and_reconnects_on_the_next_action(client, prod, monkeypatch):
    from browser_view import cloud_session

    client.get("/categories")
    session = client.application.cloud_session
    assert session.snapshot()["state"] == "connected"
    connects = prod.calls.count("connect")
    client.get("/runs/status")  # a page's own poll is not an action
    assert prod.calls.count("connect") == connects
    session.last_activity -= cloud_session.IDLE + 1
    assert session.snapshot()["state"] == "idle"
    client.get("/transcripts/ftp-upload")
    assert session.snapshot()["state"] == "connected" and prod.calls.count("connect") == connects + 1
    session.disconnect()
    assert prod.calls[-1] == "disconnect" and session.snapshot()["state"] == "idle"


def test_the_category_page_is_the_same_in_both_modes_but_prod_hides_the_developer_parts(client, prod):
    body = client.get("/transcripts/category-build").get_data(as_text=True)
    assert '<label for="builder-select">' not in body and 'id="category-path"' not in body
    assert "const DEV = false" in body
    for button in (">Go</button>", ">Update</button>", ">Add</button>", ">Confirm</button>",
                   ">Reset</button>", ">Cancel</button>"):
        assert button in body


def test_dev_page_shows_everything(client):
    body = client.get("/transcripts/category-build").get_data(as_text=True)
    assert '<label for="builder-select">' in body and 'id="category-path"' in body
    assert "const DEV = true" in body and ">Update</button>" in body and ">Add</button>" in body


# --- runs -----------------------------------------------------------------------

def test_estimate_counts_distinct_unanswered_courses(client, tmp_path):
    common_json(tmp_path / "work" / "transcripts", "ann", [("MATH 1", "Calc", "A", 3, 4.0), ("ENGL 1", "Essay", "A", 3, 4.0)])
    common_json(tmp_path / "work" / "transcripts", "bob", [("MATH 1", "Calc", "A", 3, 4.0), ("PHYS 1", "Mech", "A", 3, 4.0)])
    data = client.get("/runs/estimate", query_string={"category": "stem"}).get_json()
    assert data["category"] == "STEM"
    assert (data["students"], data["courses"], data["pending"]) == (2, 3, 3)
    assert data["seconds"] == round(3 * data["seconds_per_answer"])


def test_estimate_errors(client):
    assert client.get("/runs/estimate", query_string={"category": "LAW"}).status_code == 404
    r = client.get("/runs/estimate", query_string={"category": "STEM"})  # no transcripts yet
    assert r.status_code == 400 and "common.json" in r.get_json()["error"]


def wait_for_job(client):
    for _ in range(100):
        state = client.get("/runs/status").get_json()
        if state["status"] != "running":
            return state
        time.sleep(0.05)
    raise AssertionError("run did not finish")


@pytest.fixture
def jev_builder():
    import jev_category.builder

    return jev_category.builder


def test_run_goes_in_the_background_then_publishes(client, monkeypatch, folders, tmp_path,
                                                   jev_builder):
    built, _ = folders
    seen = []

    def fake_run(cfg, category, progress=None):
        seen.append((cfg["folder"], category))
        progress(1, 2)
        progress(2, 2)
        return built / "stem_gpa.csv"

    monkeypatch.setattr(jev_builder, "run", fake_run)
    assert client.get("/runs/status").get_json() == {"status": "idle"}
    assert client.post("/runs", data={"category": "LAW"}).status_code == 404
    assert client.post("/runs", data={"category": "stem", "builder": "nope"}).status_code == 400
    assert client.post("/runs", data={"category": "stem", "builder": "jev"}).get_json()["status"] \
        in ("running", "done")
    state = wait_for_job(client)
    assert seen == [(built, "STEM")]
    assert state["status"] == "done" and state["done"] == 2 and state["total"] == 2
    assert state["builder"] == "jev" and state["folder"] == str(built) and "elapsed" in state
    published = tmp_path / "out" / "stem_gpa.csv"
    assert state["published"] == str(published)
    assert published.read_text() == (built / "stem_gpa.csv").read_text()


def test_a_failed_run_reports_its_error_and_publishes_nothing(client, monkeypatch, tmp_path,
                                                              jev_builder):
    def fake_run(cfg, category, progress=None):
        raise RunError("Cannot reach the gpa-tools cloud")

    monkeypatch.setattr(jev_builder, "run", fake_run)
    client.post("/runs", data={"category": "STEM"})
    state = wait_for_job(client)
    assert state == {**state, "status": "error", "error": "Cannot reach the gpa-tools cloud"}
    assert not (tmp_path / "out").exists()


def test_only_one_run_at_a_time(client, monkeypatch, folders, jev_builder):
    release = threading.Event()

    def slow_run(cfg, category, progress=None):
        release.wait(5)
        return folders[0] / "stem_gpa.csv"

    monkeypatch.setattr(jev_builder, "run", slow_run)
    assert client.post("/runs", data={"category": "STEM"}).status_code == 200
    r = client.post("/runs", data={"category": "STEM"})
    assert r.status_code == 409 and r.get_json()["status"] == "running"
    release.set()
    assert wait_for_job(client)["status"] == "done"


# --- prod works with transcripts only -------------------------------------------

def _nav(body):
    return body[body.index('<nav class="side"'):body.index("</nav>")]


@pytest.fixture
def all_data(folders):
    """Transcripts, letters and profiles for Ann, and a letter and a profile of others."""
    tmp = folders[1].parent
    common_json(tmp / "work" / "transcripts", "ann", [("PHYS 101", "Mechanics", "A", 4, 4.0)])
    (tmp / "in" / "letters").mkdir(parents=True)
    (tmp / "work" / "personal").mkdir(parents=True)
    for key in ("ann", "lettered_only"):
        (tmp / "in" / "letters" / f"{key}_letter1.pdf").write_bytes(b"%PDF-1.4")
    for key, name in (("ann", "Ann Lee"), ("pat", "Profiled Only")):
        (tmp / "work" / "personal" / f"{key}.json").write_text(json.dumps({"name": name}))
    return tmp


OTHER_PAGES = ("/letters/ftp-upload", "/letters/view", "/profiles/upload", "/profiles/view")


def test_prod_shows_only_transcripts_whatever_data_there_is(client, prod, all_data):
    body = client.get("/view/rank").get_data(as_text=True)
    nav = _nav(body)
    assert 'href="/transcripts/view"' in nav and 'href="/transcripts/ftp-upload"' in nav
    assert "Recommendations" not in nav and "Profiles" not in nav
    config = body[body.index('class="rank-config"'):body.index("</table>", body.index('class="rank-config"'))]
    rows = config.split("<tr")[2:]  # after the header row
    assert [("hidden" in r.split(">")[0]) for r in rows] == [False, True, True]
    head = body[body.index("<thead"):body.index("</thead>")]
    assert "Transcript" in head and "Recommend Letter" not in head and "Profile" not in head
    assert 'id="recommendation-dialog"' in body and 'id="profile-dialog"' in body  # the script finds them
    # a student known only from a letter or a profile is no row
    assert "Lettered Only" not in body and "Profiled Only" not in body


def test_prod_has_no_letters_or_profiles_routes(client, prod, all_data):
    for url in (*OTHER_PAGES, "/letters/status", "/letters/pdf?file=ann_letter1.pdf"):
        assert client.get(url).status_code == 404, url
    for url in ("/letters/upload", "/profiles/upload"):
        assert client.post(url).status_code == 404, url


def test_prod_summary_and_student_dialog_have_transcripts_only(client, prod, all_data):
    body = client.get("/summary").get_data(as_text=True)
    table = body[body.index('<table class="summary-counts"'):body.rindex("</table>")]
    assert "Transcript" in table and 'title="ann"' in table
    assert not any(w in table for w in ("<th scope=\"row\">Profiles", ">Profile</button>", "Recommendations",
                                        'title="pat"', 'title="lettered_only"'))
    data = courses_for(client, "ann.pdf").get_json()
    assert data["courses"] and not {"letters", "letter_rank", "profile"} & set(data)
    page = client.get("/transcripts/view").get_data(as_text=True)
    assert 'role="tablist" style="display: none"' in page


def test_a_config_without_run_mode_is_transcripts_only_too(client, folders, all_data):
    folders[1].write_text(folders[1].read_text().replace("run_mode: dev\n", ""))
    assert client.get("/letters/view").status_code == 404


def test_dev_has_every_component(client, folders, all_data):
    nav = _nav(client.get("/view/rank").get_data(as_text=True))
    for url in OTHER_PAGES:
        assert f'href="{url}"' in nav and client.get(url).status_code == 200, url
    data = courses_for(client, "ann.pdf").get_json()
    assert data["letters"] and data["profile"]
    assert 'role="tablist">' in client.get("/transcripts/view").get_data(as_text=True)


def test_prod_without_any_data_has_no_rank_columns_and_no_builder_message(client, prod, folders):
    for csv_file in folders[0].glob("*.csv"):
        csv_file.unlink()
    body = client.get("/view/rank").get_data(as_text=True)
    nav = _nav(body)
    assert 'href="/view/rank"' in nav
    assert not any(h in nav for h in ('href="/transcripts/view"', 'href="/letters/view"', 'href="/profiles/view"'))
    assert "so there is no Transcript column" not in body


def test_dev_shows_every_component_even_without_data(client, folders):
    nav = _nav(client.get("/view/rank").get_data(as_text=True))
    assert all(h in nav for h in ('href="/transcripts/view"', 'href="/letters/view"', 'href="/profiles/view"'))


# ---- Contact: feedback to the owner, the owner's messages ----------------------------------

def test_contact_sends_feedback_as_the_account_with_the_app_s_context(client, prod):
    page = client.get("/help").get_data(as_text=True)
    assert 'id="contact-open"' in page and 'id="contact-email"' not in page  # signed in: no email box
    nav = page[page.index('<nav class="side"'):page.index("</nav>")]
    assert nav.index('href="/view/rank"') < nav.index('id="contact-open"') < nav.index('class="cloud"')
    r = client.post("/contact", data={"kind": "idea", "text": "  Export to Excel.  "},
                    headers={"Referer": "http://127.0.0.1:5001/view/rank?x=1"})
    assert r.status_code == 200 and r.get_json()["sent"] is True
    sent = prod.feedbacks[-1]
    assert (sent["kind"], sent["text"]) == ("idea", "Export to Excel.")
    assert sent["context"]["page"] == "/view/rank" and sent["context"]["run_mode"] == "prod"
    assert set(sent["context"]) == {"version", "run_mode", "page", "os", "python"}
    assert client.post("/contact", data={"text": " "}).status_code == 400


def test_contact_works_while_another_computer_has_the_account(client, prod):
    prod.in_use = True
    assert client.post("/contact", data={"text": "Hello"}).status_code == 200
    assert client.get("/contact/status").status_code == 200


def test_contact_without_signing_in_needs_the_sender_s_email(client, prod, monkeypatch):
    import jev_category.client as jev_client

    monkeypatch.delenv("GPA_TOOLS_CLOUD_TOKEN")
    posted = []
    monkeypatch.setattr(jev_client, "send_feedback", lambda url, body, token=None: posted.append((url, body)) or {"id": "x"})
    assert 'id="contact-email"' in client.get("/help").get_data(as_text=True)
    r = client.post("/contact", data={"text": "Cannot sign up."})
    assert r.status_code == 400 and "email" in r.get_json()["error"]
    assert client.post("/contact", data={"text": "Cannot sign up.", "email": "g@h.org"}).status_code == 200
    assert posted[0][0] == "https://c.test" and posted[0][1]["email"] == "g@h.org"
    assert client.get("/contact/status").get_json() == {"messages": [], "unread": 0, "off": "signed-out"}


def test_contact_is_hidden_off_cloud_mode(client):
    assert 'id="contact-open"' not in client.get("/help").get_data(as_text=True)
    assert client.post("/contact", data={"text": "Hi"}).status_code == 400
    assert client.get("/contact/status").get_json()["off"] == "off"


def test_contact_messages_unread_then_read(client, prod):
    prod.inbox = [{"id": "m1", "title": "Release 2", "text": "Out now.", "at": "2026-12-11T00:00:00Z", "reply": False, "read": False}]
    data = client.get("/contact/status").get_json()
    assert (data["unread"], data["messages"][0]["title"]) == (1, "Release 2")
    assert "connect" not in prod.calls  # a page's poll is not an action: it does not take the account
    data = client.post("/contact/read/m1").get_json()
    assert data["unread"] == 0 and data["messages"][0]["read"] is True
    assert client.get("/contact/status").get_json()["unread"] == 0  # the cache has the read one
    assert client.post("/contact/read/nope").status_code == 404


def test_contact_status_fresh_skips_the_minute_cache(client, prod):
    assert client.get("/contact/status").get_json()["unread"] == 0
    prod.inbox = [{"id": "m2", "title": "", "text": "Thanks, done.", "at": "2026-12-22T00:00:00Z", "reply": True, "read": False}]
    assert client.get("/contact/status").get_json()["unread"] == 0  # a page's poll: still the cached answer
    assert client.get("/contact/status?fresh=1").get_json()["unread"] == 1  # opening Messages asks the server
    assert client.get("/contact/status").get_json()["unread"] == 1  # and the cache has it now


def test_contact_status_reports_an_unreachable_cloud(client, prod):
    prod.down = True
    r = client.get("/contact/status")
    assert r.status_code == 502 and "cannot reach" in r.get_json()["error"]
    assert r.get_json()["messages"] == []
