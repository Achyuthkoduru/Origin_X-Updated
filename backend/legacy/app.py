# LEGACY (superseded by backend/main.py + detectors.py). Kept for reference only; not imported anywhere.
import io
import os
import cv2
import torch
import librosa
import tempfile
import numpy as np
from PIL import Image
from pydantic import BaseModel
from torchvision import transforms
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="CSM KINGS API")

origins = [
    "https://your-site.netlify.app",  # Your deployed Netlify frontend URL
    "http://localhost:5500",
    "http://127.0.0.1:5500",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://csm-kings.netlify.app",
        "http://localhost:5500",
        "http://127.0.0.1:5500",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Your existing PyTorch deepfake models
from models import (
    ImageDeepfakeDetector,
    VideoDeepfakeDetector,
    AudioDeepfakeDetector,
)

# New AI watermark & provenance decoders
from watermarks import (
    detect_image_watermark,
    detect_video_watermark,
    detect_audio_watermark,
    detect_text_watermark,
)

app = FastAPI(title="CSM KINGS — Hybrid AI Watermark & Deepfake Detector API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

# Initialize your PyTorch models (loads .pth weights when present)
img_model = ImageDeepfakeDetector(weights_path="weights/image_detector.pth").to(device).eval()
vid_model = VideoDeepfakeDetector(weights_path="weights/video_detector.pth").to(device).eval()
aud_model = AudioDeepfakeDetector(weights_path="weights/audio_detector.pth").to(device).eval()

img_transform = transforms.Compose([
    transforms.Resize((224, 224)),
    transforms.ToTensor(),
    transforms.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
])


class TextRequest(BaseModel):
    text: str


def build_hybrid_response(
    modality: str,
    filename: str,
    watermark_res: dict,
    model_prob: float | None = None,
):
    """Combines watermark findings ('by means of') with PyTorch model probability."""
    wm_detected = bool(watermark_res.get("watermark_detected"))
    wm_means = watermark_res.get("watermark_means", ["None detected"])
    wm_sources = watermark_res.get("detected_sources", [])
    findings = watermark_res.get("findings", [])

    model_ai_pct = round(model_prob * 100, 2) if model_prob is not None else None

    if wm_detected:
        ai_probability = 100.0
        confidence = 100.0
        verdict = f"AI-Generated (Watermark Verified: {wm_sources[0] if wm_sources else wm_means[0]})"
    elif model_prob is not None:
        is_ai = model_prob >= 0.5
        ai_probability = model_ai_pct
        confidence = round((model_prob if is_ai else 1.0 - model_prob) * 100, 2)
        verdict = "Likely AI-Generated (Neural Model)" if is_ai else "Authentic / No Watermark Detected"
    else:
        ai_probability = 0.0
        confidence = 100.0
        verdict = "No AI Watermark Detected"

    return {
        "modality": modality,
        "filename": filename,
        "verdict": verdict,
        "ai_probability": ai_probability,
        "model_ai_probability": model_ai_pct,
        "confidence": confidence,
        "watermark_detected": wm_detected,
        "watermark_means": wm_means,
        "detected_sources": wm_sources,
        "findings": findings,
    }


def _write_temp_file(contents: bytes, filename: str, default_ext: str) -> str:
    ext = os.path.splitext(filename or "")[1] or default_ext
    with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
        tmp.write(contents)
        return tmp.name


@app.get("/api/health")
def health_check():
    return {
        "status": "online",
        "device": str(device),
        "engines": ["watermark_decoders", "pytorch_deepfake_models"],
    }


@app.post("/api/detect/image")
async def detect_image(file: UploadFile = File(...)):
    tmp_path = None
    try:
        contents = await file.read()
        tmp_path = _write_temp_file(contents, file.filename, ".png")

        # Layer 1: Watermark & Provenance (C2PA, DWT-DCT, EXIF/PNG metadata)
        wm_res = detect_image_watermark(tmp_path)

        # Layer 2: Your ConvNeXt ImageDeepfakeDetector
        image = Image.open(io.BytesIO(contents)).convert("RGB")
        tensor = img_transform(image).unsqueeze(0).to(device)
        with torch.no_grad():
            prob = torch.sigmoid(img_model(tensor)).item()

        return build_hybrid_response("image", file.filename, wm_res, prob)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Image processing failed: {str(e)}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


@app.post("/api/detect/video")
async def detect_video(file: UploadFile = File(...), num_frames: int = 16):
    tmp_path = None
    try:
        contents = await file.read()
        tmp_path = _write_temp_file(contents, file.filename, ".mp4")

        # Layer 1: Video Watermarks (C2PA + frame DWT-DCT + AudioSeal audio track)
        wm_res = detect_video_watermark(tmp_path)

        # Layer 2: Your EfficientNet + BiLSTM VideoDeepfakeDetector
        cap = cv2.VideoCapture(tmp_path)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if total_frames <= 0:
            cap.release()
            raise HTTPException(status_code=400, detail="Unreadable or empty video file.")

        indices = np.linspace(0, total_frames - 1, num_frames, dtype=int)
        frames = []
        for idx in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ret, frame = cap.read()
            if ret:
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                frames.append(img_transform(Image.fromarray(rgb)))
        cap.release()

        if not frames:
            raise HTTPException(status_code=400, detail="Could not decode frames from video.")

        video_tensor = torch.stack(frames).unsqueeze(0).to(device)
        with torch.no_grad():
            prob = torch.sigmoid(vid_model(video_tensor)).item()

        return build_hybrid_response("video", file.filename, wm_res, prob)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Video processing failed: {str(e)}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


@app.post("/api/detect/audio")
async def detect_audio(file: UploadFile = File(...)):
    tmp_path = None
    try:
        contents = await file.read()
        tmp_path = _write_temp_file(contents, file.filename, ".wav")

        # Layer 1: Audio Watermarks (Meta AudioSeal + C2PA + tags)
        wm_res = detect_audio_watermark(tmp_path)

        # Layer 2: Your Wav2Vec2 AudioDeepfakeDetector
        waveform, _ = librosa.load(tmp_path, sr=16000, duration=5.0)
        target_len = 16000 * 5
        if len(waveform) < target_len:
            waveform = np.pad(waveform, (0, target_len - len(waveform)))
        else:
            waveform = waveform[:target_len]

        audio_tensor = torch.tensor(waveform, dtype=torch.float32).unsqueeze(0).to(device)
        with torch.no_grad():
            prob = torch.sigmoid(aud_model(audio_tensor)).item()

        return build_hybrid_response("audio", file.filename, wm_res, prob)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Audio processing failed: {str(e)}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


@app.post("/api/detect/text")
async def detect_text(payload: TextRequest):
    wm_res = detect_text_watermark(payload.text)
    if "error" in wm_res:
        raise HTTPException(status_code=400, detail=wm_res["error"])
    return build_hybrid_response("text", "Submitted Text", wm_res, model_prob=None)


# Optional: Serve built CSM KINGS React frontend if frontend/dist exists
DIST_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "frontend", "dist"))
if os.path.isdir(DIST_DIR):
    app.mount("/assets", StaticFiles(directory=os.path.join(DIST_DIR, "assets")), name="assets")

    @app.get("/")
    def serve_frontend():
        return FileResponse(os.path.join(DIST_DIR, "index.html"))