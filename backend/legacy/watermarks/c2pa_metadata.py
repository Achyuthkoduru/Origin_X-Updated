import json
import re
from PIL import Image
from typing import Dict, Any, List

try:
    import c2pa
    C2PA_AVAILABLE = True
except ImportError:
    C2PA_AVAILABLE = False

AI_TOOL_SIGNATURES = {
    "made with google ai": "Google AI (Gemini / Imagen)",
    "google llc": "Google AI (Gemini / Imagen)",
    "google deepmind": "Google DeepMind (SynthID / Imagen)",
    "synthid": "Google SynthID",
    "imagen": "Google Imagen",
    "dall-e": "OpenAI DALL-E",
    "chatgpt": "OpenAI ChatGPT",
    "openai": "OpenAI",
    "midjourney": "Midjourney",
    "firefly": "Adobe Firefly",
    "adobe firefly": "Adobe Firefly",
    "stable diffusion": "Stable Diffusion",
    "comfyui": "ComfyUI (Stable Diffusion)",
    "automatic1111": "Automatic1111 WebUI",
    "leonardo": "Leonardo AI",
    "ideogram": "Ideogram AI",
    "flux": "Black Forest Labs (FLUX)",
    "runway": "RunwayML",
    "sora": "OpenAI Sora",
    "suno": "Suno AI",
    "udio": "Udio AI",
    "elevenlabs": "ElevenLabs",
}

IPTC_AI_URIS = [
    "trainedalgorithmicmedia",
    "compositewithtrainedalgorithmicmedia",
    "algorithmicmedia",
]


def check_c2pa_watermark(file_path: str) -> Dict[str, Any]:
    """Reads C2PA cryptographic Content Credentials from image, audio, or video."""
    if not C2PA_AVAILABLE:
        return {"found": False}

    try:
        reader = c2pa.Reader(file_path)
        store = json.loads(reader.json())
        active_id = store.get("active_manifest")
        if not active_id:
            return {"found": False}

        manifest = store.get("manifests", {}).get(active_id, {})
        claim_generator = manifest.get("claim_generator", "Unknown C2PA Signer")
        full_manifest_str = json.dumps(manifest).lower()

        ai_declared = any(k in full_manifest_str for k in IPTC_AI_URIS)

        # Resolve friendly AI name if recognizable
        source_name = claim_generator
        for sig, friendly in AI_TOOL_SIGNATURES.items():
            if sig in full_manifest_str:
                source_name = friendly
                break

        return {
            "found": True,
            "ai_declared": ai_declared,
            "method": "C2PA Cryptographic Content Credentials",
            "source": source_name,
            "details": f"Signed by {claim_generator}"
            + (" (AI generation explicitly declared)" if ai_declared else " (No AI flag in manifest)"),
        }
    except Exception:
        return {"found": False}


def _scan_raw_xmp_and_iptc(file_path: str) -> str:
    """Extracts full XMP / IPTC / C2PA ASCII text blocks from raw file bytes."""
    try:
        with open(file_path, "rb") as f:
            # Read first 256 KB and last 256 KB where PNG/JPEG/MP4 metadata chunks live
            head = f.read(262144)
            f.seek(0, 2)
            size = f.tell()
            tail = b""
            if size > 262144:
                f.seek(max(262144, size - 262144))
                tail = f.read(262144)

        raw = head + b"\n" + tail
        # Extract printable text runs (catches XMP XML, IPTC Credit, C2PA JSON/JUMBF labels)
        strings = re.findall(rb"[ -~]{6,}", raw)
        return " ".join(s.decode("ascii", errors="ignore") for s in strings).lower()
    except Exception:
        return ""


def check_image_metadata_watermark(file_path: str) -> Dict[str, Any]:
    """Scans full PNG text chunks, EXIF, XMP, and IPTC DigitalSourceType for AI signatures."""
    chunks: List[str] = []

    try:
        with Image.open(file_path) as img:
            for k, v in (img.info or {}).items():
                if isinstance(v, bytes):
                    chunks.append(f"{k}: {v.decode('utf-8', errors='ignore')}")
                else:
                    chunks.append(f"{k}: {str(v)}")

            exif = img.getexif()
            if exif:
                for _, val in exif.items():
                    chunks.append(str(val))

            # ComfyUI / Automatic1111 prompt/workflow chunks
            if "parameters" in img.info or "workflow" in img.info or "prompt" in img.info:
                return {
                    "found": True,
                    "method": "Stable Diffusion Generation Parameters",
                    "source": "Stable Diffusion (ComfyUI / WebUI)",
                    "details": "Found embedded diffusion prompt/workflow metadata chunk.",
                }
    except Exception:
        pass

    # Also scan raw file bytes for XMP/IPTC/C2PA blocks that Pillow may skip
    raw_text = _scan_raw_xmp_and_iptc(file_path)
    combined = (" ".join(chunks).lower() + " " + raw_text).strip()

    matched_tool = None
    matched_sig = None
    for sig, tool_name in AI_TOOL_SIGNATURES.items():
        if sig in combined:
            matched_tool = tool_name
            matched_sig = sig
            break

    has_iptc_ai_uri = any(uri in combined for uri in IPTC_AI_URIS)
    has_c2pa_marker = "c2pa" in combined or "jumb" in combined

    if matched_tool:
        method = (
            "IPTC / XMP Digital Source Type (AI Provenance)"
            if has_iptc_ai_uri
            else "C2PA / Embedded AI Generator Metadata"
            if has_c2pa_marker
            else "Embedded Generator Metadata (PNG/EXIF/XMP)"
        )
        return {
            "found": True,
            "method": method,
            "source": matched_tool,
            "details": f"Matched '{matched_sig}' provenance signature inside image metadata.",
        }

    if has_iptc_ai_uri:
        return {
            "found": True,
            "method": "IPTC Digital Source Type (trainedAlgorithmicMedia)",
            "source": "AI-Generated Media (Unspecified Model)",
            "details": "Found IPTC trainedAlgorithmicMedia declaration in XMP metadata.",
        }

    return {"found": False}