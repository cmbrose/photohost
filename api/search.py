"""Local-only SigLIP text encoding; never downloads a model during a request."""

import json
import os
import re
from pathlib import Path
from threading import Lock

from contracts.constants import IMAGE_CHECKPOINT_FILENAME, IMAGE_DIM, IMAGE_MODEL, IMAGE_TOKENIZER, IMAGE_TRANSFORM
from contracts.store import data_root


class ModelUnavailable(RuntimeError):
    pass


def parse_people_query(query, people):
    """Resolve mentions against visible people, keeping non-mention search text."""
    names = {}
    spellings = []
    for person in people:
        names.setdefault(person["name"].casefold(), []).append(person["id"])
        spellings.append(person["name"])
    person_ids = set()
    text = []
    position = 0
    while match := re.search(r"(?<!\S)@", query[position:]):
        start = position + match.start()
        text.append(query[position:start])
        tail = query[start + 1:]
        if tail.startswith('"'):
            try:
                name, length = json.JSONDecoder().raw_decode(tail)
            except json.JSONDecodeError as exc:
                raise ValueError('Close person names with a double quote, for example @"Taylor Smith".') from exc
            end = start + 1 + length
            if end < len(query) and not query[end].isspace():
                raise ValueError("Separate person mentions and search text with spaces.")
        else:
            matches = [name for name in spellings if tail[:len(name)].casefold() == name.casefold()
                       and (len(tail) == len(name) or tail[len(name)].isspace())]
            if not matches:
                raise ValueError("Unknown person mention. Choose a name from the search suggestions.")
            name = max(matches, key=len)
            end = start + 1 + len(name)
        ids = names.get(name.casefold(), [])
        if not ids:
            raise ValueError("Unknown person mention. Choose a name from the search suggestions.")
        if len(ids) != 1:
            raise ValueError(f'More than one person is named "{name}". Rename them in People to distinguish them.')
        person_ids.add(ids[0])
        text.append(" ")
        position = end
    text.append(query[position:])
    return " ".join("".join(text).split()), sorted(person_ids)


class TextEncoder:
    def __init__(self):
        self._model = None
        self._tokenizer = None
        self._lock = Lock()

    @staticmethod
    def _model_paths():
        checkpoint = Path(os.environ.get(
            "PHOTOHOST_SIGLIP_CHECKPOINT",
            str(data_root() / "models" / IMAGE_CHECKPOINT_FILENAME),
        ))
        if not checkpoint.is_file():
            raise ModelUnavailable(f"SigLIP text model is not installed at {checkpoint}. Install the explicit model bundle to enable semantic search.")
        tokenizer_path = data_root() / "models" / "siglip" / "tokenizer"
        if not tokenizer_path.is_dir():
            raise ModelUnavailable("The local SigLIP tokenizer is missing. Install the explicit model bundle to enable semantic search.")
        return checkpoint, tokenizer_path

    def warm(self) -> None:
        """Load the model and run one encoding so the first real search does not pay for it."""
        # Checked first so a library without the model never imports torch just to warm up.
        self._model_paths()
        self._encode("photo", only_if_cold=True)

    def __call__(self, text: str) -> list[float]:
        return self._encode(text)

    def _encode(self, text: str, only_if_cold: bool = False) -> list[float] | None:
        with self._lock:
            if only_if_cold and self._model is not None:
                return None
            try:
                os.environ["HF_HUB_OFFLINE"] = "1"
                os.environ["TRANSFORMERS_OFFLINE"] = "1"
                import torch
                import open_clip
                from open_clip.tokenizer import HFTokenizer

                if self._model is None:
                    checkpoint, tokenizer_path = self._model_paths()
                    torch.set_num_threads(max(1, int(os.environ.get("PHOTOHOST_TEXT_THREADS", "2"))))
                    self._model = open_clip.create_model_and_transforms(
                        IMAGE_MODEL, pretrained=str(checkpoint), device="cpu", **IMAGE_TRANSFORM
                    )[0].eval()
                    self._tokenizer = HFTokenizer(str(tokenizer_path), context_length=self._model.context_length,
                                                  **IMAGE_TOKENIZER)
                with torch.inference_mode():
                    result = self._model.encode_text(self._tokenizer([text]), normalize=True)[0].float().cpu().tolist()
                if len(result) != IMAGE_DIM:
                    raise ModelUnavailable("Installed SigLIP model has the wrong embedding dimensions.")
                return result
            except ModelUnavailable:
                raise
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                raise ModelUnavailable(f"Local SigLIP text encoder unavailable: {exc}") from exc
