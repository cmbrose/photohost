SCHEMA_VERSION = 33
DUPLICATE_SHADOW_VERSION = "same-capture:1"
IMAGE_MODEL = "ViT-B-16-SigLIP"
IMAGE_PRETRAINED = "webli"
IMAGE_DIM = 768
IMAGE_CHECKPOINT_FILENAME = "siglip.safetensors"
# A local checkpoint path bypasses open_clip's pretrained config, so SigLIP's
# preprocessing and tokenizer cleaning must be supplied explicitly.
IMAGE_TRANSFORM = dict(image_mean=(0.5, 0.5, 0.5), image_std=(0.5, 0.5, 0.5),
                       image_interpolation="bicubic", image_resize_mode="squash")
IMAGE_TOKENIZER = dict(clean="canonicalize")
FACE_MODEL = "yunet2023mar-arcface100"
FACE_VERSION = f"{FACE_MODEL}:1"
FACE_MODEL_DIRECTORY = "faces"
FACE_DETECTOR_FILENAME = "face_detection_yunet_2023mar.onnx"
FACE_RECOGNIZER_FILENAME = "arcfaceresnet100-8.onnx"
FACE_DIM = 512
STAGES = ("metadata", "thumbs", "geocode", "phash", "embed", "faces", "classify", "group")
THUMBNAIL_SIZES = (256, 1600)
