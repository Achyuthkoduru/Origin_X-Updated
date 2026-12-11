from datetime import datetime, timezone
from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, Text
from database import Base


class ScanRecord(Base):
    __tablename__ = "scan_records"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    modality = Column(String(20), index=True, nullable=False)       # image, video, audio, text
    filename = Column(String(255), nullable=False)
    file_size_bytes = Column(Integer, default=0)
    ai_probability = Column(Float, nullable=False)
    human_probability = Column(Float, nullable=False)
    confidence = Column(Float, nullable=False)
    verdict = Column(String(120), nullable=False)
    detection_mode = Column(String(100), default="pixel_frequency_texture_fallback")
    watermark_detected = Column(Boolean, default=False)
    watermark_type = Column(String(120), default="None")
    ai_generator = Column(String(120), default="")
    signals_json = Column(Text, default="[]")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class ContactMessage(Base):
    __tablename__ = "contact_messages"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    name = Column(String(120), nullable=False)
    email = Column(String(150), nullable=False)
    subject = Column(String(200), nullable=False)
    message = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))