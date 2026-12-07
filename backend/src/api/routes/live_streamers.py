"""API endpoints for managing live streamers and real-time auto-clipping."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import get_config
from ...database import get_db
from ...services.live_stream_service import LiveStreamService
from ...auth_headers import get_authenticated_user_id
from ...media.streamer_face_model import enroll_streamer_from_channel, get_streamer_face_profile
from ...services.live_clipper.buffer_manager import _ffmpeg_path
from sqlalchemy import text

router = APIRouter(prefix="/live-streamers", tags=["live-streamers"])
logger = logging.getLogger(__name__)


class AddStreamerRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    platform: str = Field(..., pattern="^(youtube|twitch|kick)$")
    identifier: str = Field(..., min_length=1, max_length=500, description="Channel handle, URL, or username")
    buffer_minutes: int = Field(default=10, ge=3, le=30)
    min_virality_score: int = Field(default=0, ge=0, le=95)
    clip_format: str = Field(default="40_60", pattern="^(40_60|crop)$")


class ToggleStreamerRequest(BaseModel):
    is_active: bool


class UpdateFormatRequest(BaseModel):
    clip_format: str = Field(..., pattern="^(40_60|crop)$")


@router.get("/")
async def list_streamers(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    """List all tracked live streamers for the authenticated user."""
    user_id = get_authenticated_user_id(request, get_config())
    return await LiveStreamService.list_streamers(db, user_id)


@router.post("/")
async def add_streamer(
    payload: AddStreamerRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Register a new live streamer to watch."""
    user_id = get_authenticated_user_id(request, get_config())
    try:
        return await LiveStreamService.add_streamer(
            db=db,
            user_id=user_id,
            name=payload.name,
            platform=payload.platform,
            identifier=payload.identifier,
            buffer_minutes=payload.buffer_minutes,
            min_virality_score=payload.min_virality_score,
            clip_format=payload.clip_format,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("Failed to add streamer: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to add streamer: {e}")


@router.post("/{streamer_id}/toggle")
async def toggle_streamer(
    streamer_id: str,
    payload: ToggleStreamerRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Pause or resume monitoring a streamer."""
    user_id = get_authenticated_user_id(request, get_config())
    success = await LiveStreamService.toggle_streamer(db, user_id, streamer_id, payload.is_active)
    if not success:
        raise HTTPException(status_code=404, detail="Streamer not found")
    return {"status": "ok", "is_active": payload.is_active}


@router.post("/{streamer_id}/format")
async def update_streamer_format(
    streamer_id: str,
    payload: UpdateFormatRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Update clipping layout format preference for a streamer ('40_60' or 'crop')."""
    user_id = get_authenticated_user_id(request, get_config())
    success = await LiveStreamService.update_streamer_format(db, user_id, streamer_id, payload.clip_format)
    if not success:
        raise HTTPException(status_code=404, detail="Streamer not found")
    return {"status": "ok", "clip_format": payload.clip_format}


@router.delete("/{streamer_id}")
async def delete_streamer(
    streamer_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Remove a streamer from the watch list."""
    user_id = get_authenticated_user_id(request, get_config())
    success = await LiveStreamService.delete_streamer(db, user_id, streamer_id)
    if not success:
        raise HTTPException(status_code=404, detail="Streamer not found")
    return {"status": "ok", "deleted": True}


@router.get("/{streamer_id}/clips")
async def get_streamer_clips(
    streamer_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    """Return all instant clips generated for a streamer."""
    get_authenticated_user_id(request, get_config())
    return await LiveStreamService.get_streamer_clips(db, streamer_id)


@router.delete("/clips/{clip_id}")
async def delete_live_clip(
    clip_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Delete a single generated clip from both disk and Postgres."""
    user_id = get_authenticated_user_id(request, get_config())
    deleted = await LiveStreamService.delete_clip(db, user_id, clip_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Clip not found")
    return {"status": "ok", "deleted": True, "clip_id": clip_id}


@router.get("/{streamer_id}/face-model")
async def get_streamer_face_model_status(
    streamer_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Check whether an in-memory/saved facial identity model exists for this streamer."""
    user_id = get_authenticated_user_id(request, get_config())
    res = await db.execute(
        text("SELECT id, name, channel_handle FROM live_streamers WHERE id = :id AND user_id = :user_id"),
        {"id": streamer_id, "user_id": user_id},
    )
    row = res.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Streamer not found")
    prof = get_streamer_face_profile(row.name, streamer_id=row.id, channel_handle=row.channel_handle)
    if not prof:
        return {"has_model": False, "streamer_id": row.id, "streamer_name": row.name}
    return {
        "has_model": True,
        "streamer_id": row.id,
        "streamer_name": row.name,
        "embedding_count": len(prof.get("embeddings") or []),
        "sample_count": prof.get("sample_count", 0),
        "source_label": prof.get("source_label"),
        "updated_at": prof.get("updated_at"),
    }


@router.post("/{streamer_id}/face-model/enroll")
async def enroll_streamer_face_model(
    streamer_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Synchronously (re-)build the streamer's facial identity model from their live stream or VODs."""
    import asyncio
    user_id = get_authenticated_user_id(request, get_config())
    res = await db.execute(
        text("SELECT id, name, platform, channel_url, channel_handle, is_live, current_stream_url FROM live_streamers WHERE id = :id AND user_id = :user_id"),
        {"id": streamer_id, "user_id": user_id},
    )
    row = res.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Streamer not found")
    prof = await asyncio.to_thread(
        enroll_streamer_from_channel,
        row.platform,
        row.channel_url,
        row.name,
        streamer_id=row.id,
        channel_handle=row.channel_handle,
        stream_url=row.current_stream_url if row.is_live else None,
        ffmpeg_bin=_ffmpeg_path(),
    )
    if not prof:
        raise HTTPException(status_code=422, detail=f"Could not detect a clear face for {row.name} yet")
    return {
        "status": "ok",
        "has_model": True,
        "embedding_count": len(prof.get("embeddings") or []),
        "source_label": prof.get("source_label"),
        "updated_at": prof.get("updated_at"),
    }
