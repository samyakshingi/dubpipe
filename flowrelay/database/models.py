"""Canonical SQLAlchemy 2.0 ORM models for FlowRelay v2.1 (DubPipe-ready)."""

from __future__ import annotations

import enum
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, relationship


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Base class for all FlowRelay SQLAlchemy models."""


class JobStatus(str, enum.Enum):
    """Lifecycle statuses for FlowRelay jobs (stored as String(32))."""

    QUEUED = "QUEUED"
    DUBBING = "DUBBING"
    DUB_PAUSED_NO_KEYS = "DUB_PAUSED_NO_KEYS"
    FAILED_DUB = "FAILED_DUB"
    IN_REVIEW = "IN_REVIEW"
    REGENERATE_REQUESTED = "REGENERATE_REQUESTED"
    APPROVED = "APPROVED"
    PUBLISHING_NOW = "PUBLISHING_NOW"
    PUBLISHED = "PUBLISHED"
    FAILED_PUBLISH = "FAILED_PUBLISH"
    EXPIRED = "EXPIRED"
    DECLINED = "DECLINED"


class MediaType(str, enum.Enum):
    """Media payload format."""

    REEL = "REEL"
    SINGLE_IMAGE = "SINGLE_IMAGE"
    CAROUSEL = "CAROUSEL"


class ReviewStatus(str, enum.Enum):
    """Review status of a post."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    MODIFIED = "MODIFIED"


class Brand(Base):
    """Multi-brand profile with DubPipe dubbing preset defaults."""

    __tablename__ = "brands"

    brand_id = Column(Integer, primary_key=True, autoincrement=True)
    brand_name = Column(String, unique=True, nullable=False)
    tone_prompt = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    dub_enabled = Column(Boolean, default=True, nullable=False)
    dub_config_path = Column(String(255), default="configs/expressive_gemini.yaml", nullable=False)
    dub_target_lang = Column(String(16), default="hi", nullable=False)
    dub_style = Column(String(64), default="light_hinglish", nullable=False)
    dub_voice = Column(String(64), default="auto", nullable=False)
    publish_instagram = Column(Boolean, default=True, nullable=False)
    publish_youtube = Column(Boolean, default=True, nullable=False)

    jobs = relationship("Job", back_populates="brand")
    posts = relationship("Post", back_populates="brand")


class Job(Base):
    """Overarching lifecycle tracker for ingested and dubbed content."""

    __tablename__ = "jobs"
    __table_args__ = (Index("idx_jobs_status", "status"),)

    job_id = Column(Integer, primary_key=True, autoincrement=True)
    brand_id = Column(Integer, ForeignKey("brands.brand_id", ondelete="SET NULL"), nullable=True)
    source_platform = Column(String, nullable=False)
    source_url = Column(String, nullable=True)
    raw_content = Column(JSON, nullable=True)
    status = Column(
        Enum(
            JobStatus,
            native_enum=False,
            length=32,
            create_constraint=False,
            values_callable=lambda obj: [e.value for e in obj],
        ),
        default=JobStatus.QUEUED,
        nullable=False,
    )
    retry_count = Column(Integer, default=0, nullable=False)
    error_log = Column(Text, nullable=True)
    ai_virality_score = Column(Integer, nullable=True)
    ai_confidence_score = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=_utc_now, nullable=False)
    updated_at = Column(DateTime, default=_utc_now, onupdate=_utc_now, nullable=False)

    brand = relationship("Brand", back_populates="jobs")
    posts = relationship("Post", back_populates="job", cascade="all, delete-orphan")
    dub_runs = relationship("DubRun", back_populates="job", cascade="all, delete-orphan")
    editing_sessions = relationship(
        "EditingSession", back_populates="job", cascade="all, delete-orphan"
    )


class Post(Base):
    """Payloads and platform-ready copy linked to a Job."""

    __tablename__ = "posts"
    __table_args__ = (
        Index("idx_posts_phash", "phash"),
        Index("idx_posts_sha256_hash", "sha256_hash"),
    )

    post_id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(Integer, ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False)
    brand_id = Column(Integer, ForeignKey("brands.brand_id", ondelete="SET NULL"), nullable=True)
    headline = Column(String, nullable=True)
    cjp_script = Column(Text, nullable=True)
    cjp_caption = Column(Text, nullable=True)
    hashtags = Column(JSON, nullable=True)
    media_type = Column(
        Enum(
            MediaType,
            native_enum=False,
            length=16,
            create_constraint=False,
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    asset_paths = Column(JSON, nullable=False)
    cover_image_path = Column(String, nullable=True)
    sha256_hash = Column(String, nullable=True)
    phash = Column(String, nullable=True)
    dhash = Column(String, nullable=True)
    review_status = Column(
        Enum(
            ReviewStatus,
            native_enum=False,
            length=16,
            create_constraint=False,
            values_callable=lambda obj: [e.value for e in obj],
        ),
        default=ReviewStatus.PENDING,
        nullable=False,
    )
    approved_at = Column(DateTime, nullable=True)
    target_publish_time = Column(DateTime, nullable=True)
    external_post_id = Column(String, nullable=True)
    external_permalink = Column(String(512), nullable=True)
    publish_instagram_override = Column(Boolean, nullable=True)
    publish_youtube_override = Column(Boolean, nullable=True)

    job = relationship("Job", back_populates="posts")
    brand = relationship("Brand", back_populates="posts")
    analytics = relationship("Analytics", back_populates="post", cascade="all, delete-orphan")
    publications = relationship(
        "PostPublication", back_populates="post", cascade="all, delete-orphan"
    )


class PostPublication(Base):
    """Per-platform publication ledger preventing double-posts across multi-platform fan-out."""

    __tablename__ = "post_publications"
    __table_args__ = (
        UniqueConstraint("post_id", "platform", name="uq_post_publications_post_platform"),
    )

    publication_id = Column(Integer, primary_key=True, autoincrement=True)
    post_id = Column(
        Integer, ForeignKey("posts.post_id", ondelete="CASCADE"), nullable=False, index=True
    )
    platform = Column(String(32), nullable=False)  # "instagram" | "youtube"
    status = Column(String(32), default="PENDING", nullable=False)  # PENDING|PUBLISHED|FAILED|SKIPPED
    external_post_id = Column(String(255), nullable=True)
    external_permalink = Column(String(512), nullable=True)
    retry_count = Column(Integer, default=0, nullable=False)
    error_log = Column(Text, nullable=True)
    published_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=_utc_now, nullable=False)
    updated_at = Column(DateTime, default=_utc_now, onupdate=_utc_now, nullable=False)

    post = relationship("Post", back_populates="publications")


class DubRun(Base):
    """Links a FlowRelay Job to a headless DubPipe subprocess workspace and output."""

    __tablename__ = "dub_runs"

    dub_run_id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(
        Integer, ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False, index=True
    )
    dubpipe_job_id = Column(String(128), nullable=False, index=True)
    dub_config = Column(String(255), nullable=False)
    target_lang = Column(String(16), nullable=False)
    voice_used = Column(String(64), nullable=True)
    genre_archetype = Column(String(64), nullable=True)
    output_mp4_path = Column(String(512), nullable=True)
    staged_media_filename = Column(String(255), nullable=True)
    qc_passed = Column(Boolean, nullable=True)
    qc_summary_json = Column(JSON, nullable=True)
    models_used = Column(String(255), nullable=True)
    fallback_used = Column(Boolean, default=False, nullable=False)
    pause_stage = Column(String(32), nullable=True)  # "dub" | "caption"
    pause_retry_at = Column(DateTime, nullable=True)
    error_log = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_utc_now, nullable=False)
    updated_at = Column(DateTime, default=_utc_now, onupdate=_utc_now, nullable=False)

    job = relationship("Job", back_populates="dub_runs")


class EditingSession(Base):
    """Persists active Telegram DM editing mode across bot restarts."""

    __tablename__ = "editing_sessions"

    chat_id = Column(String(64), primary_key=True)
    job_id = Column(Integer, ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False)
    mode = Column(String(32), nullable=False)  # "caption" | "dub_feedback"
    created_at = Column(DateTime, default=_utc_now, nullable=False)

    job = relationship("Job", back_populates="editing_sessions")


class Analytics(Base):
    """Performance metrics scraped post-publication."""

    __tablename__ = "analytics"

    analytics_id = Column(Integer, primary_key=True, autoincrement=True)
    post_id = Column(Integer, ForeignKey("posts.post_id", ondelete="CASCADE"), nullable=False)
    platform = Column(String, nullable=False)
    external_post_id = Column(String, nullable=True)
    impressions = Column(Integer, default=0, nullable=False)
    reach = Column(Integer, default=0, nullable=False)
    likes = Column(Integer, default=0, nullable=False)
    comments = Column(Integer, default=0, nullable=False)
    shares = Column(Integer, default=0, nullable=False)
    saves = Column(Integer, default=0, nullable=False)
    watch_time_seconds = Column(Float, default=0.0, nullable=False)
    fetched_at = Column(DateTime, default=_utc_now, nullable=False)

    post = relationship("Post", back_populates="analytics")
