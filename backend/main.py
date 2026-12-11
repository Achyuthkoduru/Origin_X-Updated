import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy.orm import Session

load_dotenv(Path(__file__).resolve().parent / ".env")

from assistant import AssistantNotConfigured, assistant_status, chat_with_assistant  # noqa: E402
from database import Base, check_db_connection, engine, get_db  # noqa: E402
from db_models import ContactMessage, ScanRecord  # noqa: E402
from detectors import (  # noqa: E402
    analyze_image,
    analyze_media,
    analyze_text,
    extract_text_from_document_image,
    warmup,
)

# Automatically creates scan_records & contact_messages tables
try:
    Base.metadata.create_all(bind=engine)
except Exception as _exc:
    print(f"[WARN] Could not create tables at startup: {_exc}")

MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "50"))
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "").strip()
_ENGINE_STATUS: dict = {}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Load models once at startup (in a worker thread) so the first request isn't slow
    global _ENGINE_STATUS
    try:
        _ENGINE_STATUS = await run_in_threadpool(warmup)
    except Exception as exc:  # never let a model-download problem stop the API from starting
        _ENGINE_STATUS = {"warmup_error": str(exc)}
        print(f"[WARN] Warm-up failed, models will lazy-load on first request: {exc}")
    yield


app = FastAPI(title="OriginX API by Team CSM KINGS — Hybrid C2PA, NLP & Deepfake Detector", lifespan=lifespan)


def require_admin(x_api_key: str = Header(default="")):
    """Protects destructive endpoints when ADMIN_API_KEY is set in .env."""
    if ADMIN_API_KEY and not secrets.compare_digest(x_api_key, ADMIN_API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing API key.")


async def read_upload(file: UploadFile, label: str) -> bytes:
    """Reads in chunks and rejects oversized uploads instead of loading them into RAM."""
    limit = MAX_UPLOAD_MB * 1024 * 1024
    buf = bytearray()
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit:
            raise HTTPException(status_code=413, detail=f"File too large (max {MAX_UPLOAD_MB} MB).")
    if not buf:
        raise HTTPException(status_code=400, detail=f"Uploaded {label} file is empty.")
    return bytes(buf)


async def run_detector(fn, *args):
    """Runs CPU/GPU-heavy detection off the event loop so other requests keep flowing."""
    try:
        return await run_in_threadpool(fn, *args)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


allowed_origins = [
    "https://originx-updated-frontend.vercel.app",
    "https://originx-updated-frontend-3rx1.vercel.app",
    "https://csm-kings.netlify.app",
    "http://localhost:5500",
    "http://127.0.0.1:5500",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]
extra_origin = os.getenv("FRONTEND_ORIGIN", "").strip().rstrip("/")
if extra_origin and extra_origin not in allowed_origins:
    allowed_origins.append(extra_origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class TextAnalyzeRequest(BaseModel):
    text: str


class ChatTurn(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    message: str
    history: list[ChatTurn] = []
    page: str = ""


class ContactRequest(BaseModel):
    name: str
    email: str
    subject: str
    message: str


def _format_size(bytes_val: int) -> str:
    n = int(bytes_val or 0)
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.2f} MB"
    return f"{n / (1024 * 1024 * 1024):.2f} GB"


def _save_scan_record(db: Session, result: dict, file_size_bytes: int = 0) -> Optional[int]:
    try:
        record = ScanRecord(
            modality=result.get("modality", "unknown"),
            filename=str(result.get("filename", "unknown"))[:255],
            file_size_bytes=file_size_bytes,
            ai_probability=float(result.get("ai_probability", 0.0)),
            human_probability=float(result.get("human_probability", 0.0)),
            confidence=float(result.get("confidence", 0.0)),
            verdict=str(result.get("verdict", ""))[:120],
            detection_mode=(result.get("signals") or ["hybrid"])[0].replace("Detection Mode: ", "")[:100],
            watermark_detected=bool(result.get("watermark_detected", False)),
            watermark_type=str(result.get("watermark_type", "None"))[:120],
            ai_generator=str(result.get("ai_generator", ""))[:120],
            signals_json=json.dumps(result.get("signals", [])),
        )
        db.add(record)
        db.commit()
        db.refresh(record)
        result["db_id"] = record.id
        return record.id
    except Exception as exc:
        db.rollback()
        print(f"[WARN] Failed to persist ScanRecord to database: {exc}")
        return None


@app.get("/health")
@app.get("/api/health")
def health_check():
    return {
        "status": "online",
        "database": check_db_connection(),
        "engines": _ENGINE_STATUS,
        "nlp_text_model": os.getenv("TEXT_DETECTOR_MODEL", "roberta-base-openai-detector"),
        "gemini_key_configured": bool(
            os.getenv("GEMINI_API_KEY")
            and os.getenv("GEMINI_API_KEY") != "your_gemini_api_key_here"
        ),
    }


@app.get("/history")
@app.get("/api/history")
def get_scan_history(limit: int = 100, db: Session = Depends(get_db)):
    records = (
        db.query(ScanRecord)
        .order_by(ScanRecord.created_at.desc(), ScanRecord.id.desc())
        .limit(limit)
        .all()
    )
    items = []
    for r in records:
        ai_pct = min(100, max(0, round(float(r.ai_probability or 0))))
        human_pct = 100 - ai_pct
        items.append(
            {
                "id": f"db-{r.id}",
                "db_id": r.id,
                "category": r.modality,
                "name": r.filename,
                "sizeLabel": _format_size(r.file_size_bytes),
                "aiLikelihood": ai_pct,
                "humanLikelihood": human_pct,
                "demoConfidence": f"DB • {r.confidence}% Conf.",
                "status": "DB Verified",
                "isBackendLive": True,
                "watermark": {
                    "detected": bool(r.watermark_detected),
                    "type": r.watermark_type or "None",
                    "generator": r.ai_generator or "",
                    "details": "",
                },
                "summaryHeadline": r.verdict,
                "findings": json.loads(r.signals_json or "[]"),
                "highlightedSegments": [],
                "timestamp": r.created_at.isoformat() if r.created_at else None,
            }
        )
    return items


@app.delete("/history/{record_id}")
@app.delete("/api/history/{record_id}")
def delete_scan_record(record_id: int, db: Session = Depends(get_db), _=Depends(require_admin)):
    record = db.query(ScanRecord).filter(ScanRecord.id == record_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Scan record not found.")
    db.delete(record)
    db.commit()
    return {"status": "deleted", "id": record_id}


@app.delete("/history")
@app.delete("/api/history")
def clear_all_scan_records(db: Session = Depends(get_db), _=Depends(require_admin)):
    deleted_count = db.query(ScanRecord).delete()
    db.commit()
    return {"status": "cleared", "deleted": deleted_count}


@app.post("/contact")
@app.post("/api/contact")
def submit_contact_message(payload: ContactRequest, db: Session = Depends(get_db)):
    if not payload.name.strip() or not payload.email.strip() or not payload.message.strip():
        raise HTTPException(status_code=400, detail="Name, email, and message are required.")
    msg = ContactMessage(
        name=payload.name.strip(),
        email=payload.email.strip(),
        subject=payload.subject.strip() or "General Inquiry",
        message=payload.message.strip(),
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return {"status": "saved", "id": msg.id}


@app.get("/chat/status")
@app.get("/api/chat/status")
def chat_status():
    return assistant_status()


@app.post("/chat")
@app.post("/api/chat")
async def chat_endpoint(payload: ChatRequest):
    if not payload.message or not payload.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")
    try:
        reply = await run_in_threadpool(
            chat_with_assistant,
            payload.message.strip(),
            [t.model_dump() for t in payload.history],
            payload.page,
        )
    except AssistantNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"reply": reply}


@app.post("/ocr/scan-text")
@app.post("/api/ocr/scan-text")
async def scan_text_ocr_endpoint(file: UploadFile = File(...)):
    file_bytes = await read_upload(file, "scan image")
    return await run_detector(extract_text_from_document_image, file_bytes, file.content_type or "image/png")


@app.post("/analyze/text")
@app.post("/detect/text")
@app.post("/api/analyze/text")
@app.post("/api/detect/text")
async def analyze_text_endpoint(payload: TextAnalyzeRequest, db: Session = Depends(get_db)):
    if not payload.text or not payload.text.strip():
        raise HTTPException(status_code=400, detail="Text cannot be empty.")
    if len(payload.text) > 200_000:
        raise HTTPException(status_code=413, detail="Text too long (max 200,000 characters).")
    result = await run_detector(analyze_text, payload.text)
    _save_scan_record(db, result, file_size_bytes=len(payload.text.encode("utf-8")))
    return result


@app.post("/detect/image")
@app.post("/api/detect/image")
async def detect_image_endpoint(file: UploadFile = File(...), db: Session = Depends(get_db)):
    file_bytes = await read_upload(file, "image")
    result = await run_detector(
        analyze_image,
        file_bytes,
        file.filename or "image_upload.png",
        file.content_type or "image/png",
    )
    _save_scan_record(db, result, file_size_bytes=len(file_bytes))
    return result


@app.post("/detect/video")
@app.post("/api/detect/video")
async def detect_video_endpoint(file: UploadFile = File(...), db: Session = Depends(get_db)):
    file_bytes = await read_upload(file, "video")
    result = await run_detector(
        analyze_media,
        file_bytes,
        file.filename or "video_upload.mp4",
        file.content_type or "video/mp4",
        "video",
    )
    _save_scan_record(db, result, file_size_bytes=len(file_bytes))
    return result


@app.post("/detect/audio")
@app.post("/api/detect/audio")
async def detect_audio_endpoint(file: UploadFile = File(...), db: Session = Depends(get_db)):
    file_bytes = await read_upload(file, "audio")
    result = await run_detector(
        analyze_media,
        file_bytes,
        file.filename or "audio_upload.wav",
        file.content_type or "audio/wav",
        "audio",
    )
    _save_scan_record(db, result, file_size_bytes=len(file_bytes))
    return result


@app.post("/analyze/media")
@app.post("/detect/media")
@app.post("/api/analyze/media")
@app.post("/api/detect/media")
async def analyze_media_endpoint(
    file: UploadFile = File(...),
    modality: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
):
    file_bytes = await read_upload(file, "media")

    filename = file.filename or "upload"
    mime_type = file.content_type or "application/octet-stream"
    detected_modality = (modality or "").lower().strip()

    if detected_modality not in {"image", "audio", "video"}:
        if mime_type.startswith("image/"):
            detected_modality = "image"
        elif mime_type.startswith("audio/"):
            detected_modality = "audio"
        elif mime_type.startswith("video/"):
            detected_modality = "video"
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported file type '{mime_type}'.")

    if detected_modality == "image":
        result = await run_detector(analyze_image, file_bytes, filename, mime_type)
    else:
        result = await run_detector(analyze_media, file_bytes, filename, mime_type, detected_modality)

    _save_scan_record(db, result, file_size_bytes=len(file_bytes))
    return result


# Serve built frontend if present; otherwise respond to Render GET/HEAD health checks
DIST_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "frontend", "dist"))
if os.path.isdir(DIST_DIR):
    app.mount("/assets", StaticFiles(directory=os.path.join(DIST_DIR, "assets")), name="assets")

    @app.api_route("/", methods=["GET", "HEAD"])
    def serve_frontend():
        return FileResponse(os.path.join(DIST_DIR, "index.html"))
else:
    @app.api_route("/", methods=["GET", "HEAD"])
    def root_status():
        return {"status": "online", "service": "OriginX API"}
