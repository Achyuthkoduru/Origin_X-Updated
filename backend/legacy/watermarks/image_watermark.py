import cv2
from imwatermark import WatermarkDecoder
from typing import Dict, Any, List
from .c2pa_metadata import check_c2pa_watermark, check_image_metadata_watermark

KNOWN_SD_WATERMARKS = {
    "SDV2": "Stable Diffusion v2 / SDXL (Official Invisible Watermark)",
    "StableDiffusionV1": "Stable Diffusion v1 (Official Invisible Watermark)",
}


def _check_invisible_pixel_watermark(file_path: str) -> Dict[str, Any]:
    """Checks for invisible DWT-DCT frequency-domain watermarks (Stable Diffusion / Diffusers)."""
    try:
        bgr = cv2.imread(file_path)
        if bgr is None:
            return {"found": False}

        for method in ("dwtDct", "dwtDctSvd"):
            for bit_len in (32, 136):
                try:
                    decoder = WatermarkDecoder("bytes", bit_len)
                    raw_bytes = decoder.decode(bgr, method)
                    decoded_text = raw_bytes.decode("utf-8", errors="ignore").strip("\x00")
                    for key, label in KNOWN_SD_WATERMARKS.items():
                        if key in decoded_text:
                            return {
                                "found": True,
                                "method": f"Invisible Pixel Watermark ({method})",
                                "source": label,
                                "payload": decoded_text,
                                "details": f"Decoded invisible payload '{key}' using {method}.",
                            }
                except Exception:
                    continue
    except Exception:
        pass
    return {"found": False}


def detect_image_watermark(file_path: str) -> Dict[str, Any]:
    findings: List[Dict[str, Any]] = []

    c2pa_res = check_c2pa_watermark(file_path)
    if c2pa_res.get("found") and c2pa_res.get("ai_declared"):
        findings.append(c2pa_res)

    inv_res = _check_invisible_pixel_watermark(file_path)
    if inv_res.get("found"):
        findings.append(inv_res)

    meta_res = check_image_metadata_watermark(file_path)
    if meta_res.get("found"):
        findings.append(meta_res)

    detected = len(findings) > 0
    return {
        "modality": "image",
        "watermark_detected": detected,
        "watermark_means": [f["method"] for f in findings] if detected else ["None detected"],
        "detected_sources": list({f["source"] for f in findings}) if detected else [],
        "verdict": (
            f"AI Watermark Detected ({findings[0]['source']})"
            if detected
            else "No AI Watermark Detected"
        ),
        "findings": findings,
        "c2pa_present_without_ai_flag": bool(c2pa_res.get("found") and not c2pa_res.get("ai_declared")),
    }