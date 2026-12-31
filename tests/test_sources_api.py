"""#108 through the API and the command line: what the Manage tab and `tpk` use."""

import io
import tarfile

import pytest
from typer.testing import CliRunner

from conftest import requires_timeplus
from test_api import _client, _eventually, admin_hdr  # noqa: F401  (fixture)
from test_source_transfer import MARK, PRIV, PUB, w  # noqa: F401  (fixture)
from tpk import auth, corpus, db
from tpk.config import managed_repo_path

pytestmark = requires_timeplus


@pytest.fixture()
def api(tp, w, monkeypatch, admin_hdr):  # noqa: F811
    c, _ = _client(tp, monkeypatch)
    c.headers.update(admin_hdr)
    return c


def _names(content: bytes) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(content)) as tar:
        return tar.getnames()


def _job(c, job_id):
    return _eventually(lambda: next((j for j in c.get("/api/jobs").json()
                                     if j["id"] == job_id and j["status"] in ("ok", "failed")), None), 30)


def _viewer(c, tp, caps, keys=("docs@v1", "code@v1")):
    client, prefix = tp
    auth.upsert_role(client, auth.Role("r", list(keys), capabilities=sorted(caps)), prefix=prefix)
    auth.upsert_user(client, auth.User("eve", auth.hash_password("evepass12"), "r"), prefix=prefix)
    login = {"username": "eve", "password": "evepass12"}
    assert _eventually(lambda: c.post("/auth/login", json=login, headers={"Authorization": ""}).status_code == 200)
    return {"Authorization": f"Bearer {c.post('/auth/login', json=login).json()['token']}"}


def test_the_dialog_is_told_before_the_file_is_written(api, w):  # noqa: F811
    plan = {p["entry_key"]: p for p in api.get("/api/corpus/export/sources").json()}
    assert plan["docs@v1"] == {"entry_key": "docs@v1", "included": True, "reason": "",
                               "commit": w.shas["docs@v1"], "note": ""}
    assert plan["code@v1"]["included"] is False and plan["code@v1"]["reason"] == "not public"


def test_export_with_and_without(api):
    r = api.get("/api/corpus/export", params={"sources_of": ["docs@v1"]})
    assert r.status_code == 200 and "sources-need-a-newer-tpk.tar" in _names(r.content)
    r = api.get("/api/corpus/export", params={"include_sources": "false"})
    assert "sources-need-a-newer-tpk.tar" not in _names(r.content)


def test_asking_for_private_sources_is_refused(api, w):  # noqa: F811
    for params in ({"sources_of": ["code@v1"]}, {"sources_of": ["docs@v1", "code@v1"]},
                   {"entries": ["code@v1"], "sources_of": ["code@v1"]}):
        r = api.get("/api/corpus/export", params=params)
        assert r.status_code == 422 and "code@v1 (not public)" in r.text
    r = api.get("/api/corpus/export", params={"entries": ["code@v1"], "format": "Native"})
    assert r.status_code == 200 and not any("sources" in n for n in _names(r.content))
    # Announced as public, private by the time of the click.
    w.flip(PUB, "internal")
    r = api.get("/api/corpus/export", params={"sources_of": ["docs@v1"]})
    assert r.status_code == 422 and "docs@v1 (not public)" in r.text


def test_change_during_the_export_is_a_409_and_leaves_no_file(api, w, monkeypatch, tmp_path):  # noqa: F811
    from tpk import sources
    monkeypatch.setenv("TPK_TRANSFER_DIR", str(tmp_path / "transfer"))
    real = sources.pack_sources

    def pack(plans, out):
        section = real(plans, out)
        w.flip(PUB, "internal")
        return section
    monkeypatch.setattr(sources, "pack_sources", pack)
    r = api.get("/api/corpus/export")
    assert r.status_code == 409 and "docs@v1" in r.text
    assert not [p for p in tmp_path.rglob("tpk-export-*")]


def test_fetch_job_and_the_state_in_the_table(api, w):  # noqa: F811
    def state(key):
        return {r["entry_key"]: r["sources"] for r in api.get("/api/repos").json()}[key]
    assert state("code@v1") == "ok"
    w.here("elsewhere")
    assert state("code@v1") == "missing"
    r = api.post("/api/repos/fetch-sources", json={"name": "code", "ref": "v1"})
    assert r.status_code == 200
    job = _job(api, r.json()["job_id"])
    assert (job["status"], job["kind"], job["entry_key"]) == ("ok", "fetch", "code@v1")
    assert w.shas["code@v1"][:12] in job["message"] and state("code@v1") == "ok"
    assert MARK in (managed_repo_path(PRIV) / "src/a.py").read_text()
    # No ingest: nothing new in the history.
    assert all("fetch" not in str(x) for x in api.get("/api/ingest-log").json()["runs"])


def test_failed_fetch_says_why(api, w, monkeypatch):  # noqa: F811
    w.here("elsewhere")
    monkeypatch.setattr("tpk.fetch.clone_url", lambda g: str(w.tmp / "nothing" / g))
    job = _job(api, api.post("/api/repos/fetch-sources", json={"name": "code", "ref": "v1"}).json()["job_id"])
    assert job["status"] == "failed" and job["error"].startswith("could not fetch code@v1")
    assert api.post("/api/repos/fetch-sources", json={"name": "no", "ref": "v1"}).status_code == 404


def test_who_may_export_and_fetch(api, tp):
    eve = _viewer(api, tp, {"chat", "corpus:view"})
    body = {"name": "code", "ref": "v1"}
    assert api.get("/api/corpus/export/sources", headers=eve).status_code == 403
    assert api.post("/api/repos/fetch-sources", json=body, headers=eve).status_code == 403
    for path in ("/api/corpus/export/sources", "/api/corpus/export"):
        assert api.get(path, headers={"Authorization": ""}).status_code == 401
    assert api.post("/api/repos/fetch-sources", json=body, headers={"Authorization": ""}).status_code == 401


# -- command line ------------------------------------------------------------

@pytest.fixture()
def cli(w, monkeypatch):  # noqa: F811
    from tpk.cli import app
    monkeypatch.setenv("TPK_STREAM_PREFIX", w.prefix)

    def run(*args, code=0):
        r = CliRunner().invoke(app, list(args))
        assert r.exit_code == code, (r.output, r.exception)
        return r.output
    return run


def test_cli_export_import_fetch(cli, w, monkeypatch):  # noqa: F811
    out = str(w.tmp / "b")
    text = cli("export", "--out", out)
    told = "not public: code@v1. The bundle holds the names, comments and docstrings in their graph, but no source files"
    assert told in text and text.index(told) < text.index("kg_nodes")
    assert told in cli("export", "--out", out, "--no-sources")
    assert "The bundle holds the names" not in cli("export", "--out", out, "-e", "docs@v1")
    text = cli("export", "--out", out)
    assert "docs@v1" in text and "no: not public" in text and "source files of docs@v1: 1 files" in text
    assert text.index("source files:") < text.index("source files of docs@v1")
    cli("export", "--out", str(w.tmp / "b2"), "--no-sources")
    assert not (w.tmp / "b2" / "sources-need-a-newer-tpk.tar").exists()

    monkeypatch.setenv("TPK_STREAM_PREFIX", w.new_prefix)
    w.here("importer")
    db.ensure_schema(w.client, w.new_prefix)
    assert "source files loaded: docs@v1" in cli("import", out)
    assert _eventually(lambda: len(corpus.list_entries(w.client, prefix=w.new_prefix)) == 2)
    assert "code@v1: source files fetched" in cli("fetch-sources", "-e", "code@v1")
    assert "already here" in cli("fetch-sources", "-e", "code@v1")
    monkeypatch.setattr("tpk.fetch.clone_url", lambda g: str(w.tmp / "nothing" / g))
    w.here("third")
    assert "could not fetch code@v1" in cli("fetch-sources", "-e", "code@v1", code=1)
    cli("fetch-sources", "-e", "nope@v1", code=2)
