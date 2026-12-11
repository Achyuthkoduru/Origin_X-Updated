"""
OriginX detectors v2 (by Team CSM KINGS)

Evidence is fused in tiers, strongest first:
  Tier 1  Cryptographic / declared provenance : C2PA Content Credentials
  Tier 2  Embedded watermarks                 : invisible-watermark (known payloads),
                                                Meta AudioSeal, hidden-Unicode markers
  Tier 3  Declared metadata                   : EXIF / PNG text / XMP / audio tags
  Tier 4  Statistical models                  : your PyTorch detectors + NLP model +
                                                weak forensic heuristics, combined in
                                                logit space (not a plain average)

A missing watermark is NOT evidence of authenticity, so "no watermark found" never
produces a confident "human" verdict by itself.
"""
import hashlib
import io
import json
import math
import os
import re
import tempfile
import time
import threading
import unicodedata
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

import cv2
import librosa
import numpy as np
import torch
from PIL import Image, ImageFilter, ImageOps
from torchvision import transforms

Image.MAX_IMAGE_PIXELS = 120_000_000  # decompression-bomb guard

# --- Optional libraries -------------------------------------------------------
try:
    import c2pa
    HAS_C2PA = True
except ImportError:
    HAS_C2PA = False

try:
    from google import genai
    from google.genai import types as genai_types
    HAS_GENAI = True
except ImportError:
    HAS_GENAI = False
    genai_types = None

try:  # optional offline OCR engines (pip install rapidocr-onnxruntime / pytesseract)
    from rapidocr_onnxruntime import RapidOCR
    HAS_RAPIDOCR = True
except ImportError:
    HAS_RAPIDOCR = False

try:
    import pytesseract
    HAS_PYTESSERACT = True
except ImportError:
    HAS_PYTESSERACT = False

try:
    from transformers import (
        AutoFeatureExtractor,
        AutoImageProcessor,
        AutoModelForAudioClassification,
        AutoModelForImageClassification,
        AutoModelForSequenceClassification,
        AutoTokenizer,
    )
    HAS_TRANSFORMERS = True
except ImportError:
    HAS_TRANSFORMERS = False

try:
    from audioseal import AudioSeal
    HAS_AUDIOSEAL = True
except ImportError:
    HAS_AUDIOSEAL = False

try:
    from imwatermark import WatermarkDecoder
    HAS_IMWATERMARK = True
except ImportError:
    HAS_IMWATERMARK = False

try:
    import mutagen
    HAS_MUTAGEN = True
except ImportError:
    HAS_MUTAGEN = False

try:
    from models import AudioDeepfakeDetector, ImageDeepfakeDetector, VideoDeepfakeDetector
    HAS_LOCAL_MODELS = True
except ImportError:
    HAS_LOCAL_MODELS = False

# --- Config -------------------------------------------------------------------
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_TORCH = os.getenv("ENABLE_LOCAL_TORCH", "1") != "0"          # respects generate_env.py
GEMINI_OPINION = os.getenv("ENABLE_GEMINI_AI_CHECK", "0") == "1"   # off by default: uploads media to Google
AUDIOSEAL_THRESHOLD = float(os.getenv("AUDIOSEAL_THRESHOLD", "0.70"))

# Pretrained detectors used when you have no trained .pth weights of your own.
# NOTE: the default image models are licensed non-commercial (cc-by-nc). Override via .env.
HF_ENABLED = LOCAL_TORCH and os.getenv("ENABLE_HF_DETECTORS", "1") != "0"
IMAGE_HF_MODELS = os.getenv("IMAGE_HF_MODELS", "Smogy/SMOGY-Ai-images-detector,Organika/sdxl-detector")
AUDIO_HF_MODEL = os.getenv("AUDIO_HF_MODEL", "MelodyMachine/Deepfake-audio-detection-V2")

_LOCK = threading.Lock()
_POOL = ThreadPoolExecutor(max_workers=4)
_TEXT_CACHE: Dict[str, Any] = {"loaded": False, "tok": None, "model": None, "name": ""}
_MODEL_CACHE: Dict[str, Any] = {"loaded": False, "img": None, "vid": None, "aud": None}
_AUDIOSEAL_CACHE: Dict[str, Any] = {"loaded": False, "det": None}
_HF: Dict[str, Any] = {}

IMG_TRANSFORM = transforms.Compose([
    transforms.Resize((224, 224)),
    transforms.ToTensor(),
    transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
])


# ==============================================================================
# Shared helpers
# ==============================================================================

def _logit(p: float) -> float:
    p = min(max(p, 0.01), 0.99)
    return math.log(p / (1.0 - p))


def _fuse(items: List[Tuple[float, float]]) -> float:
    """Weighted log-odds fusion of (ai_probability 0-1, reliability weight) pairs."""
    if not items:
        return 0.5
    z = sum(w * _logit(p) for p, w in items)
    return 1.0 / (1.0 + math.exp(-z))


def _verdict(p: float, label: str, human_label: str) -> str:
    if p >= 0.80:
        return f"Likely AI-Generated ({label})"
    if p >= 0.60:
        return f"Possibly AI-Generated ({label})"
    if p > 0.40:
        return "Uncertain / Mixed Signals"
    return human_label


def _result(modality: str, filename: str, p: float, mode: str, verdict: str, signals: List[str],
            wm_detected: bool = False, wm_type: str = "None", generator: str = "",
            inconclusive: bool = False, **extra: Any) -> Dict[str, Any]:
    ai = round(max(0.0, min(1.0, p)) * 100.0, 1)
    human = round(100.0 - ai, 1)
    if inconclusive:
        level = "inconclusive"
    elif wm_detected:
        level = "ai_verified"
    elif p >= 0.80:
        level = "likely_ai"
    elif p >= 0.60:
        level = "possibly_ai"
    elif p > 0.40:
        level = "uncertain"
    else:
        level = "likely_human"
    out = {
        "modality": modality,
        "filename": filename,
        "verdict": verdict,
        "ai_probability": ai,
        "human_probability": human,
        "confidence": max(ai, human),
        "watermark_detected": bool(wm_detected),
        "watermark_type": wm_type if wm_detected else "None",
        "ai_generator": generator,
        # Frontend: show "Authentic" ONLY for likely_human; show "Inconclusive" for inconclusive.
        "verdict_level": level,
        "reliable": not inconclusive,
        "signals": [f"Detection Mode: {mode}"] + signals,
    }
    out.update(extra)
    return out


def _write_tmp(data: bytes, filename: str, default_ext: str) -> str:
    # Trust the file's real content over its (often wrong / missing) extension.
    ext = _sniff_ext(data) or os.path.splitext(filename or "")[1] or default_ext
    with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
        tmp.write(data)
        return tmp.name


def _rm(path: Optional[str]) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _get_genai_client():
    key = os.getenv("GEMINI_API_KEY")
    if HAS_GENAI and key and key != "your_gemini_api_key_here":
        return genai.Client(api_key=key)
    return None


# ==============================================================================
# Model loading (thread-safe, cached, per-model so one failure doesn't kill the rest)
# ==============================================================================

def _get_vision_audio_models():
    if _MODEL_CACHE["loaded"]:
        return _MODEL_CACHE["img"], _MODEL_CACHE["vid"], _MODEL_CACHE["aud"]
    with _LOCK:
        if _MODEL_CACHE["loaded"]:
            return _MODEL_CACHE["img"], _MODEL_CACHE["vid"], _MODEL_CACHE["aud"]
        if HAS_LOCAL_MODELS and LOCAL_TORCH:
            specs = (
                ("img", ImageDeepfakeDetector, "image_detector.pth"),
                ("vid", VideoDeepfakeDetector, "video_detector.pth"),
                ("aud", AudioDeepfakeDetector, "audio_detector.pth"),
            )
            missing = []
            for key, cls, fname in specs:
                path = os.path.join(BASE_DIR, "weights", fname)
                if not os.path.isfile(path):
                    # Never run an untrained (randomly initialised) network as a detector
                    missing.append(fname)
                    continue
                try:
                    _MODEL_CACHE[key] = cls(weights_path=path).to(DEVICE).eval()
                except Exception as exc:
                    print(f"[WARN] Could not load {fname}: {exc}")
            if missing:
                print(f"[INFO] No custom weights in backend/weights/ for: {', '.join(missing)}. "
                      f"Using pretrained detectors instead (image/video frames: {IMAGE_HF_MODELS.split(',')[0].strip()}, "
                      f"audio: {AUDIO_HF_MODEL}). This is normal.")
        _MODEL_CACHE["loaded"] = True
    return _MODEL_CACHE["img"], _MODEL_CACHE["vid"], _MODEL_CACHE["aud"]


def _get_nlp_text_detector():
    if _TEXT_CACHE["loaded"]:
        return _TEXT_CACHE["tok"], _TEXT_CACHE["model"], _TEXT_CACHE["name"]
    with _LOCK:
        if _TEXT_CACHE["loaded"]:
            return _TEXT_CACHE["tok"], _TEXT_CACHE["model"], _TEXT_CACHE["name"]
        if HAS_TRANSFORMERS:
            name = os.getenv("TEXT_DETECTOR_MODEL", "roberta-base-openai-detector")
            try:
                _TEXT_CACHE["tok"] = AutoTokenizer.from_pretrained(name)
                _TEXT_CACHE["model"] = AutoModelForSequenceClassification.from_pretrained(name).to(DEVICE).eval()
                _TEXT_CACHE["name"] = name
            except Exception as exc:
                print(f"[WARN] Could not load NLP text detector '{name}': {exc}")
        _TEXT_CACHE["loaded"] = True
    return _TEXT_CACHE["tok"], _TEXT_CACHE["model"], _TEXT_CACHE["name"]


def _get_audioseal():
    if _AUDIOSEAL_CACHE["loaded"]:
        return _AUDIOSEAL_CACHE["det"]
    with _LOCK:
        if not _AUDIOSEAL_CACHE["loaded"]:
            if HAS_AUDIOSEAL:
                try:
                    _AUDIOSEAL_CACHE["det"] = AudioSeal.load_detector("audioseal_detector_16bits").to(DEVICE).eval()
                except Exception as exc:
                    print(f"[WARN] AudioSeal unavailable: {exc}")
            _AUDIOSEAL_CACHE["loaded"] = True
    return _AUDIOSEAL_CACHE["det"]


_AI_LABEL_RE = re.compile(r"\b(ai|artificial|fake|generated|synthetic|deepfake|spoof)\b")
_HUMAN_LABEL_RE = re.compile(r"\b(human|real|authentic|natural|genuine|bonafide|original)\b")


def _ai_index(id2label: Dict[Any, Any], override: Optional[str] = None) -> Optional[int]:
    """Find which output index means 'AI/fake'. Returns None rather than guessing wrong."""
    if override not in (None, ""):
        return int(override)
    labels = {int(k): str(v).lower() for k, v in id2label.items()}
    ai = [i for i, l in labels.items() if _AI_LABEL_RE.search(l)]
    human = [i for i, l in labels.items() if _HUMAN_LABEL_RE.search(l)]
    if len(ai) == 1 and ai[0] not in human:
        return ai[0]
    if len(labels) == 2 and len(human) == 1 and human[0] in (0, 1):
        return 1 - human[0]
    return None


def _mean_prob(probs: List[float]) -> float:
    """Average several detectors in logit space (so one model at 0.99 can't drown the rest)."""
    return 1.0 / (1.0 + math.exp(-sum(_logit(min(max(p, 0.05), 0.95)) for p in probs) / len(probs)))


def _load_hf_image_models() -> List[Dict[str, Any]]:
    if "image" in _HF:
        return _HF["image"]
    with _LOCK:
        if "image" in _HF:
            return _HF["image"]
        found: List[Dict[str, Any]] = []
        if HAS_TRANSFORMERS and HF_ENABLED:
            for name in [n.strip() for n in IMAGE_HF_MODELS.split(",") if n.strip()]:
                try:
                    proc = AutoImageProcessor.from_pretrained(name)
                    model = AutoModelForImageClassification.from_pretrained(name).to(DEVICE).eval()
                    idx = _ai_index(model.config.id2label, os.getenv("IMAGE_HF_AI_INDEX"))
                    if idx is None:
                        print(f"[WARN] {name}: cannot tell which label means AI ({model.config.id2label}); "
                              "set IMAGE_HF_AI_INDEX in .env. Model skipped.")
                        continue
                    found.append({"name": name, "proc": proc, "model": model, "ai_idx": idx})
                except Exception as exc:
                    print(f"[WARN] Could not load image detector '{name}': {exc}")
        _HF["image"] = found
    return _HF["image"]


def _load_hf_audio_model() -> Optional[Dict[str, Any]]:
    if "audio" in _HF:
        return _HF["audio"]
    with _LOCK:
        if "audio" in _HF:
            return _HF["audio"]
        entry = None
        if HAS_TRANSFORMERS and HF_ENABLED and AUDIO_HF_MODEL.strip():
            name = AUDIO_HF_MODEL.strip()
            try:
                fe = AutoFeatureExtractor.from_pretrained(name)
                model = AutoModelForAudioClassification.from_pretrained(name).to(DEVICE).eval()
                idx = _ai_index(model.config.id2label, os.getenv("AUDIO_HF_AI_INDEX"))
                if idx is None:
                    print(f"[WARN] {name}: cannot tell which label means AI ({model.config.id2label}); "
                          "set AUDIO_HF_AI_INDEX in .env. Model skipped.")
                else:
                    entry = {"name": name, "fe": fe, "model": model, "ai_idx": idx}
            except Exception as exc:
                print(f"[WARN] Could not load audio detector '{name}': {exc}")
        _HF["audio"] = entry
    return _HF["audio"]


def _hf_image_probs(images: List[Image.Image]) -> List[Tuple[str, float]]:
    out: List[Tuple[str, float]] = []
    for e in _load_hf_image_models():
        try:
            inputs = e["proc"](images=images, return_tensors="pt").to(DEVICE)
            with torch.inference_mode():
                probs = torch.softmax(e["model"](**inputs).logits, dim=-1)[:, e["ai_idx"]]
            out.append((e["name"], float(probs.mean().item())))
        except Exception as exc:
            print(f"[WARN] {e['name']} inference failed: {exc}")
    return out


def _hf_audio_probs(windows: List[np.ndarray]) -> List[Tuple[str, float]]:
    e = _load_hf_audio_model()
    if e is None or not windows:
        return []
    try:
        inputs = e["fe"]([w.astype(np.float32) for w in windows], sampling_rate=16000,
                         return_tensors="pt", padding=True)
        inputs = {k: v.to(DEVICE) for k, v in inputs.items()}
        with torch.inference_mode():
            probs = torch.softmax(e["model"](**inputs).logits, dim=-1)[:, e["ai_idx"]]
        return [(e["name"], float(probs.mean().item()))]
    except Exception as exc:
        print(f"[WARN] {e['name']} inference failed: {exc}")
        return []


def warmup() -> Dict[str, Any]:
    """Call once at server start so the first user request isn't slow. Never raises."""
    status: Dict[str, Any] = {
        "c2pa": HAS_C2PA, "invisible_watermark": HAS_IMWATERMARK,
        "scan_text_here_ocr": [e for e, ok in (("gemini", bool(_get_genai_client())), ("rapidocr", HAS_RAPIDOCR),
                                               ("tesseract", HAS_PYTESSERACT)) if ok] or ["browser_tesseract_js"],
    }
    steps = (
        ("local_models", lambda: [m is not None for m in _get_vision_audio_models()]),
        ("hf_image_detectors", lambda: [e["name"] for e in _load_hf_image_models()]),
        ("hf_audio_detector", lambda: (_load_hf_audio_model() or {}).get("name")),
        ("text_model", lambda: _get_nlp_text_detector()[2] or None),
        ("audioseal", lambda: _get_audioseal() is not None),
    )
    for key, fn in steps:
        try:
            status[key] = fn()
        except Exception as exc:
            status[key] = f"failed: {exc}"
    return status


# ==============================================================================
# Tier 1: C2PA Content Credentials
# ==============================================================================

AI_SOURCE_TYPES = (
    "trainedalgorithmicmedia",
    "compositewithtrainedalgorithmicmedia",
    "algorithmicmedia",
    "compositesynthetic",
)
AI_GENERATOR_RE = re.compile(
    r"\b(firefly|generative fill|dall[-· ]?e|openai|chatgpt|gpt-?image|sora|midjourney|imagen|gemini|"
    r"nano ?banana|veo|stable ?diffusion|stability ?ai|sdxl|flux|runway(?:ml)?|ideogram|leonardo|"
    r"kling|luma|pika|hailuo|minimax|recraft|reve|grok|aurora|copilot designer|bing image creator|"
    r"microsoft designer|meta ai|imagine with meta|canva magic|elevenlabs|suno|udio|stable audio)\b",
    re.I,
)
# Validation codes that mean the content/claim was altered after signing (hard failure) ...
_C2PA_TAMPER_RE = re.compile(r"(mismatch|hash\.|claimSignature|signature\.invalid|manifest\.(?:missing|inaccessible)|"
                             r"timeStamp\.mismatch|assertion\.(?:missing|undeclared|outsideManifest))", re.I)
# ... versus trust-list / expiry problems, which do NOT mean tampering.
_C2PA_TRUST_RE = re.compile(r"(untrusted|expired|notYetValid|ocsp|revoked|timeStamp\.untrusted|signingCredential)", re.I)

_MAGIC_EXT = (
    (b"\xff\xd8\xff", ".jpg"), (b"\x89PNG\r\n\x1a\n", ".png"), (b"GIF8", ".gif"),
    (b"II*\x00", ".tif"), (b"MM\x00*", ".tif"), (b"RIFF", None), (b"ID3", ".mp3"),
    (b"fLaC", ".flac"), (b"OggS", ".ogg"),
)
_EXT_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
    ".gif": "image/gif", ".tif": "image/tiff", ".tiff": "image/tiff", ".avif": "image/avif",
    ".heic": "image/heic", ".heif": "image/heif", ".mp4": "video/mp4", ".mov": "video/quicktime",
    ".m4v": "video/mp4", ".m4a": "audio/mp4", ".mp3": "audio/mpeg", ".wav": "audio/wav",
    ".flac": "audio/flac", ".ogg": "audio/ogg", ".avi": "video/avi", ".pdf": "application/pdf",
}


def _sniff_ext(data: bytes) -> Optional[str]:
    """Real container type from magic bytes. Upload filenames/extensions are often wrong or missing,
    and the C2PA reader refuses a file whose extension disagrees with its content."""
    head = data[:16]
    if head[:4] == b"RIFF":
        return ".webp" if head[8:12] == b"WEBP" else ".avi" if head[8:12] == b"AVI " else ".wav"
    if head[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"avif", b"avis"):
            return ".avif"
        if brand in (b"heic", b"heix", b"mif1", b"msf1"):
            return ".heic"
        if brand in (b"M4A ", b"M4B "):
            return ".m4a"
        if brand == b"qt  ":
            return ".mov"
        return ".mp4"
    for magic, ext in _MAGIC_EXT:
        if head.startswith(magic) and ext:
            return ext
    return None


def _manifest_text(obj: Any) -> str:
    try:
        return json.dumps(obj, default=str).lower()
    except Exception:
        return str(obj).lower()


def _agent_name(agent: Any) -> str:
    if isinstance(agent, dict):
        return str(agent.get("name") or agent.get("software_agent") or "")
    return str(agent or "")


def _scan_one_manifest(m: Dict[str, Any]) -> Tuple[List[str], List[str], List[str]]:
    """Returns (digital source types, AI generator names, camera/device claims) for ONE manifest.
    Only real digitalSourceType / softwareAgent / generator fields count: scanning the whole JSON for
    'c2pa.ai' would flag ordinary camera/Adobe files whose manifests carry the training-mining
    assertion 'c2pa.ai_generative_training: notAllowed'."""
    source_types: List[str] = []
    ai_agents: List[str] = []
    capture_agents: List[str] = []

    def consider_source(dst: str, agent: str = "") -> None:
        if not dst:
            return
        short = dst.rstrip("/").rsplit("/", 1)[-1]
        source_types.append(short)
        low = dst.lower()
        if any(t in low for t in AI_SOURCE_TYPES):
            ai_agents.append(agent or "AI-generated (declared source type)")
        elif "digitalcapture" in low or "computationalcapture" in low:
            capture_agents.append(agent or "camera")

    for assertion in (m or {}).get("assertions", []) or []:
        label = str(assertion.get("label", "")).lower()
        data = assertion.get("data", {}) or {}
        if label.startswith("c2pa.actions"):
            for act in data.get("actions", []) or []:
                if not isinstance(act, dict):
                    continue
                agent = _agent_name(act.get("softwareAgent"))
                consider_source(str(act.get("digitalSourceType", "")), agent)
                # parameters.digitalSourceType appears in some v2 writers
                params = act.get("parameters") or {}
                if isinstance(params, dict):
                    consider_source(str(params.get("digitalSourceType", "")), agent)
                if agent and AI_GENERATOR_RE.search(agent):
                    ai_agents.append(agent)
        elif label.startswith("c2pa.metadata") or label.startswith("stds.iptc") or label.startswith("cawg.metadata"):
            consider_source(str(data.get("Iptc4xmpExt:DigitalSourceType") or data.get("digitalSourceType") or ""))
        elif label in ("c2pa.ai_inference", "c2pa.ai_generative", "cawg.ai_generative", "cawg.ai_inference"):
            ai_agents.append("AI inference declared")

    info = m.get("claim_generator_info")
    names = [i.get("name", "") for i in info if isinstance(i, dict)] if isinstance(info, list) else (
        [info.get("name", "")] if isinstance(info, dict) else [])
    names.append(str(m.get("claim_generator", "")))
    for n in names:
        if n and AI_GENERATOR_RE.search(n):
            ai_agents.append(n)
    return source_types, [a for a in ai_agents if a], capture_agents


def _read_c2pa_store(file_path: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Returns (store_json, error). store None + error None means 'no manifest present'."""
    def _from_reader(reader) -> Optional[Dict[str, Any]]:
        if reader is None:
            return None
        try:
            return json.loads(reader.json())
        finally:
            close = getattr(reader, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    last_err: Optional[str] = None
    attempts = []
    # 1) path-based (library infers format from extension; we write the sniffed extension)
    attempts.append(lambda: _from_reader(
        c2pa.Reader.try_create(file_path) if hasattr(c2pa.Reader, "try_create") else c2pa.Reader(file_path)))
    # 2) stream + explicit mime, in case the path form is unsupported by this c2pa-python version
    ext = os.path.splitext(file_path)[1].lower()
    mime = _EXT_MIME.get(ext)
    if mime:
        def _stream():
            with open(file_path, "rb") as fh:
                return _from_reader(c2pa.Reader(mime, fh))
        attempts.append(_stream)

    for attempt in attempts:
        try:
            store = attempt()
            return store, None
        except Exception as exc:  # ManifestNotFound / unsupported / corrupt
            msg = f"{type(exc).__name__}: {exc}"
            last_err = msg
            if "manifestnotfound" in msg.lower() or "no jumbf" in msg.lower():
                return None, None  # definitively absent: don't retry
    return None, last_err


_RAW_C2PA_MARKERS = (b"c2pa", b"jumb", b"cai")


def _raw_c2pa_probe(file_path: str) -> Dict[str, Any]:
    """Fallback when the C2PA library is missing or cannot parse the container: look for JUMBF/C2PA
    boxes and a declared AI source type in the raw bytes. Unverified, so it is only a hint."""
    try:
        size = os.path.getsize(file_path)
        with open(file_path, "rb") as fh:
            head = fh.read(1_500_000)
            tail = b""
            if size > 3_000_000:
                fh.seek(size - 1_500_000)
                tail = fh.read(1_500_000)
        blob = (head + tail).lower()
    except Exception:
        return {"present": False, "ai": False}
    present = b"c2pa" in blob and b"jumb" in blob
    ai = present and any(t.encode() in blob for t in AI_SOURCE_TYPES if t != "compositesynthetic")
    return {"present": present, "ai": ai}


def check_c2pa_manifest(file_path: str) -> Dict[str, Any]:
    """C2PA Content Credentials check.

    Returns the original keys (found, signature_valid, ai_provenance_detected, camera_capture_claimed,
    generator, digital_source_types, details) plus:
      trusted            signer chains to a trusted CA (validation_state == 'Trusted')
      tampered           content/claim hashes no longer match what was signed
      derived_from_ai    AI origin found only in an ingredient (e.g. an AI image that was resized/edited)
      confidence         0-1 reliability of an AI claim, used by _provenance_decision
      validation_codes   raw failure codes, for the UI / debugging
    """
    base = {"checked": HAS_C2PA, "found": False, "signature_valid": None, "trusted": False, "tampered": False,
            "ai_provenance_detected": False, "derived_from_ai": False, "camera_capture_claimed": False,
            "generator": "", "digital_source_types": [], "validation_codes": [], "confidence": 0.0,
            "details": ""}

    store, error = (None, "c2pa-python not installed") if not HAS_C2PA else _read_c2pa_store(file_path)

    if store is None:
        # Library missing or unable to parse: fall back to a raw JUMBF probe so declared AI isn't missed.
        probe = _raw_c2pa_probe(file_path)
        if probe["present"]:
            base.update(found=True, ai_provenance_detected=probe["ai"], confidence=0.88 if probe["ai"] else 0.0,
                        generator="C2PA-declared AI generator" if probe["ai"] else "",
                        details=("C2PA manifest found by raw scan (could not be parsed/verified)"
                                 + ("; declares AI generation" if probe["ai"] else "")
                                 + (f" [{error}]" if error else "")))
            return base
        base["details"] = ("No C2PA manifest present (stripped or absent - this is NOT evidence either way)"
                           if not error or "not installed" not in error
                           else "c2pa-python not installed")
        if error and "not installed" not in error:
            base["details"] += f" [reader: {error[:120]}]"
        return base

    manifests = store.get("manifests", {}) or {}
    if not manifests:
        base["details"] = "No C2PA manifest present (stripped or absent - this is NOT evidence either way)"
        return base

    active_id = store.get("active_manifest")
    active = manifests.get(active_id, {}) or {}

    # ---- validation: separate "tampered" from "just not on the trust list" ----------------------
    state = str(store.get("validation_state", "")).strip().lower()
    codes: List[str] = []
    results = store.get("validation_results") or {}
    for bucket in ((results.get("activeManifest") or {}), results):
        if isinstance(bucket, dict):
            for item in bucket.get("failure", []) or []:
                if isinstance(item, dict) and item.get("code"):
                    codes.append(str(item["code"]))
    for item in store.get("validation_status", []) or []:  # older c2pa-python layout
        if isinstance(item, dict) and item.get("code") and item["code"] not in codes:
            codes.append(str(item["code"]))
    codes = list(dict.fromkeys(codes))
    tamper_codes = [c for c in codes if _C2PA_TAMPER_RE.search(c) and not _C2PA_TRUST_RE.search(c)]
    tampered = bool(tamper_codes) or (state == "invalid" and not codes)
    trusted = state == "trusted" and not tampered
    signature_valid = not tampered  # untrusted/expired signers are intact but unverified, not tampered

    # ---- evidence across active manifest + ingredients ---------------------------------------
    all_sources: List[str] = []
    ai_active: List[str] = []
    ai_ingredient: List[str] = []
    capture_active: List[str] = []
    for mid, m in manifests.items():
        sources, ai_agents, captures = _scan_one_manifest(m or {})
        all_sources += sources
        if mid == active_id:
            ai_active += ai_agents
            capture_active += captures
        else:
            ai_ingredient += ai_agents

    info = active.get("claim_generator_info")
    generator = (info[0].get("name") if isinstance(info, list) and info and isinstance(info[0], dict)
                 else active.get("claim_generator", "")) or ""
    generator = str(generator)
    ai_flagged = bool(ai_active)
    derived = bool(ai_ingredient) and not ai_flagged
    ai_name = (ai_active or ai_ingredient or [""])[0]
    if (ai_flagged or derived) and (not generator or not AI_GENERATOR_RE.search(generator)) and ai_name:
        generator = ai_name if "declared" not in ai_name.lower() else (generator or ai_name)

    # A signed camera capture only counts as strong "real photo" evidence if the signer is trusted
    # (anyone can self-sign a manifest that claims digitalCapture).
    capture = bool(capture_active) and signature_valid and trusted and not tampered and not (ai_flagged or derived)

    status = ("trusted signer" if trusted else "valid signature" if signature_valid and not tampered
              else "TAMPERED after signing" if tampered else "signature NOT validated")
    if ai_flagged:
        details = f"C2PA declares AI generation ({generator or 'unknown generator'}, {status})"
    elif derived:
        details = f"C2PA: edited copy of an AI-generated source ({ai_name or 'AI ingredient'}, {status})"
    elif capture:
        details = f"C2PA: signed camera capture ({generator or capture_active[0]}, {status})"
    else:
        details = f"C2PA manifest present ({generator or 'editor'}, {status}, no AI claim)"

    if ai_flagged or derived:
        conf = 0.995 if trusted else 0.99 if (signature_valid and not tampered) else 0.93
        if derived:
            conf = min(conf, 0.96)
    else:
        conf = 0.0

    base.update(found=True, signature_valid=bool(signature_valid and not tampered), trusted=trusted,
                tampered=tampered, ai_provenance_detected=ai_flagged or derived, derived_from_ai=derived,
                camera_capture_claimed=capture, generator=generator,
                digital_source_types=list(dict.fromkeys(all_sources)), validation_codes=codes[:8],
                confidence=conf, details=details)
    return base


# ==============================================================================
# Tier 3: declared metadata (EXIF / PNG text / XMP / audio tags)
# ==============================================================================

META_AI_RE = re.compile(
    r"\b(stable diffusion|midjourney|dall[-·]?e|firefly|imagen|comfyui|automatic1111|novelai|"
    r"leonardo\.ai|ideogram|sdxl|flux\.1|runwayml|generated (?:by|with) ai|made with ai|"
    r"suno|udio|elevenlabs)\b", re.I)


def check_image_metadata(src: Image.Image, raw: bytes) -> Dict[str, Any]:
    hits: List[str] = []
    try:
        for k, v in (src.info or {}).items():
            if not isinstance(v, (str, bytes)):
                continue
            s = (v.decode("utf-8", "ignore") if isinstance(v, bytes) else v)[:20000]
            if str(k).lower() in ("parameters", "workflow", "prompt") and (
                    "steps:" in s.lower() or "sampler" in s.lower() or '"class_type"' in s):
                hits.append(f"PNG '{k}' chunk with generation parameters")
            m = META_AI_RE.search(s)
            if m:
                hits.append(f"{k}: {m.group(0)}")
        exif = src.getexif()
        for tag in (0x0131, 0x010E, 0x013B):  # Software, ImageDescription, Artist
            val = exif.get(tag)
            if isinstance(val, str) and META_AI_RE.search(val):
                hits.append(f"EXIF {hex(tag)}: {META_AI_RE.search(val).group(0)}")
    except Exception:
        pass
    head = raw[:2_000_000].lower()
    if b"trainedalgorithmicmedia" in head:
        hits.append("XMP/IPTC digitalSourceType = trainedAlgorithmicMedia")
    gen = ""
    for h in hits:
        m = META_AI_RE.search(h)
        if m:
            gen = m.group(0)
            break
    return {"found": bool(hits), "generator": gen, "markers": hits[:6],
            "details": "; ".join(hits[:3]) if hits else "No AI markers in metadata"}


def check_audio_metadata(path: str) -> Dict[str, Any]:
    if not HAS_MUTAGEN:
        return {"found": False, "generator": "", "details": "mutagen not installed"}
    try:
        f = mutagen.File(path)
        blob = " ".join(str(v) for v in (f.tags.values() if f is not None and f.tags else []))[:5000]
        m = META_AI_RE.search(blob)
        if m:
            return {"found": True, "generator": m.group(0), "details": f"Audio tag mentions {m.group(0)}"}
    except Exception:
        pass
    return {"found": False, "generator": "", "details": "No AI markers in audio tags"}


# ==============================================================================
# Tier 2: invisible watermarks (image / video frames) and AudioSeal
# ==============================================================================

# Only decode payloads we actually know. The old check accepted ANY 3+ printable bytes
# decoded from ANY image, which fires on random noise. Matching a known payload with
# >=90% bit accuracy has a false-positive rate around 1e-8 for 48 bits.
_SD_V1_BITS = np.unpackbits(np.frombuffer(b"StableDiffusionV1", dtype=np.uint8))
_SDV2_BITS = np.unpackbits(np.frombuffer(b"SDV2", dtype=np.uint8))
_SDXL_BITS = np.array([int(b) for b in bin(0b101100111110110010010000011110111011000110011110)[2:]], dtype=np.uint8)
KNOWN_DWTDCT_PAYLOADS = (
    ("Stable Diffusion v1/v2 (invisible-watermark)", _SD_V1_BITS),
    ("Stable Diffusion v2 (invisible-watermark)", _SDV2_BITS),
    ("Stable Diffusion XL (invisible-watermark)", _SDXL_BITS),
)  # add more (name, bit-array) pairs here as you learn other generators' payloads


def check_invisible_watermark(bgr: np.ndarray, max_side: int = 4096) -> Optional[Dict[str, Any]]:
    if not HAS_IMWATERMARK:
        return None
    h, w = bgr.shape[:2]
    # Do NOT resize: scaling destroys DWT-DCT payloads. Skip sizes the decoder can't handle.
    if min(h, w) < 256 or max(h, w) > max_side:
        return None
    for name, bits in KNOWN_DWTDCT_PAYLOADS:
        try:
            out = np.asarray(WatermarkDecoder("bits", len(bits)).decode(bgr, "dwtDct"))[: len(bits)]
            acc = float(np.mean(out == bits))
            if acc >= (0.95 if len(bits) < 48 else 0.90):
                return {"name": name, "bit_accuracy": round(acc, 3)}
        except Exception:
            continue
    return None


def _audioseal_score(windows: List[np.ndarray]) -> Optional[float]:
    det = _get_audioseal()
    if det is None or not windows:
        return None
    try:
        wav = torch.tensor(np.stack(windows), dtype=torch.float32).unsqueeze(1).to(DEVICE)
        with torch.inference_mode():
            result, _ = det.detect_watermark(wav, sample_rate=16000)
        return float(result.max().item())
    except Exception:
        return None


# ==============================================================================
# Text
# ==============================================================================

_TAG_RE = re.compile("[\U000E0000-\U000E007F]")
_FLAG_SEQ_RE = re.compile("\U0001F3F4[\U000E0020-\U000E007F]+")  # e.g. England/Scotland flag emoji
_HIDDEN_BETWEEN_ASCII = {"\u200b", "\u200c", "\u200d", "\u2060", "\u2062", "\u2063", "\u2064", "\u180e", "\ufeff"}


def _detect_hidden_unicode(text: str) -> Dict[str, Any]:
    """
    Zero-width joiners are REQUIRED in Telugu/Hindi/Persian/emoji text, so the old
    'any 6 zero-width chars' rule produced false positives on Indic scripts. Here an
    invisible char only counts when it sits between two plain ASCII characters (where it
    has no linguistic purpose), plus Unicode 'tag' characters used for ASCII smuggling.
    """
    text = _FLAG_SEQ_RE.sub("", text)
    tag_count = len(_TAG_RE.findall(text))
    n = len(text)
    between = 0
    for i, ch in enumerate(text):
        if ch in _HIDDEN_BETWEEN_ASCII and 0 < i < n - 1 and text[i - 1].isascii() and text[i + 1].isascii():
            between += 1
    return {"detected": tag_count >= 3 or between >= 6, "tag_chars": tag_count, "count": between + tag_count}


def _stylometrics(text: str) -> Dict[str, Any]:
    sentences = [s.strip() for s in re.split(r"[.!?]+", text) if len(s.strip().split()) >= 2]
    words = re.findall(r"\b\w+\b", text.lower())
    if len(sentences) < 3 or len(words) < 40:
        return {"heuristic_ai_prob": 0.5, "burstiness": None, "ttr": None}
    lens = np.array([len(s.split()) for s in sentences], dtype=np.float32)
    burst = float(np.std(lens) / max(float(np.mean(lens)), 1e-6))
    ttr = len(set(words)) / len(words)
    score = 0.50
    if burst < 0.32:
        score += 0.16
    elif burst > 0.65:
        score -= 0.14
    if 0.42 <= ttr <= 0.62 and len(words) > 80:
        score += 0.08
    return {"heuristic_ai_prob": round(max(0.05, min(0.95, score)), 4),
            "burstiness": round(burst, 4), "ttr": round(ttr, 4)}


def _predict_nlp(text: str) -> Optional[Dict[str, Any]]:
    tok, model, name = _get_nlp_text_detector()
    if tok is None or model is None:
        return None
    ids = tok.encode(text, add_special_tokens=False)
    if not ids:
        return None
    max_len, stride = 510, 256
    chunks = [ids[i:i + max_len] for i in range(0, max(1, len(ids) - 64), stride)] or [ids[:max_len]]
    chunks = [c for c in chunks if len(c) >= 64] or chunks[:1]
    if len(chunks) > 16:  # sample evenly across the document instead of only the first 8 chunks
        chunks = [chunks[int(i)] for i in np.linspace(0, len(chunks) - 1, 16)]

    id2label = {int(k): str(v).lower() for k, v in getattr(model.config, "id2label", {}).items()}
    forced = os.getenv("TEXT_DETECTOR_AI_INDEX")
    if forced is not None:
        ai_idx = int(forced)
    else:
        ai_idx = next((i for i, l in id2label.items() if any(t in l for t in ("fake", "ai", "generated", "machine"))), None)
        if ai_idx is None:
            ai_idx = 1 if len(id2label) == 2 and "human" in id2label.get(0, "") else 0

    pad = tok.pad_token_id if tok.pad_token_id is not None else 1
    cls_id, sep_id = (tok.cls_token_id or 0), (tok.sep_token_id or 2)
    seqs = [[cls_id] + c + [sep_id] for c in chunks]
    width = max(len(s) for s in seqs)
    input_ids = torch.tensor([s + [pad] * (width - len(s)) for s in seqs], device=DEVICE)
    mask = torch.tensor([[1] * len(s) + [0] * (width - len(s)) for s in seqs], device=DEVICE)
    with torch.inference_mode():  # one batched forward pass instead of a Python loop
        probs = torch.softmax(model(input_ids=input_ids, attention_mask=mask).logits, dim=-1)[:, ai_idx]
    arr = probs.cpu().numpy().astype(float)
    return {"model_name": name, "nlp_ai_prob": round(0.75 * arr.mean() + 0.25 * arr.max(), 4),
            "chunk_count": len(arr), "max_chunk_ai_prob": round(float(arr.max()), 4)}


def analyze_text(text: str) -> Dict[str, Any]:
    clean = text.strip()
    hidden = _detect_hidden_unicode(clean)
    style = _stylometrics(clean)
    nlp = _predict_nlp(clean)
    words = len(re.findall(r"\b\w+\b", clean))
    letters = [c for c in clean if c.isalpha()]
    latin_ratio = sum(c.isascii() for c in letters) / max(1, len(letters))

    signals = [f"Hidden Unicode markers: {'Detected' if hidden['detected'] else 'None'} ({hidden['count']} found)"]
    if nlp:
        signals.append(f"NLP Classifier ({nlp['model_name']}): {round(nlp['nlp_ai_prob'] * 100, 1)}% AI "
                       f"(peak chunk {round(nlp['max_chunk_ai_prob'] * 100, 1)}%, {nlp['chunk_count']} chunk(s))")
    if style["burstiness"] is not None:
        signals.append(f"Stylometrics - burstiness {style['burstiness']}, type-token ratio {style['ttr']}")

    if hidden["detected"]:
        # Honest label: some copy/paste tools also insert these characters.
        return _result("text", "Submitted Text", 0.92, "hidden_unicode_marker",
                       "Likely AI-Generated (Hidden Unicode Marker Found)", signals,
                       wm_detected=True, wm_type="Hidden Unicode", generator="Hidden-Unicode Watermark",
                       nlp_details=nlp, stylometrics=style)

    if nlp is None or words < 25:
        reason = "no trained text detector loaded" if nlp is None else "text too short (under 25 words)"
        signals.append(f"Not enough evidence: {reason}")
        return _result("text", "Submitted Text", 0.5, "inconclusive", f"Inconclusive: {reason}", signals,
                       inconclusive=True, nlp_details=nlp, stylometrics=style)

    p = _fuse([(nlp["nlp_ai_prob"], 1.0), (style["heuristic_ai_prob"], 0.25)])
    # Shrink toward 0.5 when the classifier is out of its depth (short text / non-English).
    reliability = min(1.0, words / 150.0) * (1.0 if latin_ratio >= 0.8 else 0.4)
    p = 0.5 + (p - 0.5) * reliability
    if latin_ratio < 0.8:
        signals.append("Non-English script: classifier trained mostly on English, reliability reduced")
    return _result("text", "Submitted Text", p, f"nlp_transformer_hybrid ({nlp['model_name']})",
                   _verdict(p, "NLP Model", "Likely Human-Written"), signals,
                   generator="LLM / Transformer Detected" if p >= 0.80 else "",
                   nlp_details=nlp, stylometrics=style)


# ==============================================================================
# "Scan-Text Here" OCR
#   Engine chain (best first): Gemini Vision -> RapidOCR (offline) -> Tesseract (offline)
#   -> browser Tesseract.js (the frontend falls back when this returns empty text).
#   Every engine gets an orientation-fixed, contrast-normalised image, and every result goes
#   through the same cleanup so hyphenation / ligature / spacing artefacts don't reach the
#   AI-text detector as noise.
# ==============================================================================

OCR_GEMINI_MODELS = [m.strip() for m in os.getenv("OCR_GEMINI_MODELS", "gemini-2.5-flash").split(",") if m.strip()]
OCR_GEMINI_TIMEOUT = float(os.getenv("OCR_GEMINI_TIMEOUT", "25"))   # seconds before falling back to offline OCR
OCR_CACHE_SIZE = int(os.getenv("OCR_CACHE_SIZE", "32"))             # identical re-scans return instantly
OCR_PROMPT = (
    "You are a precise OCR engine. Transcribe ALL text visible in this image exactly as written.\n"
    "Rules: the photo may be rotated, skewed, curved, shadowed or low-light - read it anyway; keep the natural "
    "reading order (finish a column before the next); keep paragraph breaks as blank lines; rejoin words that are "
    "hyphenated across a line break; keep original spelling, punctuation, capitalisation, numbers and symbols - "
    "never correct, translate, summarise or add commentary; ignore page numbers, watermarks, shadows, fingers and "
    "UI chrome only if they are clearly not part of the document; for handwriting transcribe your best reading; "
    "mark a word you truly cannot read as [?]. Output ONLY the transcribed text with no preamble and no code "
    "fences. If there is no readable text output nothing."
)
_LIGATURES = {"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl", "\ufb05": "st",
              "\ufb06": "st", "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u00a0": " ",
              "\u200b": "", "\ufeff": "", "\u00ad": ""}
_OCR_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_COMMON_SHORT = {"a", "i", "an", "as", "at", "be", "by", "do", "go", "he", "if", "in", "is", "it", "me", "my",
                 "no", "of", "on", "or", "so", "to", "up", "us", "we", "ok", "oh"}


# --- text quality + clean-up --------------------------------------------------------------------

def _ocr_quality(text: str) -> float:
    """0-1 'does this look like real language?' score. Used to choose between engines and to detect a
    sideways / upside-down / garbage read. Cheap heuristic: share of plausible word tokens, minus symbol noise."""
    toks = text.split()
    if not toks:
        return 0.0
    good = 0
    for t in toks:
        core = re.sub(r"^\W+|\W+$", "", t)
        if not core:
            continue
        if core.lower() in _COMMON_SHORT or re.fullmatch(r"\d[\d,.:/%\-]*", core):
            good += 1
        elif (len(core) >= 2 and re.fullmatch(r"[^\W\d_]+(?:['\u2019\-][^\W\d_]+)*", core)
              and re.search(r"[aeiouyAEIOUY\u00c0-\u024f]", core) and not re.search(r"(.)\1{3,}", core)):
            good += 1
    ratio = good / len(toks)
    odd = sum(1 for c in text if not (c.isalnum() or c.isspace() or c in ".,;:!?'\"()-/%&@#$+*[]\u2014\u2013"))
    return max(0.0, min(1.0, ratio * (1.0 - min(0.6, 3.0 * odd / max(1, len(text))))))


def _fix_ocr_confusions(text: str) -> str:
    """Conservative repairs of classic OCR slips. Only touches patterns that are almost never intentional."""
    def fix_token(m: "re.Match") -> str:
        tok = m.group(0)
        digits = [(i, c) for i, c in enumerate(tok) if c.isdigit()]
        if len(tok) >= 4 and len(digits) == 1 and 0 < digits[0][0] < len(tok) - 1:
            i, c = digits[0]
            others = tok[:i] + tok[i + 1:]
            if c in "01" and others.isalpha() and others.islower():     # wor1d -> world, b0ok -> book
                return tok[:i] + ("o" if c == "0" else "l") + tok[i + 1:]
        return tok

    out = []
    for line in text.split("\n"):
        line = re.sub(r"(?<=[a-z])\|(?=[a-z])", "l", line)                 # He|lo -> Hello
        line = re.sub(r"\b[A-Za-z0-9]+\b", fix_token, line)
        line = re.sub(r"(?<=[A-Za-z])\s+([,;!?])", r"\1", line)            # "word ," -> "word,"
        line = re.sub(r"(?<=[a-z])\s+\.$", ".", line)
        line = re.sub(r"(?<=[a-z])([,;!?])(?=[A-Za-z])", r"\1 ", line)     # "word,Next" -> "word, Next"
        if not re.search(r"[A-Za-z0-9]", line) and len(line.strip()) <= 3:  # stray ~ | ° lines from borders
            line = ""
        out.append(line)
    return "\n".join(out)


def _clean_ocr_text(text: str) -> str:
    """Normalises OCR output without changing meaning."""
    if not text:
        return ""
    t = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))
    for k, v in _LIGATURES.items():
        t = t.replace(k, v)
    t = re.sub(r"^```[a-z]*\n|\n```\s*$", "", t.strip())                # model wrapped output in a code fence
    t = re.sub(r"^(?:here(?:'s| is| are)[^\n]{0,60}:|sure[,!.][^\n]{0,60}:|transcri\w+[^\n]{0,40}:)\s*\n+", "",
               t, flags=re.I)                                           # chatty LLM preamble
    t = re.sub(r"(?<=[A-Za-z])-\n(?=[a-z])", "", t)                      # re-join "recog-\nnition"
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    # Soft-wrapped lines inside a paragraph: join when the line has no terminal punctuation and the
    # next line continues in lower case. Real paragraph breaks (blank lines) are preserved.
    t = re.sub(r"(?<![.!?:;\"')\]\n])\n(?=[a-z])", " ", t)
    t = _fix_ocr_confusions(t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


# --- image preparation --------------------------------------------------------------------------

def _ocr_prepare(file_bytes: bytes) -> Image.Image:
    """Orientation-fix (EXIF), flatten transparency, size to the OCR sweet spot, normalise contrast."""
    img = Image.open(io.BytesIO(file_bytes))
    img.load()
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, rgba).convert("RGB")
    else:
        img = img.convert("RGB")
    w, h = img.size
    longest = max(w, h)
    if longest < 1600:                       # tiny screenshots / thumbnails: more pixels per glyph
        s = min(3.0, 2000 / max(1, longest))
        img = img.resize((int(w * s), int(h * s)), Image.Resampling.LANCZOS)
    elif longest > 3000:                     # huge phone photos: cap for speed, glyphs stay readable
        s = 3000 / longest
        img = img.resize((int(w * s), int(h * s)), Image.Resampling.LANCZOS)
    img = ImageOps.autocontrast(img, cutoff=0.5)
    return img.filter(ImageFilter.UnsharpMask(radius=1.2, percent=70, threshold=3))


def _ocr_auto_rotate(img: Image.Image) -> Image.Image:
    """Fixes sideways / upside-down pages for the offline engines using Tesseract's orientation detector
    (needs osd.traineddata; silently skipped when unavailable)."""
    if not HAS_PYTESSERACT:
        return img
    try:
        small = img.copy()
        small.thumbnail((1600, 1600))
        osd = pytesseract.image_to_osd(small, config="--psm 0", output_type=pytesseract.Output.DICT)
        rot, conf = int(osd.get("rotate", 0)), float(osd.get("orientation_conf", 0))
        if rot in (90, 180, 270) and conf >= 2.0:
            return img.rotate(-rot, expand=True, fillcolor=(255, 255, 255))
    except Exception:
        pass
    return img


def _ocr_gray(img: Image.Image) -> np.ndarray:
    """Grayscale -> (denoise only if the photo is actually noisy) -> CLAHE -> small-angle deskew."""
    gray = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2GRAY)
    longest = max(gray.shape)
    if longest > 2600:
        f = 2600 / longest
        gray = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    # Denoising is the slowest step; skip it for clean scans/screenshots.
    noise = float(np.std(gray.astype(np.float32) - cv2.medianBlur(gray, 3).astype(np.float32)))
    if noise > 5.5:
        gray = cv2.fastNlMeansDenoising(gray, None, h=min(12, 5 + noise), templateWindowSize=7, searchWindowSize=15)
    gray = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    try:
        f = min(1.0, 1200 / max(gray.shape))
        small = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA) if f < 1.0 else gray
        bw = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
        coords = cv2.findNonZero(bw)
        if coords is not None and len(coords) > 200:
            angle = cv2.minAreaRect(coords)[-1]
            angle = angle - 90 if angle > 45 else angle
            angle = -(90 + angle) if angle < -45 else angle
            if 0.4 < abs(angle) <= 15:       # ignore noise and wild estimates
                h, w = gray.shape
                m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
                gray = cv2.warpAffine(gray, m, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    except Exception:
        pass
    return gray


# --- engines ------------------------------------------------------------------------------------

def _ocr_encode_for_llm(img: Image.Image) -> Tuple[bytes, str]:
    """JPEG (q92) capped at 2600 px: ~5-10x smaller upload than PNG with no loss that matters for text."""
    w, h = img.size
    longest = max(w, h)
    if longest > 2600:
        s = 2600 / longest
        img = img.resize((int(w * s), int(h * s)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92, subsampling=0)
    return buf.getvalue(), "image/jpeg"


def _ocr_gemini(img: Image.Image) -> Optional[Dict[str, Any]]:
    client = _get_genai_client()
    if not client or genai_types is None:
        return None
    data, mime = _ocr_encode_for_llm(img)
    part = genai_types.Part.from_bytes(data=data, mime_type=mime)
    deadline = OCR_GEMINI_TIMEOUT
    for model in OCR_GEMINI_MODELS:
        def call(model=model):
            return client.models.generate_content(
                model=model, contents=[part, OCR_PROMPT],
                config=genai_types.GenerateContentConfig(temperature=0.0))
        try:
            resp = _POOL.submit(call).result(timeout=deadline)
            text = _clean_ocr_text(resp.text or "")
            if text:
                return {"text": text, "engine": "Gemini Vision OCR", "confidence": None}
        except Exception as exc:                 # includes timeout -> fall through to offline engines
            print(f"[WARN] Gemini OCR ({model}) failed: {exc}")
    return None


_RAPID: Dict[str, Any] = {"engine": None}


def _ocr_rapidocr(gray: np.ndarray) -> Optional[Dict[str, Any]]:
    if not HAS_RAPIDOCR:
        return None
    try:
        with _LOCK:
            if _RAPID["engine"] is None:
                _RAPID["engine"] = RapidOCR()
        result, _ = _RAPID["engine"](cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR))
        if not result:
            return None
        # Group boxes into lines by vertical centre, read each line left-to-right, and insert a blank
        # line where the vertical gap is clearly larger than normal line spacing (paragraph break).
        items = []
        for box, txt, score in result:
            ys = [pt[1] for pt in box]
            xs = [pt[0] for pt in box]
            items.append((sum(ys) / 4, max(ys) - min(ys), min(xs), str(txt), float(score)))
        items.sort(key=lambda it: it[0])
        lines: List[List[tuple]] = []
        for it in items:
            if lines and abs(it[0] - lines[-1][-1][0]) < 0.6 * max(it[1], lines[-1][-1][1], 1):
                lines[-1].append(it)
            else:
                lines.append([it])
        heights = sorted(max(t[1] for t in line) for line in lines)
        med_h = heights[len(heights) // 2] or 1
        parts: List[str] = []
        prev_y = None
        for line in lines:
            y = sum(t[0] for t in line) / len(line)
            if prev_y is not None and (y - prev_y) > 1.9 * med_h:
                parts.append("")
            parts.append(" ".join(t[3] for t in sorted(line, key=lambda t: t[2])))
            prev_y = y
        conf = float(np.mean([it[4] for it in items])) * 100
        return {"text": _clean_ocr_text("\n".join(parts)), "engine": "RapidOCR (offline)", "confidence": round(conf, 1)}
    except Exception as exc:
        print(f"[WARN] RapidOCR failed: {exc}")
        return None


def _ocr_tesseract(gray: np.ndarray) -> Optional[Dict[str, Any]]:
    if not HAS_PYTESSERACT:
        return None
    try:
        best = None
        for psm in (3, 6):                                    # auto layout, then single uniform block
            cfg = f"--oem 1 --psm {psm} -c preserve_interword_spaces=1"
            # ONE pass gives both words and confidences (previously OCR ran twice per psm).
            data = pytesseract.image_to_data(gray, lang="eng", config=cfg, output_type=pytesseract.Output.DICT)
            lines: Dict[tuple, List[str]] = {}
            confs: List[float] = []
            for i, word in enumerate(data["text"]):
                w = str(word).strip()
                try:
                    c = float(data["conf"][i])
                except (TypeError, ValueError):
                    c = -1.0
                if not w or c < 0:
                    continue
                confs.append(c)
                lines.setdefault((data["block_num"][i], data["par_num"][i], data["line_num"][i]), []).append(w)
            if not confs:
                continue
            rows, prev_par = [], None
            for (blk, par, _ln), words in lines.items():
                if prev_par is not None and (blk, par) != prev_par:
                    rows.append("")
                rows.append(" ".join(words))
                prev_par = (blk, par)
            score = float(np.mean(confs))
            if best is None or score > best["confidence"]:
                best = {"text": _clean_ocr_text("\n".join(rows)), "engine": f"Tesseract psm{psm} (offline)",
                        "confidence": round(score, 1)}
            if score >= 80:                                   # good enough - skip the second layout pass
                break
        return best
    except Exception as exc:                                  # binary not installed, etc.
        print(f"[WARN] Tesseract failed: {exc}")
        return None


def _ocr_score(res: Dict[str, Any]) -> float:
    conf = (res.get("confidence") or 60.0) / 100.0
    return 0.5 * conf + 0.5 * res.get("quality", 0.0)


def _ocr_offline(img: Image.Image) -> Optional[Dict[str, Any]]:
    """Runs the offline engines smartly: early exit when the first engine is clearly good, otherwise pick
    the better of the two by confidence AND language quality; as a last resort try the other 3 rotations."""
    if not (HAS_RAPIDOCR or HAS_PYTESSERACT):
        return None
    img = _ocr_auto_rotate(img)
    gray = _ocr_gray(img)
    cands: List[Dict[str, Any]] = []

    def consider(res: Optional[Dict[str, Any]]) -> None:
        if res and res["text"]:
            res["quality"] = _ocr_quality(res["text"])
            cands.append(res)

    consider(_ocr_rapidocr(gray))
    if not cands or not ((cands[0].get("confidence") or 0) >= 90 and cands[0]["quality"] >= 0.85):
        consider(_ocr_tesseract(gray))

    best = max(cands, key=_ocr_score) if cands else None
    if HAS_RAPIDOCR and (best is None or best["quality"] < 0.4):
        for k in (cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_180, cv2.ROTATE_90_COUNTERCLOCKWISE):
            alt = _ocr_rapidocr(cv2.rotate(gray, k))
            if alt and alt["text"]:
                alt["quality"] = _ocr_quality(alt["text"])
                alt["engine"] += " + auto-rotate"
                if best is None or alt["quality"] > best["quality"] + 0.2:
                    best = alt
                    if alt["quality"] >= 0.6:
                        break
    return best


# --- public entry point -------------------------------------------------------------------------

def _ocr_cache_get(key: str) -> Optional[Dict[str, Any]]:
    with _LOCK:
        hit = _OCR_CACHE.get(key)
        if hit is not None:
            _OCR_CACHE.move_to_end(key)
            return dict(hit)
    return None


def _ocr_cache_put(key: str, value: Dict[str, Any]) -> None:
    if OCR_CACHE_SIZE <= 0:
        return
    with _LOCK:
        _OCR_CACHE[key] = dict(value)
        _OCR_CACHE.move_to_end(key)
        while len(_OCR_CACHE) > OCR_CACHE_SIZE:
            _OCR_CACHE.popitem(last=False)


def extract_text_from_document_image(file_bytes: bytes, mime_type: str = "image/png") -> Dict[str, Any]:
    t0 = time.perf_counter()
    key = hashlib.sha256(file_bytes).hexdigest()
    cached = _ocr_cache_get(key)
    if cached:
        cached.update(cached=True, elapsed_ms=int((time.perf_counter() - t0) * 1000))
        return cached

    try:
        img = _ocr_prepare(file_bytes)
    except Exception as exc:
        raise ValueError(f"Could not read the scan image: {exc}")

    result = _ocr_gemini(img)
    if result is None or not result["text"]:
        result = _ocr_offline(img)

    if result and result["text"]:
        result["quality"] = round(_ocr_quality(result["text"]), 2)
        result["word_count"] = len(result["text"].split())
        result["cached"] = False
        result["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
        _ocr_cache_put(key, result)
        return result
    # Nothing server-side: the browser runs its own preprocessed Tesseract.js pass.
    return {"text": "", "engine": "fallback_client_tesseract", "confidence": None, "word_count": 0,
            "elapsed_ms": int((time.perf_counter() - t0) * 1000)}


# ==============================================================================
# Image
# ==============================================================================

def gemini_visual_opinion(file_path: str, mime_type: str) -> Dict[str, Any]:
    """
    A general-purpose LLM CANNOT verify a SynthID watermark from a prompt - it will guess.
    So this is treated as a weak, opt-in opinion (ENABLE_GEMINI_AI_CHECK=1) and never as
    verified provenance.
    """
    client = _get_genai_client()
    if not GEMINI_OPINION or not client:
        return {"used": False, "ai_likelihood": None, "details": "Gemini opinion disabled"}
    uploaded = None
    try:
        uploaded = client.files.upload(file=file_path, config={"mime_type": mime_type})
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[uploaded, 'Does this look AI-generated? Return ONLY JSON: '
                                '{"ai_likelihood": 0-100, "reason": "short"}'])
        raw = (resp.text or "").strip().strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
        data = json.loads(raw)
        return {"used": True, "ai_likelihood": float(data.get("ai_likelihood", 50)),
                "details": str(data.get("reason", ""))[:200]}
    except Exception as exc:
        return {"used": False, "ai_likelihood": None, "details": f"Gemini opinion skipped ({exc})"}
    finally:
        if uploaded is not None:
            try:
                client.files.delete(name=uploaded.name)
            except Exception:
                pass


def extract_pixel_frequency_texture_features(img: Image.Image) -> Dict[str, Any]:
    """Weak heuristic. JPEG recompression and social-media resizing also move these numbers,
    so it is kept as a low-weight tiebreaker, never a verdict on its own."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    scale = min(1.0, 512 / max(w, h))
    if scale < 1.0:
        rgb = rgb.resize((max(32, int(w * scale)), max(32, int(h * scale))), Image.Resampling.BILINEAR)
    arr = np.asarray(rgb, dtype=np.float32) / 255.0
    gray = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    lap = (-4.0 * gray[1:-1, 1:-1] + gray[:-2, 1:-1] + gray[2:, 1:-1] + gray[1:-1, :-2] + gray[1:-1, 2:])
    residual_std = float(np.std(lap))
    chroma = (float(np.std(arr[:, :, 0] - arr[:, :, 1])) + float(np.std(arr[:, :, 1] - arr[:, :, 2]))) * 0.5

    gh, gw = gray.shape
    win = (gray - gray.mean()) * (np.hanning(gh)[:, None] * np.hanning(gw)[None, :])
    mag = np.log1p(np.abs(np.fft.fftshift(np.fft.fft2(win))))
    yy, xx = np.ogrid[:gh, :gw]
    r = np.sqrt((yy - gh // 2) ** 2 + (xx - gw // 2) ** 2) / max(1.0, math.hypot(gh // 2, gw // 2))
    low, high = float(mag[r < 0.18].mean()), float(mag[r >= 0.55].mean())
    mid = float(mag[(r >= 0.18) & (r < 0.55)].mean())
    hf_lf = high / max(low, 1e-6)
    hf_vals = mag[r >= 0.55]
    peak = float((hf_vals.max() - hf_vals.mean()) / (hf_vals.std() + 1e-6)) if hf_vals.size else 0.0

    gx = np.diff(gray, axis=1, prepend=gray[:, :1])
    gy = np.diff(gray, axis=0, prepend=gray[:1, :])
    grad_mean = float(np.sqrt(gx ** 2 + gy ** 2).mean())
    # Vectorised 8x8 patch std (replaces a slow nested Python loop)
    ph, pw = (gh // 8) * 8, (gw // 8) * 8
    patches = gray[:ph, :pw].reshape(ph // 8, 8, pw // 8, 8).transpose(0, 2, 1, 3).reshape(-1, 64)
    smooth = float(np.mean(patches.std(axis=1) < 0.015)) if patches.size else 0.0

    score = 45.0
    score += 14.0 if hf_lf < 0.52 else (-8.0 if hf_lf > 0.78 else 0.0)
    score += 12.0 if peak > 6.5 else 0.0
    if smooth > 0.35:
        score += 12.0
    elif smooth < 0.12 and residual_std > 0.045:
        score -= 10.0
    if residual_std < 0.025 and grad_mean < 0.06:
        score += 10.0
    elif residual_std > 0.065 and chroma > 0.03:
        score -= 8.0
    return {
        "classifier_ai_probability": round(max(5.0, min(95.0, score)), 1),
        "pixel_stats": {"laplacian_residual_std": round(residual_std, 4), "chroma_coupling": round(chroma, 4)},
        "frequency_stats": {"hf_to_lf_ratio": round(hf_lf, 4), "mf_to_lf_ratio": round(mid / max(low, 1e-6), 4),
                            "hf_spectral_peakiness": round(peak, 2)},
        "texture_stats": {"gradient_mean": round(grad_mean, 4), "smooth_patch_ratio": round(smooth, 3)},
    }


def _provenance_decision(c2pa_res, wm, meta) -> Optional[Tuple[float, str, str, str]]:
    if c2pa_res.get("ai_provenance_detected"):
        ok = c2pa_res.get("signature_valid")
        conf = float(c2pa_res.get("confidence") or (0.99 if ok else 0.93))
        mode = ("provenance_c2pa_verified" if ok
                else "provenance_c2pa_tampered" if c2pa_res.get("tampered")
                else "provenance_c2pa_unverified_signature")
        return (conf, mode, c2pa_res.get("generator") or "C2PA-declared AI generator",
                "C2PA Content Credentials")
    if wm:
        return 0.98, "invisible_watermark_dwtdct", wm["name"], "Invisible Watermark (DWT-DCT)"
    if meta and meta.get("found"):
        return 0.95, "metadata_ai_marker", meta.get("generator") or "AI metadata marker", "Embedded Metadata"
    return None


def _neural_image_prob(img: Image.Image) -> Tuple[Optional[float], List[str]]:
    """Local trained model (if you have weights) + pretrained HF detectors, averaged in logit space."""
    probs: List[float] = []
    notes: List[str] = []
    local, _, _ = _get_vision_audio_models()
    if local is not None:
        t = IMG_TRANSFORM(img).unsqueeze(0)
        batch = torch.cat([t, torch.flip(t, dims=[3])]).to(DEVICE)  # flip test-time augmentation
        with torch.inference_mode():
            p = float(torch.sigmoid(local(batch)).mean().item())
        probs.append(p)
        notes.append(f"local ConvNeXt {p * 100:.1f}%")
    for name, p in _hf_image_probs([img]):
        probs.append(p)
        notes.append(f"{name.split('/')[-1]} {p * 100:.1f}%")
    return (_mean_prob(probs) if probs else None), notes


INCONCLUSIVE_VERDICT = "Inconclusive: no AI watermark found and no trained detector is available"


def analyze_image(file_bytes: bytes, filename: str, mime_type: str) -> Dict[str, Any]:
    tmp_path = _write_tmp(file_bytes, filename, ".png")
    try:
        try:
            src = Image.open(io.BytesIO(file_bytes))
            src.load()
        except Exception as exc:
            raise ValueError(f"Could not decode image: {exc}")
        meta = check_image_metadata(src, file_bytes)
        img = src.convert("RGB")
        bgr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)

        # Slow / I/O-bound checks run in parallel while the main thread does model inference
        f_c2pa = _POOL.submit(check_c2pa_manifest, tmp_path)
        f_wm = _POOL.submit(check_invisible_watermark, bgr)
        f_gem = _POOL.submit(gemini_visual_opinion, tmp_path, mime_type) if GEMINI_OPINION else None

        forensics = extract_pixel_frequency_texture_features(img)
        neural, notes = _neural_image_prob(img)

        c2pa_res, wm = f_c2pa.result(), f_wm.result()
        gem = f_gem.result() if f_gem else {"used": False, "ai_likelihood": None, "details": "disabled"}

        heur = forensics["classifier_ai_probability"]
        signals = [
            f"C2PA: {c2pa_res['details']}",
            f"Invisible watermark: {wm['name'] + ' (bit match ' + str(wm['bit_accuracy']) + ')' if wm else 'None found'}",
            f"Metadata: {meta['details']}",
            "Neural detectors: " + (" | ".join(notes) if notes else "none loaded"),
            f"Frequency/pixel heuristic (weak, informational): {heur}%",
        ]
        if gem["used"]:
            signals.append(f"Gemini opinion (unverified, low weight): {gem['ai_likelihood']}%")
        extra = {"provenance": {"c2pa": c2pa_res, "invisible_watermark": wm, "metadata": meta, "gemini": gem},
                 "forensics": forensics}

        decision = _provenance_decision(c2pa_res, wm, meta)
        if decision:
            p, mode, gen, wm_type = decision
            return _result("image", filename, p, mode, f"AI-Generated (Provenance: {gen})", signals,
                           wm_detected=True, wm_type=wm_type, generator=gen, **extra)

        capture = bool(c2pa_res.get("camera_capture_claimed"))
        if neural is None and not capture:
            # A hand-written heuristic is not evidence. Say so instead of showing a made-up percentage.
            signals.append("Install/enable a trained detector (see IMAGE_HF_MODELS) for a real score")
            return _result("image", filename, 0.5, "inconclusive_no_trained_detector", INCONCLUSIVE_VERDICT,
                           signals, inconclusive=True, **extra)

        items: List[Tuple[float, float]] = []
        if neural is not None:
            items += [(neural, 1.0), (heur / 100, 0.15)]
        if gem["used"]:
            items.append((gem["ai_likelihood"] / 100, 0.25))
        if capture:
            items.append((0.05, 2.0))  # signed camera capture is strong evidence of a real photo
        p = min(max(_fuse(items), 0.03), 0.95)
        mode = "hybrid_neural_ensemble" if neural is not None else "c2pa_camera_capture"
        human = "Likely Authentic (no AI watermark found; detectors lean human)"
        return _result("image", filename, p, mode, _verdict(p, "Neural Detectors", human), signals, **extra)
    finally:
        _rm(tmp_path)


# ==============================================================================
# Video & Audio
# ==============================================================================

def _audio_windows(path: str, win: float = 5.0, n: int = 3) -> List[np.ndarray]:
    """Up to n 5-second windows spread over the file (was: first 5 seconds only)."""
    try:
        try:
            dur = librosa.get_duration(path=path)
        except TypeError:
            dur = librosa.get_duration(filename=path)
    except Exception:
        dur = None
    if not dur or dur <= 0:
        starts = [0.0]
    else:
        count = min(n, max(1, int(math.ceil(dur / win))))
        starts = list(np.linspace(0.0, max(dur - win, 0.0), count))
    target = int(16000 * win)
    out = []
    for s0 in starts:
        y, _ = librosa.load(path, sr=16000, offset=float(s0), duration=win)
        if len(y) == 0:
            continue
        out.append(np.pad(y, (0, target - len(y))) if len(y) < target else y[:target])
    return out


def analyze_media(file_bytes: bytes, filename: str, mime_type: str, modality: str) -> Dict[str, Any]:
    tmp_path = _write_tmp(file_bytes, filename, ".mp4" if modality == "video" else ".wav")
    try:
        f_c2pa = _POOL.submit(check_c2pa_manifest, tmp_path)
        _, vid_model, aud_model = _get_vision_audio_models()
        probs: List[float] = []
        notes: List[str] = []
        wm_label, wm_detail = "", ""
        meta = {"found": False, "generator": "", "details": "n/a"}
        seal_score: Optional[float] = None

        if modality == "video":
            cap = cv2.VideoCapture(tmp_path)
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if total <= 0:
                cap.release()
                raise ValueError("Unreadable or empty video stream.")
            idxs = np.linspace(0, total - 1, 16, dtype=int)
            wm_check_at = {int(idxs[0]), int(idxs[len(idxs) // 2]), int(idxs[-1])}
            frames, preview, wm = [], [], None
            for n_i, idx in enumerate(idxs):
                cap.set(cv2.CAP_PROP_POS_FRAMES, int(idx))
                ok, frame = cap.read()
                if not ok:
                    continue
                if wm is None and int(idx) in wm_check_at:
                    wm = check_invisible_watermark(frame, max_side=1920)
                pil = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                frames.append(IMG_TRANSFORM(pil))
                if n_i % 3 == 0:  # keep ~6 small frames for the pretrained image detectors
                    small = pil.copy()
                    small.thumbnail((768, 768))
                    preview.append(small)
            cap.release()
            if not frames:
                raise ValueError("Could not decode any frames from the video.")
            if wm:
                wm_label, wm_detail = wm["name"], f"frame watermark, bit match {wm['bit_accuracy']}"
            if vid_model is not None:
                with torch.inference_mode():
                    p = float(torch.sigmoid(vid_model(torch.stack(frames).unsqueeze(0).to(DEVICE))).item())
                probs.append(p)
                notes.append(f"local EfficientNet+BiLSTM {p * 100:.1f}%")
            for name, p in _hf_image_probs(preview):  # frame-level pretrained detectors
                probs.append(p)
                notes.append(f"{name.split('/')[-1]} (avg of {len(preview)} frames) {p * 100:.1f}%")
            try:  # AudioSeal on the video's audio track (needs ffmpeg installed)
                seal_score = _audioseal_score(_audio_windows(tmp_path))
                if seal_score is not None and seal_score >= AUDIOSEAL_THRESHOLD and not wm_label:
                    wm_label, wm_detail = "Meta AudioSeal (audio track)", f"score {seal_score:.2f}"
            except Exception:
                pass
        else:
            windows = _audio_windows(tmp_path)
            if not windows:
                raise ValueError("Unreadable or empty audio stream.")
            meta = check_audio_metadata(tmp_path)
            seal_score = _audioseal_score(windows)
            if seal_score is not None and seal_score >= AUDIOSEAL_THRESHOLD:
                wm_label, wm_detail = "Meta AudioSeal", f"score {seal_score:.2f}"
            if aud_model is not None:
                batch = torch.tensor(np.stack(windows), dtype=torch.float32).to(DEVICE)
                with torch.inference_mode():
                    p = float(torch.sigmoid(aud_model(batch)).mean().item())
                probs.append(p)
                notes.append(f"local Wav2Vec2 {p * 100:.1f}%")
            for name, p in _hf_audio_probs(windows):
                probs.append(p)
                notes.append(f"{name.split('/')[-1]} {p * 100:.1f}%")

        neural = _mean_prob(probs) if probs else None
        c2pa_res = f_c2pa.result()
        signals = [
            f"C2PA: {c2pa_res['details']}",
            f"Embedded watermark: {wm_label + ' (' + wm_detail + ')' if wm_label else 'None detected'}",
            f"AudioSeal score: {f'{seal_score:.2f}' if seal_score is not None else 'n/a'} (threshold {AUDIOSEAL_THRESHOLD})",
            "Neural detectors: " + (" | ".join(notes) if notes else "none loaded"),
        ]
        if modality == "audio":
            signals.append(f"Metadata: {meta['details']}")
        extra = {"provenance": {"c2pa": c2pa_res, "metadata": meta}}

        decision = None
        if c2pa_res.get("ai_provenance_detected"):
            decision = _provenance_decision(c2pa_res, None, None)
        elif wm_label:
            decision = (0.98, f"watermark_{re.sub(r'[^a-z0-9]+', '_', wm_label.lower()).strip('_')}", wm_label,
                        wm_label)
        elif meta["found"]:
            decision = (0.93, "metadata_ai_marker", meta["generator"], "Embedded Metadata")
        if decision:
            p, mode, gen, wm_type = decision
            return _result(modality, filename, p, mode, f"AI-Generated (Provenance: {gen})", signals,
                           wm_detected=True, wm_type=wm_type, generator=gen, **extra)

        capture = bool(c2pa_res.get("camera_capture_claimed"))
        if neural is None and not capture:
            return _result(modality, filename, 0.5, "inconclusive_no_trained_detector", INCONCLUSIVE_VERDICT,
                           signals, inconclusive=True, **extra)
        items: List[Tuple[float, float]] = []
        if neural is not None:
            items.append((neural, 1.0))
        if capture:
            items.append((0.05, 2.0))
        p = min(max(_fuse(items), 0.03), 0.95)
        human = f"Likely Authentic {modality.capitalize()} (no AI watermark found; detectors lean human)"
        return _result(modality, filename, p, f"hybrid_{modality}_neural_ensemble",
                       _verdict(p, f"{modality.capitalize()} Neural Detectors", human), signals, **extra)
    finally:
        _rm(tmp_path)
