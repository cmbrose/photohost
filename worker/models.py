import gc
import os
from pathlib import Path

import numpy as np

from contracts.constants import (
    FACE_DETECTOR_FILENAME, FACE_DIM, FACE_MODEL_DIRECTORY, FACE_RECOGNIZER_FILENAME, FACE_VERSION,
    IMAGE_CHECKPOINT_FILENAME, IMAGE_DIM, IMAGE_MODEL, IMAGE_PRETRAINED, IMAGE_TOKENIZER, IMAGE_TRANSFORM,
)

IMAGE_VERSION = f"{IMAGE_MODEL}:{IMAGE_PRETRAINED}:2"
CLASSIFY_VERSION = "multilabel-background:2"
# Each label competes only with generic captions, not with other categories.
BACKGROUND_PROMPTS = ("a photo", "a picture", "an image")


def vector(value, dimensions):
    result = np.asarray(value, dtype="<f4").reshape(-1)
    length = np.linalg.norm(result.astype(np.float64))
    if len(result) != dimensions or not np.isfinite(result).all() or not np.isfinite(length) or length <= 0:
        raise ValueError(f"Expected a finite nonzero {dimensions}-dimensional embedding")
    return (result / length).astype("<f4")


class Models:
    """Only explicit provisioning may access the network; one resident model."""

    def __init__(self, root, device="cpu", vram_gb=4):
        self.root = Path(root) / "models"
        self.device = device
        self.vram_gb = vram_gb
        self.kind = None
        self.model = None
        self.face_detector = None
        self.preprocess = self.tokenizer = None
        self.text_cache = {}

    def release(self):
        self.model = self.preprocess = self.tokenizer = None
        self.face_detector = None
        self.text_cache.clear()
        self.kind = None
        gc.collect()
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except ImportError:
            pass

    def _siglip(self, device=None):
        device = device or self.device
        if self.kind == f"siglip:{device}":
            return
        self.release()
        checkpoint = self.root / IMAGE_CHECKPOINT_FILENAME
        tokenizer = self.root / "siglip" / "tokenizer"
        if not checkpoint.is_file() or not tokenizer.is_dir():
            raise RuntimeError("SigLIP model missing; run python -m worker.provision siglip")
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        try:
            import open_clip
            import torch
            from open_clip.tokenizer import HFTokenizer
            if device.startswith("cuda"):
                index = torch.device(device).index
                index = torch.cuda.current_device() if index is None else index
                total = torch.cuda.get_device_properties(index).total_memory
                torch.cuda.set_per_process_memory_fraction(min(1.0, self.vram_gb * 1024**3 / total), index)
            self.model, _, self.preprocess = open_clip.create_model_and_transforms(
                IMAGE_MODEL, pretrained=str(checkpoint), device=device, **IMAGE_TRANSFORM)
            self.model.eval()
            self.tokenizer = HFTokenizer(str(tokenizer), context_length=self.model.context_length, **IMAGE_TOKENIZER)
            self.kind = f"siglip:{device}"
        except (ImportError, OSError) as exc:
            self.release()
            raise RuntimeError("SigLIP requires the ml extra and provisioned local weights") from exc

    def embed(self, image):
        self._siglip()
        import torch
        with torch.inference_mode():
            result = self.model.encode_image(self.preprocess(image).unsqueeze(0).to(self.device))
        return vector(result[0].float().cpu().numpy(), IMAGE_DIM)

    def _text(self, prompts):
        key = tuple(prompts)
        if key not in self.text_cache:
            import torch
            with torch.inference_mode():
                texts = self.model.encode_text(self.tokenizer(list(prompts)).to("cpu")).float().cpu().numpy()
            self.text_cache[key] = vector(np.mean([vector(t, IMAGE_DIM) for t in texts], axis=0), IMAGE_DIM)
        return self.text_cache[key]

    def classify(self, embedding, labels):
        """Independent label probabilities relative to generic captions.

        Raw SigLIP sigmoid scores are tiny for zero-shot prompts, so a fixed cutoff
        on them selects nothing; a softmax at the model's temperature is usable.
        """
        self._siglip(device="cpu")
        if not labels:
            return {}
        scale = float(self.model.logit_scale.exp().item())
        texts = [self._text(label["prompts"]) for label in labels]
        texts += [self._text((prompt,)) for prompt in BACKGROUND_PROMPTS]
        logits = scale * (np.stack(texts) @ np.asarray(embedding, dtype=np.float64))
        background = logits[len(labels):]
        probabilities = {}
        for index, label in enumerate(labels):
            alternatives = np.concatenate(([logits[index]], background))
            weights = np.exp(alternatives - alternatives.max())
            probabilities[label["id"]] = float(weights[0] / weights.sum())
        return probabilities

    def faces(self, image):
        if self.kind != "faces":
            self.release()
            directory = self.root / FACE_MODEL_DIRECTORY
            detector_path = directory / FACE_DETECTOR_FILENAME
            recognizer_path = directory / FACE_RECOGNIZER_FILENAME
            if not detector_path.is_file() or not recognizer_path.is_file():
                raise RuntimeError("Face models missing; run python -m worker.provision faces")
            try:
                os.environ["NO_ALBUMENTATIONS_UPDATE"] = "1"
                import cv2
                import onnxruntime
                from insightface.model_zoo.arcface_onnx import ArcFaceONNX
                providers = ["CUDAExecutionProvider", "CPUExecutionProvider"] if self.device.startswith("cuda") else ["CPUExecutionProvider"]
                provider_options = ([{"gpu_mem_limit": int(self.vram_gb * 1024**3),
                                      "device_id": int(self.device.partition(":")[2] or 0)}, {}]
                                    if self.device.startswith("cuda") else [{}])
                detector = cv2.FaceDetectorYN.create(str(detector_path), "", (640, 640), .8, .3, 5000)
                session = onnxruntime.InferenceSession(
                    str(recognizer_path), providers=providers, provider_options=provider_options)
                if self.device.startswith("cuda") and "CUDAExecutionProvider" not in session.get_providers():
                    raise RuntimeError(
                        "CUDA requested but face recognition initialized without CUDAExecutionProvider; "
                        "check ONNX Runtime CUDA/cuDNN libraries")
                self.model = ArcFaceONNX(str(recognizer_path), session=session)
                self.face_detector = detector
                self.kind = "faces"
            except (ImportError, OSError) as exc:
                self.release()
                raise RuntimeError(
                    f"Face inference unavailable on {self.device}: {exc}; requires ml extra and local face models"
                ) from exc
        import cv2
        from insightface.utils import face_align

        width, height = image.size
        frame = np.ascontiguousarray(np.asarray(image)[:, :, ::-1])
        scale = min(1.0, 1280 / max(width, height))
        if scale < 1:
            frame = cv2.resize(frame, (max(1, round(width * scale)), max(1, round(height * scale))),
                               interpolation=cv2.INTER_AREA)
        height, width = frame.shape[:2]
        self.face_detector.setInputSize((width, height))
        detections = self.face_detector.detect(frame)[1]
        result = []
        for face in detections if detections is not None else ():
            if not np.isfinite(face).all():
                raise ValueError("Face detector returned non-finite coordinates")
            x, y, w, h = face[:4]
            x1, y1, x2, y2 = np.clip([x, y, x + w, y + h], [0, 0, 0, 0], [width, height, width, height])
            if x2 <= x1 or y2 <= y1:
                continue
            aligned = face_align.norm_crop(frame, landmark=np.asarray(face[4:14]).reshape(5, 2),
                                           image_size=self.model.input_size[0])
            result.append(dict(x=float(x1 / width), y=float(y1 / height),
                               w=float((x2 - x1) / width), h=float((y2 - y1) / height),
                               det_score=float(face[14]),
                               embedding=vector(self.model.get_feat(aligned), FACE_DIM)))
        return sorted(result, key=lambda row: (row["x"], row["y"]))
