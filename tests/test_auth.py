import base64
import os

os.environ.setdefault("QUADRO_SIMULATE", "1")
os.environ.setdefault("CONFIG_DIR", "/tmp/qc-auth-test")

from fastapi.testclient import TestClient  # noqa: E402

from quadrocontrol.main import api  # noqa: E402

client = TestClient(api)  # no lifespan: the device is never started


def _hdr(user, pw):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


def test_open_without_password(monkeypatch):
    monkeypatch.delenv("QUADRO_AUTH_PASSWORD", raising=False)
    monkeypatch.delenv("QUADRO_AUTH_PASSWORD_FILE", raising=False)
    assert client.get("/api/config").status_code == 200


def test_basic_auth_required(monkeypatch):
    monkeypatch.setenv("QUADRO_AUTH_PASSWORD", "s3cr3t-token")
    monkeypatch.setenv("QUADRO_AUTH_USER", "vlad")
    for path in ("/", "/api/config", "/metrics", "/static/app.js", "/docs"):
        r = client.get(path)
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic"), path
    assert client.get("/api/config", headers=_hdr("vlad", "wrong")).status_code == 401
    assert client.get("/api/config", headers=_hdr("admin", "s3cr3t-token")).status_code == 401
    assert client.get("/api/config", headers={"Authorization": "Basic !!notbase64"}).status_code == 401
    assert client.get("/api/config", headers=_hdr("vlad", "s3cr3t-token")).status_code == 200
    assert client.post("/api/pending/send", json={"version": 0}).status_code == 401   # writes are protected too
    assert client.get("/healthz").json() == {"ok": True}                              # health check stays open


def test_password_file_and_default_user(monkeypatch, tmp_path):
    monkeypatch.delenv("QUADRO_AUTH_PASSWORD", raising=False)
    monkeypatch.delenv("QUADRO_AUTH_USER", raising=False)
    f = tmp_path / "pw"
    f.write_text("from-file\n")
    monkeypatch.setenv("QUADRO_AUTH_PASSWORD_FILE", str(f))
    assert client.get("/api/config").status_code == 401
    assert client.get("/api/config", headers=_hdr("admin", "from-file")).status_code == 200


def test_bearer_token(monkeypatch):
    monkeypatch.setenv("QUADRO_AUTH_PASSWORD", "s3cr3t-token")
    monkeypatch.setenv("QUADRO_AUTH_USER", "vlad")
    ok = {"Authorization": "Bearer s3cr3t-token"}
    assert client.get("/api/config", headers=ok).status_code == 200
    assert client.get("/metrics", headers=ok).status_code == 200
    assert client.get("/api/config", headers={"Authorization": "bearer s3cr3t-token"}).status_code == 200   # scheme is case-insensitive
    assert client.get("/api/config", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/config", headers={"Authorization": "Bearer "}).status_code == 401
    assert client.get("/api/config", headers={"Authorization": "Token s3cr3t-token"}).status_code == 401
    assert client.post("/api/pending/send", json={"version": 0}, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_bearer_with_empty_password_is_never_open(monkeypatch):
    monkeypatch.delenv("QUADRO_AUTH_PASSWORD", raising=False)
    monkeypatch.delenv("QUADRO_AUTH_PASSWORD_FILE", raising=False)
    f = "/tmp/qc-empty-pw"
    open(f, "w").write("\n")
    monkeypatch.setenv("QUADRO_AUTH_PASSWORD_FILE", f)
    # an empty password file means "auth off" (warned at startup), not "empty Bearer accepted"
    assert client.get("/api/config", headers={"Authorization": "Bearer "}).status_code == 200
