from fastapi.testclient import TestClient

from api.app import create_app


def test_tailnet_hostname_preserves_host_and_origin_guards(tmp_path, monkeypatch):
    host = "photos.example.ts.net"
    monkeypatch.setenv("PHOTOHOST_ALLOWED_HOSTS", f"localhost,127.0.0.1,::1,{host}")
    (tmp_path / "index.html").write_text("PhotoHost", encoding="utf-8")
    client = TestClient(create_app(frontend=tmp_path), base_url=f"https://{host}")

    assert client.get("/photos/").status_code == 200
    assert client.post("/photos/api/not-real", headers={"origin": f"https://{host}"}).status_code == 405
    assert client.post("/photos/api/not-real", headers={"origin": "https://evil.example"}).status_code == 403
    assert client.get("/photos/", headers={"host": "other.example.ts.net"}).status_code == 421
