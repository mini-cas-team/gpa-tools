"""Flask app for running category builders and browsing their results.

    python3 -m browser_view          # http://127.0.0.1:5001

Upload > Transcripts converts uploaded PDFs (saved in <input-folder>/transcripts,
or every PDF already there) to <name>.txt and <name>.common.json (with per-course
GPA) in <work-folder>/transcripts -- the input every category builder reads.  A
Category Build panel beside it lists the account's definitions (this computer's copy,
refreshed from the cloud server): Add has an AI draft a new one (the shared text), Update ->
Confirm / Reset makes or drops the account's own text, and Go runs the selected builder on it
in the background; out_builder then publishes the result to out-folder.  In jev cloud mode
one computer of an account works at a time (cloud_session.py).  View reads
one builder's ``<cat>_gpa.csv`` from <work-folder>/<builder>/ and shows it as
a sortable table; clicking a student opens their course list (from
``<cat>_courses.csv``) beside the original PDF.

This is a localhost tool for one operator -- it binds to 127.0.0.1 and serves
files from the configured folders.  Do not expose it to a network.
"""

from __future__ import annotations

import csv
import ipaddress
import json
import logging
import re
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import yaml
from flask import Flask, abort, jsonify, redirect, render_template, request, send_file
from urllib.parse import urlsplit

import category_builder
import folders
from category_builder import definer
from category_builder.common import RunError, courses_csv_name
from category_builder.naming import category_id, category_label
from category_builder.definitions import Definitions, cloud_mode
from jev_core import JevError

from .cloud_session import CloudSession
from letter_builder import RANKS_CSV, letters_folder, letters_work_folder, rank_letters, students as letter_students
from letter_builder.students import student_key
import rank_ai
from out_builder import publish
from profile import display as profile_display, enrich, profile_load
from summary import groups as summary_groups, table as summary_table
from summary.names import components_with_data, name_keys
from summary.personal import (DEFAULT_SHOW as PROFILE_SHOW, DEFAULT_VALUES as PROFILE_VALUES, DESCRIPTION as PROFILE_DESCRIPTION,
                              ISO_DATE, Profile, profile_fields)
from summary.recommendation import (DESCRIPTION as LETTER_DESCRIPTION, FILTERS as LETTER_FILTERS, HINTS as LETTER_HINTS,
                                    SOURCES as LETTER_SOURCES, Recommendation,
                                    range_label as letter_range_label)
from summary.transcript import DEFAULT_CATEGORY, DEFAULT_SOURCE, FILTERS as TRANSCRIPT_FILTERS, SOURCES as TRANSCRIPT_SOURCES, Transcript, range_label, source_hint, source_label
from summary.transcript import SOURCE_HINTS as TRANSCRIPT_HINTS, description as transcript_description
from upload.convert import add_tool_folders, pdf_to_common_json

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MAX_UPLOAD_BYTES = 64 * 1024 * 1024  # a transcript is well under 1 MB
log = logging.getLogger("browser_view")


PROD_COMPONENTS = ("transcripts",)  # what the UI works with in prod run_mode; dev: all of them


def _load_config(config_path: Path) -> dict:
    """config.yaml, with its ``components`` cut to PROD_COMPONENTS unless run_mode is
    dev: every page then sees letters and profiles as turned off (folders.py), whatever
    data this computer has."""
    try:
        cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        # No usable config just means empty defaults; the folder box still works.
        cfg = {}
    if not _dev_mode(cfg):
        cfg["components"] = [c for c in folders.components(cfg) if c in PROD_COMPONENTS]
    return cfg


def _built_categories(folder: Path) -> dict[str, Path]:
    """{CATEGORY: <cat>_gpa.csv} for every category a builder wrote into ``folder``."""
    if not folder.is_dir():
        return {}
    found = {}
    for path in sorted(folder.glob("*_gpa.csv")):
        found[path.name[:-len("_gpa.csv")].upper()] = path
    return found


def _builder_folder(cfg: dict, raw_name: str | None) -> tuple[str, Path]:
    """(builder, its work folder); the active builder when none is asked for."""
    name = raw_name or category_builder.active(cfg)
    category_builder.get(name)  # UnknownBuilder for a name not in the registry
    return name, category_builder.folder(cfg, name)


def _num(raw: str | None, kind=float):
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return kind(float(raw))
    except ValueError:
        return None


def _student_row(row: dict, category: str) -> dict:
    """One <cat>_gpa.csv row, under the names the View template uses."""
    slug = category.lower()
    return {
        "student": row.get("student") or "",
        "institution": row.get("institution") or "",
        "program": row.get("program") or "",
        "gpa_capped": _num(row.get(f"{category}_GPA")),
        "overall_gpa_capped": _num(row.get("all_courses_GPA")),
        "category_courses": _num(row.get(f"{slug}_courses"), int),
        "total_courses": _num(row.get("total_courses"), int),
        "category_course_pct": _num(row.get(f"{slug}_all_pct")),
        "file": row.get("file") or "",
    }


def _read_students(path: Path, category: str) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as fh:
        return [_student_row(r, category) for r in csv.DictReader(fh)]


def _courses_from_csv(path: Path, category: str, name: str) -> list[dict]:
    flag = f"is_{category.lower()}"
    courses = []
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row.get("file") != name:
                continue
            courses.append({
                "term": row.get("term") or "",
                "code": row.get("code") or "",
                "title": row.get("title") or "",
                "grade": row.get("grade") or "",
                "credits": _num(row.get("credits")),
                "grade_points_4pt": _num(row.get("gpa_4")),
                "in_category": row.get(flag) == "yes",
                # Builders write only courses that count toward GPA.
                "counts_toward_gpa": True,
            })
    return courses


def _collect_pdfs(files, pdf_folder: Path, staging: Path) -> tuple[list[Path], str]:
    """Uploaded PDFs (saved into ``staging``), else every PDF in ``pdf_folder``."""
    uploads = [f for f in files.getlist("pdfs") if f and f.filename]
    if uploads:
        kept = []
        for upload in uploads:
            name = Path(upload.filename).name  # never trust a client path
            if not name.lower().endswith(".pdf"):
                raise ValueError(f"not a PDF: {name}")
            upload.save(staging / name)
            kept.append(staging / name)
        return sorted(kept), f"{len(kept)} uploaded file(s)"
    folder = pdf_folder
    found = sorted(p for p in folder.glob("*.pdf") if p.is_file())
    if not found:
        raise ValueError(f"no PDFs found in {folder}")
    return found, str(folder)


def _input_state(cfg: dict, component: str) -> dict:
    """What an Upload page's two steps show: <input-folder>/<component>, or the
    ``error`` that says why it is not configured."""
    try:
        folders.work_folder(cfg, component)
        return {"folder": str(folders.input_folder(cfg, component)), "error": None}
    except KeyError as exc:
        return {"folder": "", "error": str(exc).strip("'\"")}


def _pdf_state(cfg: dict) -> dict:
    """_input_state for transcripts, plus its PDFs and how many already have a
    ``.common.json`` in <work-folder>/transcripts."""
    state = _input_state(cfg, "transcripts")
    if state["error"]:
        return {**state, "exists": False, "pdfs": 0, "converted": 0, "pending": 0}
    inbox, work = folders.input_folder(cfg, "transcripts"), folders.work_folder(cfg, "transcripts")
    names = sorted(p.stem for p in inbox.glob("*.pdf") if p.is_file()) if inbox.is_dir() else []
    done = sum((work / f"{name}.common.json").is_file() for name in names)
    return {**state, "exists": inbox.is_dir(), "pdfs": len(names),
            "converted": done, "pending": len(names) - done}


def _category_param(raw: str | None) -> str:
    """A ?category= value as a category id; "" when it is not a valid name (the
    page then falls back to its default)."""
    try:
        return category_id(raw)
    except ValueError:
        return ""


def _find_pdf(name: str, cfg: dict) -> Path | None:
    """The original PDF behind a result, in <input-folder>/transcripts."""
    folder = folders.input_or_none(cfg, "transcripts")
    path = folder / name if folder else None
    return path if path and path.is_file() else None


def _bare_pdf_name(raw: str | None) -> str:
    """Only a bare ``*.pdf`` name is accepted, so lookups stay inside one folder."""
    name = Path(raw or "").name
    return name if name.lower().endswith(".pdf") else ""




class BackgroundJob:
    """One background run at a time, and the state the page polls while it runs."""

    def __init__(self):
        self.lock = threading.Lock()
        self.state: dict = {"status": "idle"}

    def snapshot(self) -> dict:
        with self.lock:
            state = dict(self.state)
        if state.get("started"):
            state["elapsed"] = round((state.get("finished") or time.time()) - state["started"])
        return state

    def _start(self, args: tuple, **state) -> bool:
        """Run ``self._run(*args)`` in a thread, unless a run is already going."""
        with self.lock:
            if self.state.get("status") == "running":
                return False
            self.state = {"status": "running", **state, "started": time.time()}
        threading.Thread(target=self._run, args=args, daemon=True).start()
        return True

    def _update(self, **changes) -> None:
        with self.lock:
            self.state.update(changes)

    def _finish(self, **changes) -> None:
        self._update(**changes, finished=time.time())


class CategoryJob(BackgroundJob):
    """The one background builder run the Upload tab can start, then its publish.

    One at a time across all builders, so two runs never write the same CSVs at once.
    """

    def start(self, raw: dict, builder: str, cfg: dict, category: str) -> bool:
        """Run ``builder`` (its load_config result is ``cfg``), then publish to out-folder."""
        return self._start((raw, builder, cfg, category), builder=builder, category=category,
                           done=0, total=None)

    def _progress(self, done: int, total: int) -> None:
        self._update(done=done, total=total)

    def _run(self, raw: dict, builder: str, cfg: dict, category: str) -> None:
        try:
            gpa_csv = category_builder.get(builder).run(cfg, category, progress=self._progress)
            published = publish(raw, builder, category)
        except Exception as exc:  # shown on the page; the thread must not die silently
            log.exception("%s run of %s failed", builder, category)
            self._finish(status="error", error=str(exc))
        else:
            log.info("%s run of %s done; published %s", builder, category, published)
            self._finish(status="done", folder=str(gpa_csv.parent), published=str(published))


class LetterJob(BackgroundJob):
    """The one background run that converts recommendation letters and ranks them.

    Each Jev call takes about a second, so a folder of letters takes minutes;
    the Recommendations Upload page polls /letters/status meanwhile.  The ranks are merged
    into <work-folder>/letters/letter_ranks.csv when the run ends.
    """

    def start(self, client, pdfs: list[Path], work: Path, skipped: list[str]) -> bool:
        """Convert ``pdfs`` to <work>/<name>.txt, rank them into <work>/letter_ranks.csv."""
        return self._start((client, pdfs, work), done=0, total=len(pdfs), skipped=skipped)

    def _step(self) -> None:
        with self.lock:
            self.state["done"] += 1

    def _run(self, client, pdfs: list[Path], work: Path) -> None:
        ranks_csv = work / RANKS_CSV
        try:
            ranks, failures = rank_letters.rank_pdfs(client, pdfs, work, progress=self._step)
            if ranks:
                rank_letters.merge_ranks(ranks_csv, ranks)
        except Exception as exc:  # shown on the page; the thread must not die silently
            log.exception("letter ranking failed")
            self._finish(status="error", error=str(exc), failures=[])
            return
        for failure in failures:
            log.error("letter %s: %s", failure["file"], failure["error"])
        log.info("letters: ranked %d of %d into %s", len(ranks), len(pdfs), ranks_csv)
        self._finish(status="done" if ranks else "error", ranked=len(ranks), failures=failures,
                     error=None if ranks else "no letter could be ranked")


def _student_name(file: str) -> str:
    """adam_flores.pdf -> Adam Flores."""
    return Path(file).stem.replace("_", " ").title()


def _transcript_names(cfg: dict) -> list[str]:
    """Every transcript PDF's name in <input-folder>/transcripts (as _find_pdf looks)."""
    folder = folders.input_or_none(cfg, "transcripts")
    return sorted(p.name for p in folder.glob("*.pdf")) if folder else []


def _letter_records(cfg: dict, transcripts: list[str]) -> tuple[list[dict], str | None]:
    """(student_info records for ``transcripts`` and every letter in <input-folder>/letters,
    ranked from <work-folder>/letters; an error message when the letters could not be read)."""
    folder = folders.input_or_none(cfg, "letters")
    try:
        return letter_students.folder_info(letters_folder(cfg), letters_work_folder(cfg), transcripts), None
    except (OSError, ValueError, KeyError, csv.Error) as exc:
        log.error("letters from %s: %s", folder, exc)
        return letter_students.student_info(transcripts, []), f"could not read the letters in {folder}: {exc}"


def _letter_students(cfg: dict, names: dict[str, str]) -> tuple[list[dict], str | None]:
    """Recommendations → View rows, one per student with letters, and any read error.

    ``names`` maps a transcript file to the student's name from category results;
    a student not in it is named after their file."""
    records, error = _letter_records(cfg, _transcript_names(cfg))
    return [{"student": names.get(r["transcript"]) or _student_name(r["student"]),
             "file": r["transcript"] or f"{r['student']}.pdf",
             "has_transcript": r["transcript"] is not None,
             "letters": len(r["letters"]), "group_rank": r["group_rank"]}
            for r in records if r["letters"]], error


def _dev_mode(cfg: dict) -> bool:
    """config.yaml's run_mode is dev: the UI also shows what is otherwise hidden
    (category_builder.run_mode; anything but dev is prod)."""
    return category_builder.run_mode(cfg) == "dev"


VIEW_COMPONENTS = ("transcripts", "letters", "personal")



def _cloud(cfg: dict, session=None) -> dict | None:
    """The side bar's cloud sign-in state in jev cloud mode, else None: {url, account,
    email, signed_in, from_env, conn}; conn is the connection (cloud_session.CloudSession
    snapshot).  Read from this computer's files and memory only (no server call per page)."""
    from jev_category import builder as jev_builder, login

    try:
        jev = jev_builder.jev_settings(cfg)
    except (KeyError, TypeError, ValueError):
        return None
    if jev["mode"] != "cloud" or not jev["cloud_url"]:
        return None
    try:
        login.token(jev["token_env"])
        signed_in = True
    except login.NoToken:
        signed_in = False
    return {"url": jev["cloud_url"].rstrip("/"), "account": login.account_page(jev["cloud_url"]),
            "email": login.account().get("email", "") if signed_in else "", "signed_in": signed_in,
            "from_env": bool(os.environ.get(jev["token_env"], "").strip()),
            "conn": session.snapshot() if session else None}


def _app_version() -> str:
    """This checkout's commit (short), or "" when git cannot tell."""
    import subprocess
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=Path(__file__).resolve().parent,
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _contact_context(cfg: dict, page: str) -> dict:
    """What a feedback says about the app that sent it (never a student's data)."""
    import platform
    import sys
    return {"version": _app_version(), "run_mode": category_builder.run_mode(cfg), "page": page[:200],
            "os": f"{platform.system()} {platform.release()}"[:200], "python": sys.version.split()[0]}


def _local_host(host: str) -> bool:
    """A Host header this app answers: an IP address or localhost, never a name.  A page on
    another site whose name was pointed at 127.0.0.1 (DNS rebinding) carries its own name."""
    name = urlsplit(f"//{host}").hostname or ""
    if name == "localhost":
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def _same_origin_request() -> bool:
    """A request that changes something must come from this app's own pages: another site's
    page in the same browser sends its Origin (and Sec-Fetch-Site: cross-site)."""
    site = request.headers.get("Sec-Fetch-Site")
    if site and site not in ("same-origin", "none"):
        return False
    origin = request.headers.get("Origin")
    if origin and origin != "null":
        return urlsplit(origin).netloc == request.host
    return origin != "null"

def _nothing_yet(cfg: dict) -> str:
    """Summary's and Rank's message when there is no student at all."""
    return "no transcripts, letters or profiles yet" if _dev_mode(cfg) else "no transcripts yet"


def _shown_components(cfg: dict) -> set[str]:
    """The components whose View page, Rank column and Config row are shown: all of
    them in dev run_mode; in prod only transcripts (_load_config), once there is one
    (summary.names.components_with_data)."""
    if _dev_mode(cfg):
        return set(VIEW_COMPONENTS)
    try:
        return components_with_data(cfg)
    except (KeyError, OSError):
        return set()




def _student_letters(transcript: str, cfg: dict) -> dict:
    """{"letters": [{file, rank, pdf_url}], "letter_rank": group rank} for one
    student, each letter also with Jev's own rank (``jev_rank``) and its
    ``confidence`` (letters are on in dev run_mode only)."""
    records, _ = _letter_records(cfg, [transcript])
    record = next(r for r in records if r["transcript"] == transcript)
    letters = [{**letter,
                "pdf_url": f"/letters/pdf?{urlencode({'file': letter['file']})}"}
               for letter in record["letters"]]
    return {"letter_rank": record["group_rank"], "letters": letters}


def _summary_rows(cfg: dict) -> list[dict]:
    """One row per student in the union of transcripts, letters and profiles.

    A student is the shared file-name key (adam_flores): <work-folder>/transcripts/<key>.common.json,
    <input-folder>/letters/<key>_letter<N>.pdf and <work-folder>/personal/<key>.json.  The
    name is the profile's "name", else the key title-cased."""
    work = folders.work_or_none(cfg, "transcripts")
    transcripts = {p.name[:-len(".common.json")] for p in work.glob("*.common.json")} if work else set()
    letters: dict[str, int] = {}
    inbox = folders.input_or_none(cfg, "letters")
    for pdf in inbox.glob("*.pdf") if inbox else ():
        letters[student_key(pdf)] = letters.get(student_key(pdf), 0) + 1
    profiles = profile_load.load_cfg(cfg)
    by_key = {Path(name).stem: data for name, data in profiles.items()}
    rows = []
    for key in sorted(transcripts | set(letters) | set(by_key)):
        name = by_key.get(key, {}).get("name")
        rows.append({"key": key,
                     "name": name if isinstance(name, str) and name.strip() else _student_name(key),
                     "profile": key in by_key, "transcript": key in transcripts,
                     "recommendations": letters.get(key, 0)})
    return rows


PROFILE_SUFFIX = ".json"  # Upload → Profiles reads these from <input-folder>/personal, saves <work-folder>/personal/<name>.json


def _student_profile(transcript: str, cfg: dict) -> list[list] | None:
    """The student dialog's Profile tab: [[field, value], ...] from
    <work-folder>/personal/<key>.json, the transcript's file key; None without one."""
    try:
        path = profile_load.personal_work_folder(cfg) / f"{Path(transcript).stem}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (KeyError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return [[k, v] for k, v in profile_display.fields(data).items()] if isinstance(data, dict) else None


def _profile_table(profiles: dict[str, dict]) -> tuple[list[str], list[tuple[str, dict]]]:
    """Column names (every key, in first-seen order) and one (file key, flat row)
    per profile.  The file name and id_* keys are not shown."""
    rows = [(Path(name).stem, profile_display.fields(data)) for name, data in profiles.items()]
    columns = list(dict.fromkeys(k for _, row in rows for k in row))
    return columns, rows


def _dialog_results(cfg: dict) -> tuple[str, str, Path | None]:
    """(builder, category, its <cat>_gpa.csv) for the student dialog's courses on
    a page without its own: the active builder's first category; "" without one."""
    try:
        builder, built = _builder_folder(cfg, None)
        available = _built_categories(built)
    except (category_builder.UnknownBuilder, KeyError):
        return "", "", None
    category = next(iter(available), "")
    return builder, category, available.get(category)


def create_app(config_path: Path | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    config_path = Path(config_path or PROJECT_ROOT / "config.yaml")
    add_tool_folders(_load_config(config_path).get("tool-folders"))
    # Every page's column names: M.state and the like explain themselves on hover.
    app.jinja_env.globals.update(field_hint=profile_display.hint, profile_hints=profile_display.HINTS)
    app.jinja_env.filters["cat_label"] = category_label  # BUSINESS_ADMIN -> BUSINESS ADMIN

    # One computer per account at a time: connects on the first action, renews while the
    # operator works, idle after 30 minutes (cloud_session.py).
    session = CloudSession(config_path, working=lambda: any(
        j.snapshot().get("status") == "running" for j in (job, letter_job)))
    app.cloud_session = session

    @app.context_processor
    def _view_nav():
        """enabled: the components this run_mode works with (prod: transcripts only);
        shown: those whose View pages the side bar lists (_shown_components);
        cloud: this computer's sign-in and connection state for the side bar (_cloud)."""
        cfg = _load_config(config_path)
        return {"enabled": folders.components(cfg), "shown": _shown_components(cfg), "cloud": _cloud(cfg, session)}

    @app.before_request
    def _guard():
        """Only this computer's own pages may use the app (it has no login of its own):
        a Host that is a name (DNS rebinding) is refused, and so is a change (POST and the
        like) sent by another site's page."""
        if not _local_host(request.host):
            abort(403, "this app answers only on 127.0.0.1 / localhost")
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin_request():
            abort(403, "a request from another site")

    @app.before_request
    def _component_off():
        """The letters and profiles pages do not exist while their component is off (prod)."""
        component = {"letters": "letters", "profiles": "personal"}.get(request.path.split("/")[1])
        if component and component not in folders.components(_load_config(config_path)):
            abort(404)

    @app.before_request
    def _activity():
        """The operator's action (a page or a click; not a page's own status poll, not the
        Sign in/out themselves) keeps this computer connected to the cloud."""
        if request.endpoint in (None, "static", "account_sign_in", "account_sign_out") \
                or request.path.endswith("/status"):
            return
        session.touch()

    @app.get("/account/status")
    def account_status():
        """This computer's cloud sign-in, checked with the server: {state, detail, email, account}."""
        from jev_category import login
        cloud = _cloud(_load_config(config_path))
        if cloud is None:
            return jsonify(state="off", detail="the jev builder is not in cloud mode")
        state, detail = login.status(cloud["url"])
        return jsonify(state=state, detail=detail, email=detail if state == "signed-in" else "",
                       account=cloud["account"], from_env=cloud["from_env"], connection=session.snapshot())

    @app.post("/account/sign-in")
    def account_sign_in():
        """Sign this computer in with the account's email and password (jev_category.login).
        The password goes to the cloud server and is not kept; only the key is saved."""
        from jev_category import login
        cloud = _cloud(_load_config(config_path))
        if cloud is None:
            return jsonify(error="the jev builder is not in cloud mode"), 400
        email = (request.form.get("email") or "").strip()
        password = request.form.get("password") or ""
        if not email or not password:
            return jsonify(error="enter the email and the password"), 400
        try:
            who = login.sign_in(cloud["url"], email, password)
        except login.SignInError as exc:
            return jsonify(error=str(exc), account=cloud["account"]), 401 if exc.status in (401, 403) else 502
        log.info("signed in to %s as %s (key %s)", cloud["url"], who["email"], who["id"])
        return jsonify(**who, connection=session.snapshot() if session.connect() else None)

    @app.post("/account/sign-out")
    def account_sign_out():
        from jev_category import login
        cloud = _cloud(_load_config(config_path))
        login.sign_out(cloud["url"] if cloud else None)  # the revoked key frees the account
        session.connect()  # -> signed-out
        return jsonify(signed_out=True)

    # Contact (left bar, after View): feedback to the owner, and the owner's messages.
    inbox_cache: dict = {}  # {at, data}: the last /v1/messages answer, so page loads don't each ask

    def contact_client():
        """(cloud side-bar state, CloudClient or None when not signed in); (None, None) off cloud mode."""
        from category_builder.definitions import cloud_for
        cfg = _load_config(config_path)
        cloud = _cloud(cfg)
        return (cloud, cloud_for(cfg) if cloud and cloud["signed_in"] else None) if cloud else (None, None)

    @app.post("/contact")
    def contact_send():
        """Send feedback: {kind, text} (form or JSON), plus `email` when not signed in.  The
        app adds what it knows about itself (version, run mode, page, system) as context."""
        from jev_category.client import send_feedback
        cloud, client = contact_client()
        if cloud is None:
            return jsonify(error="Contact needs the cloud server: the jev builder is not in cloud mode"), 400
        data = request.get_json(silent=True) or request.form
        text = (data.get("text") or "").strip()
        if not text:
            return jsonify(error="write a message first"), 400
        email = (data.get("email") or "").strip()
        if client is None and not email:
            return jsonify(error="enter your email, so the reply can reach you"), 400
        body = {"kind": data.get("kind") or "other", "text": text, "context": _contact_context(
            _load_config(config_path), urlsplit(request.referrer or "").path)}
        try:
            reply = client.feedback(body["kind"], text, body["context"]) if client \
                else send_feedback(cloud["url"], {**body, "email": email})
        except (JevError, OSError) as exc:
            return cloud_reply(exc)
        log.info("feedback %s sent (%s, %d chars)", reply.get("id"), body["kind"], len(text))
        return jsonify(sent=True, **reply)

    @app.get("/contact/status")
    def contact_status():
        """The owner's messages to this account: {messages, unread}; {messages: [], off} when
        it has none to ask for.  A page's own poll: not an action (_activity), cached a minute;
        `?fresh=1` (opening Contact or its Messages tab) asks the server anyway."""
        cloud, client = contact_client()
        if client is None:
            return jsonify(messages=[], unread=0, off="off" if cloud is None else "signed-out")
        cached = inbox_cache.get(cloud["url"])
        if cached and not request.args.get("fresh") and time.time() - cached["at"] < 60:
            return jsonify(cached["data"])
        try:
            data = client.messages()
        except (JevError, OSError) as exc:
            body, status = cloud_reply(exc)
            return jsonify(messages=[], unread=0, error=body.get_json()["error"]), status
        inbox_cache[cloud["url"]] = {"at": time.time(), "data": data}
        return jsonify(data)

    @app.post("/contact/read/<message_id>")
    def contact_read(message_id):
        cloud, client = contact_client()
        if client is None:
            return jsonify(error="not signed in to the cloud"), 400
        try:
            data = client.read_message(message_id)
        except (JevError, OSError) as exc:
            return cloud_reply(exc)
        inbox_cache[cloud["url"]] = {"at": time.time(), "data": data}
        return jsonify(data)

    # The User Guide is the home page; User Guide (left bar, above Upload) opens it too.
    @app.get("/")
    @app.get("/help")
    def help_page():
        return render_template("help.html", tab="help")

    # Upload > Transcripts has two pages: PDF input and Category build.
    @app.get("/transcripts")
    def upload_redirect():
        return redirect("/transcripts/ftp-upload")

    @app.get("/transcripts/ftp-upload")
    def upload():
        cfg = _load_config(config_path)
        return render_template("upload.html", tab="ftp-upload", state=_pdf_state(cfg))

    @app.get("/transcripts/category-build")
    def category_build():
        cfg = _load_config(config_path)
        return render_template("category_build.html", tab="category-build", dev=_dev_mode(cfg))

    job = CategoryJob()

    def category_name(raw: str | None) -> str:
        """The category id of a typed or posted name ("Business Administration" ->
        BUSINESS_ADMINISTRATION); ValueError with the naming rule otherwise."""
        return category_id(raw)

    def cloud_reply(exc) -> tuple:
        """A cloud error as the page's {error, ...} answer and status."""
        from jev_category import login
        from jev_category.client import CloudError
        if isinstance(exc, CloudError):
            if exc.status == 423:
                session.connect()
                return jsonify(error=login.in_use(exc.body), in_use=True), 423
            detail = str(exc).split(": ", 1)[-1]
            if exc.status == 401:
                detail += " -- sign in again (the side bar's Sign in)"
            return jsonify(error=detail, n=exc.body.get("n")), exc.status if exc.status in (403, 404, 409, 429) else 502
        if isinstance(exc, OSError):
            return jsonify(error=f"cannot reach the cloud server: {getattr(exc, 'reason', exc)}"), 502
        return jsonify(error=str(exc)), 502

    def cloud_blocked():
        """The page's answer when this computer cannot use the cloud now (another computer has
        the account, the key expired, the email is blocked); None when it can."""
        snap = session.snapshot()
        status = {"busy": 423, "expired": 401, "blocked": 403}.get(snap["state"])
        return (jsonify(error=snap["detail"], in_use=snap["state"] == "busy"), status) if status else None

    def defs_now(sync: bool = False):
        """This computer's copy of the definitions; ``sync``: refreshed from the server first
        (a warning instead when it cannot be asked)."""
        definitions = Definitions(config_path)
        warning = None
        if sync and definitions.cloud is not None:
            try:
                definitions.sync()
                session.update_n(definitions.n)
            except (JevError, OSError) as exc:
                warning = cloud_reply(exc)[0].get_json()["error"]
        elif sync and cloud_mode(_load_config(config_path)):
            warning = "Not signed in to the cloud: the side bar's Sign in."
        return definitions, warning

    @app.get("/categories")
    def list_categories():
        """{name: definition} from this computer's copy of its account's definitions (refreshed
        from the server first), with each one's source (shared: an AI's text, shared by every
        account; private: this account's own; local: no cloud) and the AI that drafted it, n
        (the account's Updates: {limit, used, left}), the connection, and the run_mode.

        ``names`` keeps the copy's order (jsonify sorts the object's keys).
        """
        try:
            definitions, warning = defs_now(sync=True)
            data = definitions.data
            cfg = _load_config(config_path)
            dev = _dev_mode(cfg)
            try:
                steps = definer.step_names(definer.load_config(cfg))
            except ValueError:
                steps = []  # a bad mode: the draft request reports it
            return jsonify(categories=data, names=list(data), path=str(definitions.folder),
                           sources={c: definitions.source(c) for c in data},
                           ai={c: definitions.entries[c].get("ai") for c in data},
                           n=definitions.n or session.snapshot()["n"], cloud=definitions.cloud is not None,
                           connection=session.snapshot(), warning=warning,
                           builders=category_builder.names(),
                           active_builder=category_builder.active(cfg), definer=steps,
                           mode="dev" if dev else "prod")
        except (OSError, yaml.YAMLError) as exc:
            return jsonify(error=f"could not read {config_path}: {exc}"), 500

    @app.post("/categories/draft")
    def draft_category():
        """Add, step one: the category's text when the server already has it (``existing``),
        else an AI's draft (category-definer: chatgpt / gemini).  Nothing is saved."""
        if blocked := cloud_blocked():
            return blocked
        try:
            name = category_name(request.form.get("name"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        definitions, warning = defs_now(sync=True)
        if warning and definitions.cloud is not None:
            return jsonify(error=warning), 502
        if name in definitions.data:
            return jsonify(name=name, definition=definitions.data[name], source=definitions.source(name),
                           existing=True, attempts=[])
        n = definitions.n or {}
        if definitions.cloud is not None and n.get("left") == 0:  # before a minute of drafting
            return jsonify(error=f"no Add or Update left for this account ({n.get('used')} of "
                                 f"{n.get('limit')} used): ask the package owner for more", n=n), 429
        cfg = _load_config(config_path)
        try:
            definer.load_config(cfg)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        try:
            draft = definer.draft(cfg, name)
        except definer.DraftFailed as exc:
            # Every try failed; the page lists them (they are in category_definer.log too).
            return jsonify(error=f"no AI could draft {name} (every step failed), so there is no "
                                 f"{name} category; try again later",
                           attempts=[a.to_dict() for a in exc.attempts]), 502
        return jsonify(name=name, definition=draft.definition, source=draft.source, existing=False,
                       attempts=[a.to_dict() for a in draft.attempts])

    @app.post("/categories")
    def save_category():
        """Add, step two: an AI's draft (``ai``: the step that wrote it) of a new category,
        offered to the server as the shared text.  The server's answer is kept: this draft,
        or (``created`` false, using no N) the text it already had.  A new category uses one
        of the account's N (Adds and Updates together; 429 when none is left)."""
        if blocked := cloud_blocked():
            return blocked
        try:
            name = category_name(request.form.get("name"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        definition = (request.form.get("definition") or "").strip()
        ai = (request.form.get("ai") or "").strip().lower()
        if not definition:
            return jsonify(error="the definition is empty"), 400
        if ai not in definer.PROVIDERS:
            return jsonify(error=f"a new category's definition is an AI's draft "
                                 f"({', '.join(definer.PROVIDERS)}), not {ai or 'typed'}"), 400
        definitions = Definitions(config_path)
        if name in definitions.data:
            return jsonify(error=f"{name} is already defined"), 409
        try:
            entry = definitions.add(name, definition, ai)
        except (JevError, OSError) as exc:
            return cloud_reply(exc)
        session.update_n(definitions.n)
        log.info("category %s added (%s, %s)", name, ai, "new" if entry["created"] else "the server's")
        return jsonify(name=name, categories=definitions.data, source=entry["source"],
                       created=entry["created"], definition=entry["definition"], n=definitions.n)

    @app.post("/categories/private")
    def confirm_category():
        """Update -> Confirm: the edited text becomes this account's private text of the
        category (one of the account's N, Adds and Updates together).  409 with the server's
        text when it was changed on another computer meanwhile; 429 when none is left."""
        from category_builder.definitions import Changed
        if blocked := cloud_blocked():
            return blocked
        try:
            name = category_name(request.form.get("name"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        definition = (request.form.get("definition") or "").strip()
        if not definition:
            return jsonify(error="the definition is empty"), 400
        definitions = Definitions(config_path)
        if name not in definitions.data:
            return jsonify(error=f"{name} is not defined"), 404
        try:
            entry = definitions.confirm(name, definition)
        except Changed as exc:
            return jsonify(error=f"{name} was changed on another computer of this account (or by "
                                 f"the package owner) since it was shown: here is the current text. "
                                 f"Confirm again to replace it.", definition=exc.entry.get("definition"),
                           source=exc.entry.get("source")), 409
        except (JevError, OSError) as exc:
            return cloud_reply(exc)
        session.update_n(definitions.n)
        log.info("category %s: %s text saved", name, entry["source"])
        return jsonify(name=name, categories=definitions.data, source=entry["source"],
                       definition=entry["definition"], n=definitions.n)

    @app.post("/categories/private/reset")
    def reset_category():
        """Update -> Reset: drop this account's private text; the shared one again."""
        if blocked := cloud_blocked():
            return blocked
        try:
            name = category_name(request.form.get("name"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        definitions = Definitions(config_path)
        try:
            entry = definitions.reset(name)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except (JevError, OSError) as exc:
            return cloud_reply(exc)
        log.info("category %s: back to the shared text", name)
        return jsonify(name=name, categories=definitions.data, source=entry.get("source"),
                       definition=entry.get("definition"), n=definitions.n)

    def chosen_builder(raw: str | None):
        """(name, module, its config) for the builder a request names, else the active one."""
        name = raw or category_builder.active(_load_config(config_path))
        module = category_builder.get(name)
        return name, module, module.load_config(config_path)

    @app.get("/runs/estimate")
    def run_estimate():
        """How long building a saved category would take now (when the builder can tell)."""
        try:
            name = category_name(request.args.get("category"))
            definition = Definitions(config_path).data.get(name)
            if definition is None:
                return jsonify(error=f"{name} is not defined"), 404
            builder, module, cfg = chosen_builder(request.args.get("builder"))
            if not hasattr(module, "estimate"):
                return jsonify(category=name, builder=builder, seconds=None, pending=None)
            return jsonify(category=name, builder=builder,
                           **module.estimate(cfg, name, definition))
        except (ValueError, RunError, OSError, KeyError) as exc:
            return jsonify(error=str(exc)), 400

    @app.post("/runs")
    def start_run():
        if blocked := cloud_blocked():
            return blocked
        try:
            name = category_name(request.form.get("category"))
            builder, _, cfg = chosen_builder(request.form.get("builder"))
        except (ValueError, OSError, KeyError) as exc:
            return jsonify(error=str(exc)), 400
        if name not in Definitions(config_path).data:
            return jsonify(error=f"{name} is not defined"), 404
        if not job.start(_load_config(config_path), builder, cfg, name):
            return jsonify(error="a category run is already in progress", **job.snapshot()), 409
        log.info("%s run of %s started", builder, name)
        return jsonify(job.snapshot())

    @app.get("/runs/status")
    def run_status():
        return jsonify(job.snapshot())

    @app.post("/upload")
    def run_upload():
        """Convert the uploaded PDFs (saved in <input-folder>/transcripts), or every
        PDF already there, into <work-folder>/transcripts.

        The Upload tab posts here with fetch() and shows the answer under the
        form, so this returns a status, not a page.
        """
        cfg = _load_config(config_path)
        try:
            inbox = folders.input_folder(cfg, "transcripts")
            work = folders.work_folder(cfg, "transcripts")
        except KeyError as exc:
            return jsonify(ok=False, error=str(exc).strip("'\"")), 400
        staging = Path(tempfile.mkdtemp(prefix="browser-view-upload-"))
        try:
            try:
                work.mkdir(parents=True, exist_ok=True)
                pdfs, source = _collect_pdfs(request.files, inbox, staging)
            except (OSError, ValueError) as exc:
                return jsonify(ok=False, error=str(exc)), 400

            converted, failures = [], []
            for pdf in pdfs:
                try:
                    if pdf.parent == staging:
                        # An upload is input: keep it with the others so View can show it.
                        inbox.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(pdf, inbox / pdf.name)
                    doc = pdf_to_common_json(pdf, work)
                except (OSError, ValueError) as exc:
                    failures.append({"file": pdf.name, "error": str(exc)})
                    log.error("upload %s: %s", pdf.name, exc)
                    continue
                converted.append({"file": pdf.name, "warnings": doc.get("warnings") or []})
            log.info("upload: %d of %d converted from %s into %s",
                     len(converted), len(pdfs), source, work)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        return jsonify(ok=bool(converted), source=source, pdf_count=len(pdfs),
                       work_folder=str(work), converted=converted, failures=failures,
                       state=_pdf_state(cfg),
                       error=None if converted else "no PDF could be converted")

    @app.get("/transcripts/view")
    def view():
        cfg = _load_config(config_path)
        builders = category_builder.names()
        try:
            builder, folder = _builder_folder(cfg, request.args.get("builder"))
        except (category_builder.UnknownBuilder, KeyError) as exc:
            return render_template("view.html", tab="view", builders=builders,
                                   builder=category_builder.active(cfg), categories=[],
                                   selected="", students=None, folder="", min_courses=0,
                                   error=str(exc).strip("'\""))
        available = _built_categories(folder)

        selected = _category_param(request.args.get("category"))
        if selected not in available:
            selected = next(iter(available), "")

        students, error = None, None
        if selected:
            try:
                students = _read_students(available[selected], selected)
            except (OSError, ValueError, csv.Error) as exc:
                error = f"could not read {available[selected].name}: {exc}"
        else:
            error = f"the {builder} builder has no results (*_gpa.csv) in {folder} yet"

        return render_template(
            "view.html",
            tab="view",
            builders=builders,
            builder=builder,
            folder=folder,
            categories=list(available),
            selected=selected,
            students=students,
            min_courses=int(cfg.get("min-category-courses") or 0),
            error=error,
        )

    @app.get("/transcripts/view/student")
    def student_detail():
        """One student's details for the student dialog: the transcript's PDF, its
        courses when a category is given, and the recommendation letters with
        their post_rank ranks, and the student's profile (each only when its
        component is on: not in prod)."""
        cfg = _load_config(config_path)
        name = _bare_pdf_name(request.args.get("file"))
        if not name:
            return jsonify(error="that student is not known"), 404
        detail = {"student": _student_name(name), "file": name, "courses": None}

        if request.args.get("category"):
            try:
                builder, folder = _builder_folder(cfg, request.args.get("builder"))
            except (category_builder.UnknownBuilder, KeyError) as exc:
                return jsonify(error=str(exc).strip("'\"")), 404
            category = _category_param(request.args["category"])
            available = _built_categories(folder)
            if category not in available:
                return jsonify(error=f"no {category_label(category)} results from {builder}"), 404
            try:
                students = _read_students(available[category], category)
                record = next((r for r in students if r["file"] == name), None)
                if record is None:
                    return jsonify(error=f"{name} is not in these results"), 404
                courses_csv = folder / courses_csv_name(category)
                if not courses_csv.is_file():
                    return jsonify(error=f"no course list for {name} in {folder}"), 404
                courses = _courses_from_csv(courses_csv, category, name)
            except (OSError, ValueError, csv.Error) as exc:
                return jsonify(error=f"could not read courses: {exc}"), 500
            detail.update(record, courses=courses, credit_label="Credits")

        pdf = _find_pdf(name, cfg)
        detail["pdf_url"] = f"/transcripts/view/pdf?{urlencode({'file': name})}" if pdf else None
        enabled = folders.components(cfg)
        if "letters" in enabled:
            detail.update(_student_letters(name, cfg))
        if "personal" in enabled:
            detail["profile"] = _student_profile(name, cfg)
        return jsonify(detail)

    @app.get("/transcripts/view/pdf")
    def view_pdf():
        name = _bare_pdf_name(request.args.get("file"))
        pdf = _find_pdf(name, _load_config(config_path)) if name else None
        if pdf is None:
            abort(404)
        # Inline, so the browser's own PDF viewer shows it inside the dialog.
        return send_file(pdf, mimetype="application/pdf")

    letter_job = LetterJob()

    @app.get("/letters/ftp-upload")
    def letters_upload():
        cfg = _load_config(config_path)
        return render_template("letters_upload.html", tab="letters-upload",
                               state=_input_state(cfg, "letters"))

    @app.post("/letters/upload")
    def run_letters_upload():
        """Save the uploaded letters in <input-folder>/letters (else take every PDF
        already there), then convert them into <work-folder>/letters and rank them
        in the background; /letters/status reports progress.

        A letter with a <name>.txt in the work folder was ranked before: it is
        skipped, not replaced."""
        cfg = _load_config(config_path)
        try:
            folder = letters_folder(cfg)
            work = letters_work_folder(cfg)
        except KeyError as exc:
            return jsonify(error=str(exc).strip("'\"")), 400
        try:
            client = rank_letters.jev_client(cfg)
            folder.mkdir(parents=True, exist_ok=True)
            work.mkdir(parents=True, exist_ok=True)
            done = {p.stem for p in work.glob("*.txt")}
            uploads = [f for f in request.files.getlist("pdfs") if f and f.filename]
            pdfs, skipped = [], []
            if uploads:
                names = [Path(u.filename).name for u in uploads]  # never trust a client path
                bad = [n for n in names if not n.lower().endswith(".pdf")]
                if bad:
                    raise ValueError(f"not a PDF: {bad[0]}")
                state = letter_job.snapshot()
                if state["status"] == "running":  # its letters must not change under it
                    return jsonify(error="letters are already being ranked", **state), 409
                for upload, name in zip(uploads, names):
                    if Path(name).stem in done:
                        skipped.append(name)
                    elif folder / name not in pdfs:
                        upload.save(folder / name)
                        pdfs.append(folder / name)
            else:
                found = sorted(p for p in folder.glob("*.pdf") if p.is_file())
                if not found:
                    raise ValueError(f"no PDFs found in {folder}")
                pdfs = [p for p in found if p.stem not in done]
                skipped = [p.name for p in found if p.stem in done]
        except (RunError, OSError, ValueError) as exc:
            return jsonify(error=str(exc)), 400
        if not pdfs:
            return jsonify(status="skipped", skipped=skipped)
        if not letter_job.start(client, sorted(pdfs), work, sorted(skipped)):
            return jsonify(error="letters are already being ranked", **letter_job.snapshot()), 409
        log.info("letters: ranking %d PDF(s) from %s into %s", len(pdfs), folder, work)
        return jsonify(letter_job.snapshot())

    @app.get("/letters/status")
    def letters_status():
        return jsonify(letter_job.snapshot())

    @app.get("/letters/view")
    def letters_view():
        cfg = _load_config(config_path)
        folder = folders.input_or_none(cfg, "letters") or "(input-folder not set)"
        # The dialog shows the transcript's courses from the active builder's first
        # category; its results also give the students' full names.
        names = {}
        builder, category, results = _dialog_results(cfg)
        try:
            if results:
                names = {r["file"]: r["student"] for r in _read_students(results, category)}
        except (OSError, ValueError, csv.Error):
            builder, category = "", ""
        rows, error = _letter_students(cfg, names)
        if not rows and not error:
            error = f"no recommendation letters in {folder} yet"
        return render_template("letters_view.html", tab="letters-view", folder=folder,
                               students=rows, group_ranks=letter_students.GROUP_RANKS,
                               builder=builder, category=category, error=error)

    @app.get("/letters/pdf")
    def letters_pdf():
        name = _bare_pdf_name(request.args.get("file"))
        folder = folders.input_or_none(_load_config(config_path), "letters")
        pdf = folder / name if name and folder else None
        if pdf is None or not pdf.is_file():
            abort(404)
        return send_file(pdf, mimetype="application/pdf")

    @app.get("/profiles/upload")
    def profiles_upload():
        cfg = _load_config(config_path)
        return render_template("profiles_upload.html", tab="profiles-upload",
                               state=_input_state(cfg, "personal"))

    @app.post("/profiles/upload")
    def run_profiles_upload():
        """Read .json profile files, the uploaded ones (saved in <input-folder>/personal
        too) or, with none chosen, every *.json already there, and save each as
        <work-folder>/personal/<name>.json (replacing one of that name), which
        profile_load reads; then reload every profile into memory.

        Each input file must hold one JSON object; nothing is written unless every
        file is valid.  A profile without "institution" or "program" gets them
        from the transcript whose student.name is the profile's name (None if
        none is; profile/enrich.py); the input file itself is saved as it came."""
        cfg = _load_config(config_path)
        try:
            folder = profile_load.personal_folder(cfg)
            out = profile_load.personal_work_folder(cfg)
        except KeyError as exc:
            return jsonify(error=str(exc).strip("'\"")), 400
        uploads = [f for f in request.files.getlist("profiles") if f and f.filename]
        try:
            sources = []  # (input file name, its bytes, whether it is a new upload)
            if uploads:
                for upload in uploads:
                    name = Path(upload.filename).name  # never trust a client path
                    if not name.lower().endswith(PROFILE_SUFFIX):
                        raise ValueError(f"not a {PROFILE_SUFFIX} file: {name}")
                    sources.append((name, upload.read(), True))
            else:
                found = sorted(p for p in folder.glob(f"*{PROFILE_SUFFIX}") if p.is_file())
                if not found:
                    raise ValueError(f"no {PROFILE_SUFFIX} files found in {folder}")
                sources = [(p.name, p.read_bytes(), False) for p in found]
            parsed = []
            for name, data, _ in sources:
                try:
                    profile = json.loads(data.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError(f"{name}: not valid JSON ({exc})") from None
                if not isinstance(profile, dict):
                    raise ValueError(f"{name}: expected a JSON object")
                parsed.append(profile)
            fields = enrich.transcript_fields(folders.work_or_none(cfg, "transcripts"))
            folder.mkdir(parents=True, exist_ok=True)
            out.mkdir(parents=True, exist_ok=True)
            saved, filled, unmatched = [], {}, []
            for (name, data, uploaded), profile in zip(sources, parsed):
                if uploaded:
                    (folder / name).write_bytes(data)
                json_name = name[:-len(PROFILE_SUFFIX)] + ".json"
                added = enrich.add_missing(profile, fields)
                if added:
                    filled[json_name] = added
                    if not enrich.has_transcript(profile, fields):
                        unmatched.append(json_name)
                (out / json_name).write_text(
                    json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                saved.append(json_name)
            profiles = profile_load.load(out)
        except (OSError, ValueError) as exc:
            return jsonify(error=str(exc)), 400
        log.info("profiles: saved %d .json (filled in %d, no transcript for %d), "
                 "loaded %d from %s", len(saved), len(filled), len(unmatched), len(profiles), out)
        # filled: {file: attributes added}; unmatched: files whose added ones are empty
        return jsonify(status="done", saved=saved, loaded=len(profiles),
                       filled=filled, unmatched=unmatched,
                       errors=[f"{k}: {v}" for k, v in profile_load.ERRORS.items()])

    @app.get("/profiles/view")
    def profiles_view():
        cfg = _load_config(config_path)
        folder = folders.work_or_none(cfg, "personal") or "(work-folder not set)"
        profiles = profile_load.load_cfg(cfg)  # always what the folder holds now
        columns, rows = _profile_table(profiles)
        error = None if rows else f"no profiles in {folder} yet"
        # The student dialog shows courses from the active builder's first category.
        builder, category, _ = _dialog_results(_load_config(config_path))
        return render_template("profiles_view.html", tab="profiles-view", folder=folder,
                               columns=columns, rows=rows, error=error,
                               skipped=profile_load.ERRORS, builder=builder, category=category,
                               link_column="name" if "name" in columns else (columns or [""])[0])

    @app.get("/summary")
    def summary():
        cfg = _load_config(config_path)
        rows, enabled = _summary_rows(cfg), folders.components(cfg)
        # (label, available, missing); a student has recommendations with one letter or more.
        counts = [(label, n, len(rows) - n) for component, label, n in (
            ("personal", "Profiles", sum(r["profile"] for r in rows)),
            ("transcripts", "Transcripts", sum(r["transcript"] for r in rows)),
            ("letters", "Recommendations", sum(r["recommendations"] > 0 for r in rows)))
            if component in enabled]
        return render_template("summary.html", tab="summary", rows=rows, counts=counts,
                               error=None if rows else _nothing_yet(cfg))

    def _ranges(filters: dict) -> dict[str, tuple[float | None, float | None]]:
        """{source: (low, high)} from ?<prefix>_min=&<prefix>_max= per source of
        ``filters`` ({source: (prefix, highest value or None)}): Transcript's
        gpa_, all_gpa_, pct_; Recommend Letter's score_, count_. A bound that is
        not a number from 0 to the source's highest value is no bound; a
        reversed range is swapped; a source with no bound is left out."""
        ranges = {}
        for source, (prefix, top) in filters.items():
            bounds = []
            for end in ("min", "max"):
                try:
                    value = float(request.args.get(f"{prefix}_{end}") or "")
                except ValueError:
                    value = None
                ok = value is not None and value >= 0 and (top is None or value <= top)
                bounds.append(value if ok else None)
            low, high = bounds
            if low is not None and high is not None and low > high:
                low, high = high, low
            if low is not None or high is not None:
                ranges[source] = (low, high)
        return ranges

    def _profile_query(fields: dict) -> dict:
        """Profile(...) keyword arguments from the query, for the known ``fields``
        (summary.personal.profile_fields): ?prof_show= (repeated, in order; none
        or no known one: institution and program, those the profiles have),
        ?prof_min.<field>=/?prof_max.<field>= (a range field: a number, or an
        ISO date for birth_date; a bad bound is no bound, a reversed range is
        swapped) and ?prof_in.<field>= (a list field's list[str]: one value per
        line, or repeated; blank lines and repeats, ignoring case, dropped; none
        given: summary.personal.DEFAULT_VALUES, sex M and F).
        Only a shown field filters: the others' filters are dropped."""
        show = [f for f in request.args.getlist("prof_show") if f in fields]
        if not show:
            show = [f for f in PROFILE_SHOW if f in fields] or list(fields)[:1] or list(PROFILE_SHOW)
        ranges, values = {}, {}
        for name, f in fields.items():
            if name not in show:
                continue
            if f.kind == "list":
                picked: dict[str, str] = {}
                for raw in request.args.getlist(f"prof_in.{name}"):
                    for line in raw.splitlines():
                        if line.strip():
                            picked.setdefault(line.strip().casefold(), line.strip())
                if picked:
                    values[name] = list(picked.values())
                elif name in PROFILE_VALUES:  # sex: M and F unless a list is given
                    values[name] = list(PROFILE_VALUES[name])
                continue
            bounds = []
            for end in ("min", "max"):
                raw = (request.args.get(f"prof_{end}.{name}") or "").strip()
                if f.kind == "date":
                    bounds.append(raw if ISO_DATE.fullmatch(raw) else None)
                    continue
                try:
                    bounds.append(float(raw))
                except ValueError:
                    bounds.append(None)
            low, high = bounds
            if low is not None and high is not None and low > high:
                low, high = high, low
            if low is not None or high is not None:
                ranges[name] = (low, high)
        return dict(show=show, ranges=ranges, values=values)

    def _profile_params(query: dict) -> list[tuple[str, str]]:
        """The applied Profile choice as (name, value) query params, for the other
        dialogs' hidden inputs."""
        params = [("prof_show", f) for f in query["show"]]
        for name, (low, high) in query["ranges"].items():
            for end, value in (("min", low), ("max", high)):
                if value is not None:
                    params.append((f"prof_{end}.{name}", value if isinstance(value, str) else f"{value:g}"))
        params += [(f"prof_in.{name}", v) for name, vs in query["values"].items() for v in vs]
        return params

    def _rank_objects(cfg: dict) -> dict:
        """Student Rank's objects as the query asks for them, and how they were
        picked: Transcript (from the active builder: ?category=, ?by=, its ranges;
        None when the builder has built nothing), Recommend Letter and Profile.
        Shared by the page and its AI box, so both see the same filters."""
        shown = _shown_components(cfg)
        by = request.args.get("by")
        by = by if by in TRANSCRIPT_SOURCES else DEFAULT_SOURCE
        ranges = _ranges(TRANSCRIPT_FILTERS)
        rec_ranges = _ranges(LETTER_FILTERS)
        prof_fields = profile_fields(cfg)
        prof_query = _profile_query(prof_fields)
        out = dict(by=by, ranges=ranges, rec_ranges=rec_ranges, prof_fields=prof_fields,
                   prof_query=prof_query, profile=Profile(cfg, **prof_query),
                   builder=category_builder.active(cfg), categories=[], selected="",
                   transcript=None, error=None, shown=shown)
        out["recommendation"] = Recommendation(cfg, rec_ranges)
        # the columns: only the shown components' (prod: transcripts only)
        columns = lambda: [o for o, c in ((out["transcript"], "transcripts"), (out["recommendation"], "letters"),
                                          (out["profile"], "personal")) if o and c in shown]
        if "transcripts" not in shown:  # prod, no transcripts: no Transcript column, no message
            out["objects"] = columns()
            return out
        # The Transcript column uses the active builder; its dialog picks the category.
        try:
            builder, folder = _builder_folder(cfg, None)
            available = list(_built_categories(folder))
        except (category_builder.UnknownBuilder, KeyError) as exc:
            out["error"] = str(exc).strip("'\"")
        else:
            selected = _category_param(request.args.get("category"))
            if selected not in available:  # STEM when built, else the first category
                selected = DEFAULT_CATEGORY if DEFAULT_CATEGORY in available else next(iter(available), "")
            out.update(builder=builder, categories=available, selected=selected)
            if selected:
                out["transcript"] = Transcript(cfg, builder, selected, by, ranges, categories=available)
            else:
                out["error"] = (f"the {builder} builder has no results (*_gpa.csv) in {folder} yet,"
                                " so there is no Transcript column")
        out["objects"] = columns()
        return out

    @app.get("/view/rank")
    def view_summary():
        """One row per student name of every upload type, one column per ranked
        object: Transcript (three sub-columns, from the active builder: ?category=;
        ?by= category-gpa, all-courses-gpa or category-pct is the one sorted first; ?gpa_min=/?gpa_max=, ?all_gpa_min=/
        ?all_gpa_max= and ?pct_min=/?pct_max= keep only the students in those
        ranges), Recommend Letter (Score and Count; ?score_min=/?score_max= and
        ?count_min=/?count_max= keep only the students in those ranges) and
        Profile (one sub-column per ?prof_show= field, filtered: _profile_query)."""
        cfg = _load_config(config_path)
        rank = _rank_objects(cfg)
        by, ranges, rec_ranges = rank["by"], rank["ranges"], rank["rec_ranges"]
        prof_fields, prof_query, profile = rank["prof_fields"], rank["prof_query"], rank["profile"]
        transcript, recommendation = rank["transcript"], rank["recommendation"]
        page = dict(tab="view-summary", builder=rank["builder"], categories=rank["categories"],
                    selected=rank["selected"], by=by, sources={k: label for k, (_, label) in TRANSCRIPT_SOURCES.items()},
                    source_label=source_label, filters=TRANSCRIPT_FILTERS, ranges=ranges,
                    range_label=range_label, rec_ranges=rec_ranges, rec_filters=LETTER_FILTERS,
                    rec_sources=LETTER_SOURCES, rec_range_label=letter_range_label,
                    source_hint=source_hint, source_hints=TRANSCRIPT_HINTS, rec_hints=LETTER_HINTS,
                    prof_fields=prof_fields, prof=prof_query, prof_labels=profile.labels(),
                    prof_default_values=PROFILE_VALUES,
                    prof_params=_profile_params(prof_query),
                    names=[], keys={}, columns=[], groups=[], sort_col=1, valid=set(), error=rank["error"],
                    # each Config column's meaning: its hover text
                    descriptions={"Transcript": transcript_description(rank["selected"]),
                                  "Recommend Letter": LETTER_DESCRIPTION, "Profile": PROFILE_DESCRIPTION})
        objects = rank["objects"]
        try:
            keys = name_keys(cfg)  # name -> file key, for the student dialog
            names = list(keys)  # every name is a row (View's All)
            # each column applies only its own filter: a name it leaves out is – there only
            columns = summary_table(objects, names)
        except (KeyError, OSError, ValueError, csv.Error) as exc:
            page["error"] = f"could not build the summary: {exc}"
        else:
            # Valid: a name with a value in every column (View's All / Valid choice),
            # so one that passes every column's filter.
            valid = {n for n in names if columns and all(c.orders[n] is not None for c in columns)}
            # The page opens sorted by the Transcript's Rank by sub-column, else (no
            # Transcript column) by the Recommend Letter's Score, else by the first column.
            header = summary_groups(columns)
            want = ((transcript.title, source_label(by, page["selected"])) if page["selected"]
                    else (recommendation.title, LETTER_SOURCES["group-rank"]))
            sort_col = next((i for g in header for i, c in g.cols if (c.group, c.title) == want), 1)
            page.update(names=names, keys=keys, columns=columns, groups=header,
                        sort_col=sort_col, valid=valid)
            if not names:
                page["error"] = page["error"] or _nothing_yet(cfg)
        return render_template("view_summary.html", **page)

    ask_lock = threading.Lock()  # one AI request at a time: one local model, one browser profile

    @app.post("/view/rank/ask")
    def view_summary_ask():
        """Config → Ask AI: the request (form or JSON "question") turned into
        Student Rank filters by rank_ai, starting from the filters in this URL's
        query (the page's own). JSON: url (the page with the new filters),
        explanation, unsupported, problems, filters, source, attempts; or error."""
        data = request.get_json(silent=True) or request.form
        question = str(data.get("question") or "").strip()
        if not question:
            return jsonify(error="type a request first"), 400
        if not ask_lock.acquire(blocking=False):
            return jsonify(error="another request is being answered; try again when it is done"), 409
        try:
            cfg = _load_config(config_path)
            objects = _rank_objects(cfg)["objects"]
            result = rank_ai.ask(cfg, question, objects)
        except ValueError as exc:  # a bad rank-ai: section
            return jsonify(error=str(exc)), 400
        except rank_ai.AskFailed as exc:
            return jsonify(error=str(exc), attempts=[a.line() for a in exc.attempts]), 502
        finally:
            ask_lock.release()
        return jsonify(url=f"/view/rank?{urlencode(result.params)}", **result.to_dict())

    @app.get("/favicon.ico")
    def favicon():
        return "", 204

    return app


def setup_logging(cfg: dict) -> Path:
    """Requests and errors also go to <log-folder>/browser_view.log (appended)."""
    folder = Path(cfg.get("log-folder") or "log").expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "browser_view.log"
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    # With any handler present werkzeug stops adding its own console one.
    root.addHandler(logging.StreamHandler())
    root.setLevel(logging.INFO)
    return path


def _cloud_token_notice(config_path: Path) -> None:
    """At start, in cloud mode: print the notice when this computer is not signed in to the
    cloud (jev_category.login).  The UI still starts either way, with its Sign in button."""
    from jev_category import builder as jev_builder

    try:
        cfg = jev_builder.jev_settings(yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {})
        if cfg["mode"] == "cloud" and cfg["cloud_url"]:
            jev_builder.cloud_token(cfg)
    except RunError as exc:
        print(f"NOTICE: {exc}")
    except (OSError, ValueError):
        pass


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python3 -m browser_view", description=__doc__.split("\n")[0])
    parser.add_argument("-c", "--config", type=Path, default=PROJECT_ROOT / "config.yaml")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: localhost)")
    parser.add_argument("--port", type=int, default=5001)
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)

    log_path = setup_logging(_load_config(args.config))
    _cloud_token_notice(args.config)
    app = create_app(args.config)
    state = app.cloud_session.connect()  # takes the account and downloads its definitions
    if state not in ("off", "signed-out", "connected"):
        print(f"NOTICE: cloud: {app.cloud_session.snapshot()['detail']}")
    import atexit
    atexit.register(app.cloud_session.disconnect)  # frees the account for another computer
    print(f"Browser View on http://{args.host}:{args.port} (log: {log_path})")
    app.run(host=args.host, port=args.port, debug=args.debug)
    return 0
