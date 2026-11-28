import hashlib
import io

import pytest

from worker import provision


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def served(monkeypatch):
    """Serve fixed bytes per URL instead of touching the network."""
    content = {}
    requested = []

    def urlopen(url, timeout):
        requested.append(url)
        return io.BytesIO(content[url])

    monkeypatch.setattr(provision.urllib.request, "urlopen", urlopen)
    return content, requested


def test_siglip_installs_pinned_safetensors_and_tokenizer(store, served, monkeypatch):
    root, *_ = store
    content, requested = served
    weights = b"weights"
    monkeypatch.setattr(provision, "SIGLIP_WEIGHTS", ("open_clip_model.safetensors", sha(weights)))
    monkeypatch.setattr(provision, "SIGLIP_TOKENIZER", {"tokenizer.json": sha(b"{}")})
    content[provision.huggingface_url("open_clip_model.safetensors")] = weights
    content[provision.huggingface_url("tokenizer.json")] = b"{}"
    provision.main(["siglip", "--root", str(root)])
    assert (root / "models" / "siglip.safetensors").read_bytes() == weights
    assert (root / "models" / "siglip" / "tokenizer" / "tokenizer.json").read_bytes() == b"{}"
    assert all(f"/resolve/{provision.SIGLIP_REVISION}/" in url for url in requested)


def test_digest_mismatch_installs_nothing(store, served, monkeypatch):
    root, *_ = store
    content, _ = served
    monkeypatch.setattr(provision, "SIGLIP_WEIGHTS", ("open_clip_model.safetensors", sha(b"expected")))
    content[provision.huggingface_url("open_clip_model.safetensors")] = b"tampered"
    with pytest.raises(provision.IntegrityError):
        provision.provision_siglip(root)
    assert not list((root / "models").glob("siglip*"))


def test_face_provision_verifies_downloads_and_reuses_valid_files(store, served, monkeypatch):
    root, *_ = store
    content, requested = served
    content["https://example.test/face"] = b"test-face-model"
    monkeypatch.setattr(provision, "FACE_WEIGHTS",
                        (("face.onnx", "https://example.test/face", sha(b"test-face-model")),))
    provision.provision_faces(root)
    provision.provision_faces(root)
    assert requested == ["https://example.test/face"]
    assert (root / "models" / provision.FACE_MODEL_DIRECTORY / "face.onnx").read_bytes() == b"test-face-model"


def test_face_provision_does_not_replace_weights_on_hash_mismatch(store, served, monkeypatch):
    root, *_ = store
    content, _ = served
    directory = root / "models" / provision.FACE_MODEL_DIRECTORY
    directory.mkdir(parents=True)
    target = directory / "face.onnx"
    target.write_bytes(b"existing")
    content["https://example.test/face"] = b"incorrect"
    monkeypatch.setattr(provision, "FACE_WEIGHTS", (("face.onnx", "https://example.test/face", "0" * 64),))
    with pytest.raises(provision.IntegrityError):
        provision.provision_faces(root)
    assert target.read_bytes() == b"existing"
    assert not (directory / "face.onnx.partial").exists()