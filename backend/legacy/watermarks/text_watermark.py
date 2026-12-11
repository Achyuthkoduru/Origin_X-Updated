import torch
from typing import Dict, Any, List
from transformers import AutoTokenizer

try:
    from synthid_text import detector_frequentist, logits_processing, synthid_mixin
    SYNTHID_AVAILABLE = True
    WATERMARK_CONFIG = synthid_mixin.DEFAULT_WATERMARKING_CONFIG
except ImportError:
    SYNTHID_AVAILABLE = False
    WATERMARK_CONFIG = None

DEVICE = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
SYNTHID_MODEL_ID = "google/gemma-2-2b-it"

_tokenizer = None
_detector = None

ZERO_WIDTH_CHARS = {
    "\u200b": "ZERO WIDTH SPACE",
    "\u200c": "ZERO WIDTH NON-JOINER",
    "\u200d": "ZERO WIDTH JOINER",
    "\u2060": "WORD JOINER",
    "\ufeff": "ZERO WIDTH NO-BREAK SPACE",
}


def _load_synthid():
    global _tokenizer, _detector
    if not SYNTHID_AVAILABLE:
        return None, None
    if _detector is None:
        _tokenizer = AutoTokenizer.from_pretrained(SYNTHID_MODEL_ID)
        logits_proc = logits_processing.SynthIDLogitsProcessor(
            **WATERMARK_CONFIG, top_k=40, temperature=0.7
        )
        _detector = detector_frequentist.FrequentistDetector(
            logits_processor=logits_proc,
            tokenizer=_tokenizer,
        )
    return _tokenizer, _detector


def _check_unicode_watermark(text: str) -> Dict[str, Any]:
    """Detects hidden zero-width characters or Unicode Tag block watermarks (U+E0000–U+E007F)."""
    zw_count = sum(text.count(ch) for ch in ZERO_WIDTH_CHARS)
    tag_count = sum(1 for ch in text if 0xE0000 <= ord(ch) <= 0xE007F)

    if zw_count >= 3 or tag_count >= 1:
        return {
            "found": True,
            "method": "Invisible Unicode / Zero-Width Steganography",
            "source": "Unicode Text Watermark",
            "details": f"Found {zw_count} zero-width characters and {tag_count} hidden Unicode tag characters.",
        }
    return {"found": False}


def detect_text_watermark(text: str) -> Dict[str, Any]:
    if not text or len(text.strip()) < 20:
        return {"error": "Please provide at least 20 characters of text."}

    findings: List[Dict[str, Any]] = []
    p_val = None

    # 1. Google SynthID-Text Watermark Check
    if SYNTHID_AVAILABLE:
        try:
            tokenizer, detector = _load_synthid()
            if tokenizer and detector:
                tokens = tokenizer([text], return_tensors="pt").input_ids.to(DEVICE)
                p_val = float(detector.p_value(tokens)[0])
                if p_val < 0.01:
                    findings.append({
                        "found": True,
                        "method": "Google SynthID-Text (Token-Level Watermark)",
                        "source": "SynthID-Watermarked LLM",
                        "p_value": round(p_val, 6),
                        "details": f"Strong statistical SynthID-Text watermark detected (p-value = {round(p_val, 6)}).",
                    })
        except Exception:
            pass

    # 2. Invisible Unicode Watermark Check
    uni_res = _check_unicode_watermark(text)
    if uni_res.get("found"):
        findings.append(uni_res)

    detected = len(findings) > 0
    return {
        "modality": "text",
        "watermark_detected": detected,
        "synthid_available": SYNTHID_AVAILABLE,
        "synthid_p_value": round(p_val, 6) if p_val is not None else None,
        "watermark_means": [f["method"] for f in findings] if detected else ["None detected"],
        "detected_sources": list({f["source"] for f in findings}) if detected else [],
        "verdict": (
            f"AI Text Watermark Detected ({findings[0]['method']})"
            if detected
            else "No AI Text Watermark Detected"
        ),
        "findings": findings,
    }