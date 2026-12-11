import torch
import librosa
from mutagen import File as MutagenFile
from audioseal import AudioSeal
from typing import Dict, Any, List
from .c2pa_metadata import check_c2pa_watermark, AI_TOOL_SIGNATURES

_audioseal_detector = None


def _get_audioseal():
    global _audioseal_detector
    if _audioseal_detector is None:
        _audioseal_detector = AudioSeal.load_detector("audioseal_detector_16bits")
    return _audioseal_detector


def _check_audio_tags(file_path: str) -> Dict[str, Any]:
    try:
        audio = MutagenFile(file_path)
        if audio and audio.tags:
            tags_str = str(audio.tags).lower()
            for sig, tool_name in AI_TOOL_SIGNATURES.items():
                if sig in tags_str:
                    return {
                        "found": True,
                        "method": "Audio Container Metadata Tag",
                        "source": tool_name,
                        "details": f"Matched '{sig}' inside audio file tags.",
                    }
    except Exception:
        pass
    return {"found": False}


def detect_audio_watermark(file_path: str) -> Dict[str, Any]:
    findings: List[Dict[str, Any]] = []

    # 1. C2PA Provenance
    c2pa_res = check_c2pa_watermark(file_path)
    if c2pa_res.get("found") and c2pa_res.get("ai_declared"):
        findings.append(c2pa_res)

    # 2. Meta AudioSeal Neural Watermark
    audioseal_prob = 0.0
    try:
        waveform, _ = librosa.load(file_path, sr=16000, mono=True, duration=30.0)
        wav_tensor = torch.tensor(waveform, dtype=torch.float32).unsqueeze(0).unsqueeze(0)
        detector = _get_audioseal()
        with torch.no_grad():
            prob, message = detector.detect_watermark(wav_tensor, sample_rate=16000)
        audioseal_prob = float(prob)
        if audioseal_prob >= 0.5:
            bits = "".join(str(int(b)) for b in message[0].tolist())
            findings.append({
                "found": True,
                "method": "Meta AudioSeal Neural Watermark",
                "source": "AudioSeal-Watermarked AI Audio",
                "confidence": round(audioseal_prob * 100, 2),
                "payload_bits": bits,
                "details": f"AudioSeal watermark detected ({round(audioseal_prob * 100, 1)}% confidence, 16-bit payload: {bits}).",
            })
    except Exception:
        pass

    # 3. Audio File Tags
    tag_res = _check_audio_tags(file_path)
    if tag_res.get("found"):
        findings.append(tag_res)

    detected = len(findings) > 0
    return {
        "modality": "audio",
        "watermark_detected": detected,
        "watermark_means": [f["method"] for f in findings] if detected else ["None detected"],
        "detected_sources": list({f["source"] for f in findings}) if detected else [],
        "audioseal_confidence": round(audioseal_prob * 100, 2),
        "verdict": (
            f"AI Audio Watermark Detected ({findings[0]['source']})"
            if detected
            else "No AI Audio Watermark Detected"
        ),
        "findings": findings,
    }
