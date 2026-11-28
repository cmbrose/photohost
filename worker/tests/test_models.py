import sys
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from contracts.constants import (
    FACE_DETECTOR_FILENAME, FACE_MODEL_DIRECTORY, FACE_RECOGNIZER_FILENAME, IMAGE_CHECKPOINT_FILENAME,
)
from worker.models import Models


@pytest.mark.parametrize(("device", "expected_index"), [("cuda", 3), ("cuda:1", 1)])
def test_siglip_cuda_memory_limit_uses_device_index(tmp_path, monkeypatch, device, expected_index):
    models_dir = tmp_path / "models"
    (models_dir / "siglip" / "tokenizer").mkdir(parents=True)
    (models_dir / IMAGE_CHECKPOINT_FILENAME).touch()
    limits = []
    cuda = SimpleNamespace(
        is_available=lambda: False,
        get_device_properties=lambda _: SimpleNamespace(total_memory=8 * 1024**3),
        current_device=lambda: 3,
        set_per_process_memory_fraction=lambda fraction, index: limits.append((fraction, index)),
    )
    torch = SimpleNamespace(
        cuda=cuda,
        device=lambda value: SimpleNamespace(index=int(value.split(":")[1]) if ":" in value else None),
    )
    model = SimpleNamespace(context_length=64, eval=lambda: None)
    open_clip = SimpleNamespace(create_model_and_transforms=lambda *args, **kwargs: (model, None, None))
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "open_clip", open_clip)
    monkeypatch.setitem(sys.modules, "open_clip.tokenizer", SimpleNamespace(HFTokenizer=lambda *args, **kwargs: None))

    Models(tmp_path, device=device)._siglip()

    assert limits == [(0.5, expected_index)]


def test_classify_is_relative_and_background_keeps_unmatched_photos_uncategorized(tmp_path, monkeypatch):
    import contextlib
    import numpy as np
    axes = {"dog": 0, "car": 1, "a photo": 2, "a picture": 2, "an image": 2}
    model = SimpleNamespace(
        logit_scale=SimpleNamespace(exp=lambda: SimpleNamespace(item=lambda: 100.0)),
        encode_text=lambda prompts: SimpleNamespace(float=lambda: SimpleNamespace(cpu=lambda: SimpleNamespace(
            numpy=lambda: np.stack([np.eye(768)[axes[p]] for p in prompts])))))
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(inference_mode=contextlib.nullcontext))
    models = Models(tmp_path)
    models.kind, models.model = "siglip:cpu", model
    models.tokenizer = lambda prompts: SimpleNamespace(to=lambda device: prompts)
    labels = [{"id": 1, "prompts": ["dog"]}, {"id": 2, "prompts": ["car"]}]

    dog = models.classify(np.eye(768)[0] * .3 + np.eye(768)[2] * .2, labels)
    assert dog[1] > .5 and dog[2] < .01
    both = models.classify(np.eye(768)[0] * .3 + np.eye(768)[1] * .3 + np.eye(768)[2] * .2, labels)
    assert both[1] > .95 and both[2] > .95
    assert models.classify(np.eye(768)[0] * .3 + np.eye(768)[2] * .2, labels[:1])[1] == dog[1]
    unmatched = models.classify(np.eye(768)[2], labels)
    assert max(unmatched.values()) < .01


@pytest.mark.parametrize("fallback", [False, True])
def test_cuda_faces_require_actual_recognition_session(store, monkeypatch, fallback):
    root, _, db, worker, add, _ = store
    directory = root / "models" / FACE_MODEL_DIRECTORY
    directory.mkdir(parents=True)
    for name in (FACE_DETECTOR_FILENAME, FACE_RECOGNIZER_FILENAME):
        (directory / name).write_bytes(b"test-only-injected-model")
    inference = []
    class Detector:
        def setInputSize(self, size):
            assert size == (96, 64)

        def detect(self, image):
            inference.append("called")
            return 1, None

    def create_session(path, providers, provider_options):
        assert providers == ["CUDAExecutionProvider", "CPUExecutionProvider"]
        assert provider_options[0]["gpu_mem_limit"] == 4 * 1024**3
        active = ["CPUExecutionProvider"] if fallback else providers
        return SimpleNamespace(get_providers=lambda: active)

    monkeypatch.setitem(sys.modules, "cv2", SimpleNamespace(FaceDetectorYN=SimpleNamespace(create=lambda *args: Detector())))
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(InferenceSession=create_session))
    monkeypatch.setitem(sys.modules, "insightface", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "insightface.model_zoo", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "insightface.model_zoo.arcface_onnx",
                        SimpleNamespace(ArcFaceONNX=lambda *args, **kwargs: SimpleNamespace(input_size=(112, 112))))
    monkeypatch.setitem(sys.modules, "insightface.utils", SimpleNamespace(face_align=SimpleNamespace()))
    photo, _ = add()
    worker.models = Models(root, device="cuda")
    outcome = worker.run_stage(photo, "faces")
    if fallback:
        assert outcome == "failed"
        error = db.execute("SELECT error FROM stage_runs WHERE photo_id=? AND stage='faces'", (photo,)).fetchone()[0]
        assert "CUDAExecutionProvider" in error
        assert not inference
        assert worker.models.model is None
    else:
        assert outcome == "done"
        assert inference == ["called"]


def test_face_boxes_and_landmarks_follow_resized_image(tmp_path, monkeypatch):
    landmarks = np.array([150, 100, 250, 100, 200, 130, 170, 160, 230, 160])
    detected = np.array([[128, 64, 256, 128, *landmarks, .95],
                         [1200, 600, 200, 100, *landmarks, .9]])
    captured = []

    class Detector:
        def setInputSize(self, size):
            assert size == (1280, 640)

        def detect(self, image):
            assert tuple(image[0, 0]) == (3, 2, 1)
            return 1, detected

    def resize(image, size, interpolation):
        return np.broadcast_to(image[0, 0], (size[1], size[0], 3)).copy()

    def align(frame, landmark, image_size):
        captured.append((landmark.copy(), image_size))
        return frame

    monkeypatch.setitem(sys.modules, "cv2", SimpleNamespace(resize=resize, INTER_AREA=3))
    monkeypatch.setitem(sys.modules, "insightface", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "insightface.utils", SimpleNamespace(face_align=SimpleNamespace(norm_crop=align)))
    models = Models(tmp_path)
    models.kind = "faces"
    models.face_detector = Detector()
    models.model = SimpleNamespace(input_size=(112, 112), get_feat=lambda frame: np.ones((1, 512)))

    faces = models.faces(Image.new("RGB", (2560, 1280), (1, 2, 3)))

    assert [(f["x"], f["y"], f["w"], f["h"]) for f in faces] == [
        (.1, .1, .2, .2), (.9375, .9375, .0625, .0625)]
    assert np.array_equal(captured[0][0], landmarks.reshape(5, 2))
    assert captured[0][1] == 112
    assert all(f["embedding"].shape == (512,) and np.isclose(np.linalg.norm(f["embedding"]), 1) for f in faces)
