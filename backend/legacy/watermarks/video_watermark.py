import os
import cv2
import tempfile
import subprocess
from typing import Dict, Any, List
from .c2pa_metadata import check_c2pa_watermark
from .image_watermark import _check_invisible_pixel_watermark
from .audio_watermark import detect_audio_watermark


def detect_video_watermark(file_path: str, max_frames: int = 6) -> Dict[str, Any]:
    findings: List[Dict[str, Any]] = []

    # 1. C2PA Video Container Manifest
    c2pa_res = check_c2pa_watermark(file_path)
    if c2pa_res.get("found") and c2pa_res.get("ai_declared"):
        findings.append(c2pa_res)

    # 2. Sample Frames for Invisible Pixel Watermarks
    cap = cv2.VideoCapture(file_path)
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    frames_checked = 0

    if total_frames > 0:
        step = max(1, total_frames // max_frames)
        with tempfile.TemporaryDirectory() as tmpdir:
            for idx in range(0, total_frames, step):
                if frames_checked >= max_frames:
                    break
                cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                ret, frame = cap.read()
                if not ret:
                    continue
                frames_checked += 1
                frame_path = os.path.join(tmpdir, f"frame_{idx}.png")
                cv2.imwrite(frame_path, frame)
                frame_wm = _check_invisible_pixel_watermark(frame_path)
                if frame_wm.get("found"):
                    frame_wm["details"] += f" (Detected on frame #{idx})"
                    findings.append(frame_wm)
                    break
    cap.release()

    # 3. Extract Audio Track & Run AudioSeal
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_audio:
        tmp_audio_path = tmp_audio.name

    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", file_path,
                "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1",
                tmp_audio_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        if os.path.exists(tmp_audio_path) and os.path.getsize(tmp_audio_path) > 1000:
            audio_res = detect_audio_watermark(tmp_audio_path)
            if audio_res.get("watermark_detected"):
                for af in audio_res["findings"]:
                    af["method"] = f"Video Audio Track → {af['method']}"
                    findings.append(af)
    except Exception:
        pass
    finally:
        if os.path.exists(tmp_audio_path):
            os.remove(tmp_audio_path)

    detected = len(findings) > 0
    return {
        "modality": "video",
        "watermark_detected": detected,
        "frames_checked": frames_checked,
        "watermark_means": [f["method"] for f in findings] if detected else ["None detected"],
        "detected_sources": list({f["source"] for f in findings}) if detected else [],
        "verdict": (
            f"AI Video Watermark Detected ({findings[0]['source']})"
            if detected
            else "No AI Video Watermark Detected"
        ),
        "findings": findings,
    }