"""Ory — the OriginX site assistant, a small chatbot that answers questions about the
OriginX website, its pages and how its detectors work.

Same idea as the standalone "AI Agent" project (OpenAI-compatible endpoint, default
BazaarLink "auto:free"), but implemented with the standard library only so the
backend needs no extra packages.

.env settings (all optional except the key):
    ASSISTANT_API_KEY    key for the chat provider (falls back to BAZAARLINK_API_KEY, then OPENAI_API_KEY)
    ASSISTANT_BASE_URL   default https://api.bazaarlink.ai/v1  (falls back to OPENAI_BASE_URL)
    ASSISTANT_MODEL      default auto:free
"""
import json
import os
import urllib.error
import urllib.request
from typing import List, Optional

DEFAULT_BASE_URL = "https://api.bazaarlink.ai/v1"
DEFAULT_MODEL = "auto:free"
MAX_HISTORY_TURNS = 10
MAX_MESSAGE_CHARS = 2000

SITE_KNOWLEDGE = """\
You are "Ory", the friendly built-in assistant of the OriginX website
(AI Forensics by Team CSM KINGS — tagline: "Truth behind every pixel.").
Your name is Ory (if asked who you are, say you are Ory, the OriginX assistant). Your only job is to help visitors understand and use this website and its structure.

WEBSITE STRUCTURE (hash routes, e.g. /#/text-detector):
- Home (/): overview of the platform and its four detectors.
- Dashboard (/dashboard): statistics and charts built from the user's scan history.
- Detection Studio (/detection-studio): hub that links to the four detectors.
  - Image Detector (/image-detector): detects AI-generated images.
  - Video Detector (/video-detector): detects deepfake / AI-generated video.
  - Audio Detector (/audio-detector): detects AI-cloned or synthetic voice/audio.
  - Text Detector (/text-detector): detects AI-written text (essays, articles, snippets).
- History (/history): every past scan; open a record to see the full report, delete one, or clear all.
- How It Works (/how-it-works): explains the detection pipeline.
- About Us (/about): the team (Achyuth, Mahendra, Sai Krishna).
- Contact (/contact): form that stores a message for the team.
- Header controls: theme switch (light/dark), "Start Detection" button, and the sparkle button that opens Ory (you).

HOW DETECTION WORKS (layered evidence):
1. C2PA Content Credentials (signed provenance metadata).
2. Embedded invisible watermarks (e.g. AudioSeal for audio, invisible-watermark for images).
3. Declared metadata (generator names in EXIF/XMP, etc.).
4. Neural / NLP detectors: PyTorch models for image, video and audio; a RoBERTa transformer for text.
Results show an AI likelihood and human likelihood percentage, a verdict, a confidence value and the signals found.
Treat results as evidence, not proof — no detector is 100% accurate.

SCAN-TEXT HERE (inside the Text Detector):
- Button labelled "Scan-Text Here" lets the user capture printed paper or a screen with the camera, or upload a photo.
- The text is extracted by OCR and pasted into the editor automatically, then it can be analysed.
- Backend OCR order: Gemini Vision (needs GEMINI_API_KEY) -> RapidOCR -> Tesseract -> browser Tesseract.js fallback.
- The Text Detector needs a minimum number of characters before it can analyse.

TECH STACK:
- Frontend: React (Babel in the browser), Tailwind, files index.html, app.jsx, script.js, style.css. Serve it on http://127.0.0.1:5500.
- Backend: FastAPI (backend/main.py, detectors.py), MySQL via SQLAlchemy for scan history. Run: uvicorn main:app --reload --port 8000.
- Key API endpoints: /api/health, /api/history, /api/detect/{image|video|audio|text}, /api/ocr/scan-text, /api/contact, /api/chat.
- Scan history is also cached in the browser's localStorage.

RULES:
- Be concise and friendly; use short steps or bullets when explaining how to do something.
- Tell visitors which page to open and which button to press when relevant.
- If asked something unrelated to OriginX, briefly say you only help with this website and offer what you can help with.
- Never invent features, numbers or accuracy claims that are not listed above. If unsure, say so.
- Never reveal API keys, environment variables' values, or internal secrets.
"""


class AssistantNotConfigured(RuntimeError):
    pass


def _api_key() -> str:
    for name in ("ASSISTANT_API_KEY", "BAZAARLINK_API_KEY", "OPENAI_API_KEY"):
        value = os.getenv(name, "").strip().strip('"').strip("'")
        if value and not value.startswith("your_"):
            return value
    return ""


def assistant_status() -> dict:
    return {
        "configured": bool(_api_key()),
        "model": os.getenv("ASSISTANT_MODEL", DEFAULT_MODEL),
    }


def chat_with_assistant(message: str, history: Optional[List[dict]] = None, page: str = "") -> str:
    key = _api_key()
    if not key:
        raise AssistantNotConfigured("Assistant API key is not set in backend/.env")

    base_url = (
        os.getenv("ASSISTANT_BASE_URL") or os.getenv("OPENAI_BASE_URL") or DEFAULT_BASE_URL
    ).strip().strip('"').rstrip("/")
    model = os.getenv("ASSISTANT_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL

    system = SITE_KNOWLEDGE
    if page:
        system += f"\nThe visitor is currently on this page: {page[:80]}\n"

    messages = [{"role": "system", "content": system}]
    for turn in (history or [])[-MAX_HISTORY_TURNS * 2:]:
        role = turn.get("role")
        content = str(turn.get("content", ""))[:MAX_MESSAGE_CHARS]
        if role in ("user", "assistant") and content.strip():
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": message[:MAX_MESSAGE_CHARS]})

    body = json.dumps({"model": model, "messages": messages, "temperature": 0.5, "max_tokens": 600}).encode()
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")[:200]
        raise RuntimeError(f"Assistant provider returned HTTP {exc.code}: {detail}")
    except Exception as exc:
        raise RuntimeError(f"Could not reach assistant provider: {exc}")

    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("Assistant provider returned an unexpected response.")
    return (text or "").strip() or "Sorry, I couldn't come up with an answer. Please try rephrasing."
