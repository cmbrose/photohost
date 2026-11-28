import pytest


@pytest.fixture(autouse=True)
def _test_client_host(monkeypatch):
    # Starlette's TestClient sends Host: testserver; production defaults stay loopback-only.
    monkeypatch.setenv("PHOTOHOST_ALLOWED_HOSTS", "testserver,localhost,127.0.0.1,::1")
    # Tests that cover the startup face-check prewarm enable it explicitly.
    monkeypatch.setenv("PHOTOHOST_FACE_CHECK_PREWARM", "0")
