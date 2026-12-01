"""HTTP rehearsal with isolated tenant fixtures and disabled external adapters."""
from io import BytesIO
from types import SimpleNamespace
import wave
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules import file_uploads, portal_operations, portal_session, release_drafts
from test_self_service_auth import _FakeSupabase, _Query


class _OrderedQuery(_Query):
    def order(self, *_args, **_kwargs):
        return self


class _SyntheticStore(_FakeSupabase):
    def table(self, name):
        return _OrderedQuery(self, name)


def test_two_workspaces_keep_portal_projects_and_draft_edits_separate(monkeypatch):
    db = _SyntheticStore()
    monkeypatch.setattr(portal_session.settings, "INTERNAL_ADMIN_TOKEN", "synthetic-ci-only")
    for module in (portal_session, portal_operations, release_drafts):
        monkeypatch.setattr(module, "supabase", db)
    monkeypatch.setattr(portal_operations, "get_workflow_settings", lambda *_: {})
    monkeypatch.setattr(portal_operations, "_invite_items", lambda _: [])
    monkeypatch.setattr(portal_operations, "automation_workspace_status", lambda _: {"enabled": False})
    monkeypatch.setattr(release_drafts, "_maybe_send_first_stage_completion_email", lambda row: row["meta"])

    stored_files, registered = {}, []

    def store(bucket):
        def upload(path, content, _options):
            assert (bucket, path) not in stored_files
            stored_files[bucket, path] = content
        return SimpleNamespace(upload=upload)

    monkeypatch.setattr(file_uploads, "supabase", SimpleNamespace(storage=SimpleNamespace(from_=store)))
    monkeypatch.setattr(file_uploads, "register_asset", lambda **asset: registered.append(asset))
    audio = BytesIO()
    with wave.open(audio, "wb") as sample:
        sample.setnchannels(1)
        sample.setsampwidth(2)
        sample.setframerate(8000)
        sample.writeframes(b"\x00" * 160)

    app = FastAPI()
    app.include_router(portal_operations.router)
    app.include_router(release_drafts.router)
    app.include_router(file_uploads.router)
    client = TestClient(app)
    sectors = {"qa-norte": "Atlas Lunar", "qa-sul": "Mapa de Cristal"}
    refs = {}
    for slug, title in sectors.items():
        actor, session = str(uuid4()), str(uuid4())
        db.tables["workspaces"].append({"slug": slug})
        db.tables["workspace_users"].append({"workspace_slug": slug, "user_id": actor})
        db.tables["portal_sessions"].append({
            "session_id": session, "user_id": actor, "workspace_slug": slug,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        })
        db.tables.setdefault("submissions", []).append({
            "id": str(uuid4()), "client_slug": slug, "release_title": title,
            "artist_name": "Pessoa Fictícia", "payload": {},
        })
        token = portal_session.issue_portal_token(slug, user_id=actor, session_id=session)
        response = client.post("/release-drafts/save", json={
            "workspace_slug": slug, "values": {"release_title": title}, "current_step": "intro",
        })
        assert response.status_code == 200
        ref = response.json()["draft_token"]
        upload = client.post("/uploads", data={
            "workspace_slug": slug, "draft_token": ref, "kind": "audio",
        }, files={"file": ("silencio-qa.wav", audio.getvalue(), "audio/wav")})
        assert upload.status_code == 200
        asset = upload.json()
        assert asset["storage_path"].startswith(f"{slug}/drafts/{ref}/")
        assert stored_files[asset["storage_bucket"], asset["storage_path"]] == audio.getvalue()
        response = client.post("/release-drafts/save", json={
            "draft_token": ref, "workspace_slug": slug,
            "values": {"release_title": f"{title} revisado", "synthetic_file": asset["storage_path"]},
        })
        assert response.status_code == 200 and response.json()["draft_token"] == ref
        refs[slug] = token, ref

    assert len(db.tables["release_intake_drafts"]) == len(stored_files) == 2
    assert {asset["workspace_slug"] for asset in registered} == set(sectors)
    for slug, title in sectors.items():
        token, ref = refs[slug]
        route = f"/workspaces/{slug}/portal-data"
        foreign = next(key for key in refs if key != slug)
        assert client.get(route).status_code == 401
        assert client.get(route, headers={"x-portal-token": refs[foreign][0]}).status_code == 401
        portal = client.get(route, headers={"x-portal-token": token})
        assert portal.status_code == 200
        assert [project["title"] for project in portal.json()["projects"]] == [title]
        draft = client.get(f"/release-drafts/{ref}")
        assert draft.json()["data"]["workspace_slug"] == slug
        assert draft.json()["data"]["values"]["release_title"] == f"{title} revisado"
        assert draft.json()["data"]["values"]["synthetic_file"].startswith(f"{slug}/drafts/{ref}/")
