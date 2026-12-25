"""Security checks that need no API key, model download or network."""
import os
import sys
import tempfile
import types

import pytest
from pydantic import ValidationError

db_dir = tempfile.TemporaryDirectory()
os.environ.update(SECRET_KEY="t" * 32, GEMINI_API_KEY="test", DATABASE_URL=f"sqlite:///{db_dir.name}/test.db")

# The real search index loads an ML model on import; these tests only need to see what reaches it.
fake_vector = types.ModuleType("app.services.vector_service")


class FakeVectorService:
    async def similarity_search(self, query, k=5):
        return []


fake_vector.VectorService = FakeVectorService
sys.modules["app.services.vector_service"] = fake_vector

from fastapi.testclient import TestClient

from app.config import Settings
from app.database.connection import engine
from app.database.models import Base
from app.main import app
from app.routes import document_upload, legal_query

PASSWORD = "correct1horse"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    async def text(path):
        return "PRIVATE AGREEMENT"

    async def analysis(document_text, language):
        return {"analysis": "ok"}

    seen = []

    async def answer(query, language, document_context=None):
        seen.append(document_context)
        return {"response": "ok", "sources": [], "confidence": 0.0}

    monkeypatch.setattr(document_upload.ocr_service, "extract_text_from_pdf", text)
    monkeypatch.setattr(document_upload.ai_service, "analyze_legal_document", analysis)
    monkeypatch.setattr(legal_query.ai_service, "answer_legal_query", answer)
    test_client = TestClient(app)
    test_client.seen = seen
    yield test_client
    engine.dispose()


def login(client, name):
    body = {"username": name, "email": f"{name}@example.com", "password": PASSWORD}
    assert client.post("/api/v1/auth/register", json=body).status_code == 200
    token = client.post("/api/v1/auth/login", data={"username": name, "password": PASSWORD}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def upload(client, headers, filename="lease.pdf"):
    return client.post("/api/v1/documents/upload", headers=headers, files={"file": (filename, b"%PDF")})


def test_only_the_owner_can_use_a_document(client):
    owner, other = login(client, "owner"), login(client, "other")
    doc_id = upload(client, owner).json()["id"]
    ask = {"query": "what is this?", "document_id": doc_id}

    assert client.post("/api/v1/query/ask", json=ask).status_code == 401
    assert client.post("/api/v1/query/ask", json=ask, headers=other).status_code == 404
    assert client.get(f"/api/v1/documents/{doc_id}", headers=other).status_code == 404
    assert client.delete(f"/api/v1/documents/{doc_id}", headers=other).status_code == 404
    assert client.seen == []

    assert client.post("/api/v1/query/ask", json=ask, headers=owner).status_code == 200
    assert client.seen == ["PRIVATE AGREEMENT"]


def test_general_questions_still_work_logged_out(client):
    assert client.post("/api/v1/query/ask", json={"query": "What is Article 21?"}).status_code == 200


def test_upload_ignores_the_client_path_and_delete_removes_the_file(client, tmp_path):
    headers = login(client, "owner")
    response = upload(client, headers, "../../evil.pdf")
    assert response.status_code == 200
    saved = list((tmp_path / "uploads").iterdir())
    assert len(saved) == 1 and "evil" not in saved[0].name
    assert client.delete(f"/api/v1/documents/{response.json()['id']}", headers=headers).status_code == 200
    assert list((tmp_path / "uploads").iterdir()) == []


def test_uploads_never_reach_the_shared_index():
    assert not hasattr(document_upload, "vector_service")


def test_refusals_keep_their_status(client, monkeypatch):
    headers = login(client, "owner")
    assert client.post("/api/v1/auth/login", data={"username": "owner", "password": "wrong"}).status_code == 401
    assert upload(client, headers, "run.exe").status_code == 400
    monkeypatch.setattr(document_upload.settings, "MAX_FILE_SIZE", 1)
    assert upload(client, headers).status_code == 413
    weak = {"username": "weak", "email": "weak@example.com", "password": "123"}
    assert client.post("/api/v1/auth/register", json=weak).status_code == 400


@pytest.mark.parametrize("key", [None, "short"])
def test_app_refuses_a_missing_or_short_secret(monkeypatch, key):
    monkeypatch.delenv("SECRET_KEY")
    if key:
        monkeypatch.setenv("SECRET_KEY", key)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_other_websites_are_not_allowed(client):
    response = client.get("/api/v1/scenarios/list", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize("path", ["/", "/chat", "/documents"])
def test_pages_open(path):
    assert TestClient(app).get(path).status_code == 200
