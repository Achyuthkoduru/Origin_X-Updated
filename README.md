# OriginX — AI Forensics
**By Team CSM KINGS** · *Truth behind every pixel.*

Detects AI-generated images, video, audio and text using layered evidence:
C2PA Content Credentials → embedded watermarks → declared metadata → neural / NLP detectors.

## Project layout
```
OriginX/
├── frontend/              React (Babel-in-browser) UI: index.html, app.jsx, script.js, style.css
└── backend/               FastAPI service
    ├── main.py            entrypoint  (uvicorn main:app --reload --port 8000)
    ├── detectors.py       C2PA, watermark, metadata, neural/NLP detection + "Scan-Text Here" OCR
    ├── database.py / db_models.py   MySQL (SQLAlchemy)
    ├── models/            local PyTorch detectors (image / video / audio) + _utils.py
    ├── weights/           put image_detector.pth, video_detector.pth, audio_detector.pth here
    ├── legacy/            old app.py + watermarks/ package (superseded, unused)
    ├── .env.example       copy to .env and fill in
    └── requirements.txt
```

## Run
```bash
python -m venv venv && venv\Scripts\activate          # Windows  (source venv/bin/activate on macOS/Linux)
pip install -r backend/requirements.txt
cd backend && cp .env.example .env                       # then edit .env
uvicorn main:app --reload --port 8000
# frontend: serve ./frontend on http://127.0.0.1:5500 (e.g. VS Code Live Server)
```

## Scan-Text Here (OCR)
Backend pipeline: Gemini Vision (needs `GEMINI_API_KEY`, 25 s timeout) → RapidOCR → Tesseract → browser Tesseract.js.
- Every engine gets an orientation-fixed, contrast-normalised, deskewed image and shared text clean-up (hyphenation, ligatures, `wor1d`/`He|lo` slips, spacing).
- Offline engines exit early when the first is clearly good, otherwise the better result is chosen by confidence **and** language quality; sideways/upside-down pages are auto-rotated.
- Speed: identical re-scans are cached, uploads are shrunk to JPEG, the browser OCR worker is pre-loaded and reused, denoising only runs on noisy photos.

## Ory (assistant)
The sparkle button in the header opens **Ory**, the OriginX assistant (`backend/assistant.py`, set `ASSISTANT_API_KEY` in `.env`).

## Notes
- `backend/.env` holds secrets and is git-ignored. Never commit it.
"# Origin_X-Updated" 
