import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from uuid import uuid4

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, status
from jwt import PyJWTError
from pydantic import BaseModel, Field

from app.core.ai_quota import consume_daily_ai_call
from app.core.config import settings
from app.core.deps import get_current_profile
from app.db.supabase import supabase_admin
from app.services.minigame_service import get_minigame_state
from app.schemas.minigame import (
    MiniGameEvaluationRequest,
    MiniGameEvaluationResponse,
)
from app.services.minigame_ai_service import (
    MiniGameAIError,
    evaluate_minigame_answer,
)

router = APIRouter()

_MINIGAME_RUN_TTL = timedelta(hours=2)
_MAX_XP_PER_SAVE = 350
_MAX_XP_PER_RUN = 1500
_RUN_LOCK = threading.Lock()
_RUN_AWARDED_XP: dict[str, tuple[float, int]] = {}


class MiniGameProgress(BaseModel):
    run_token: str = Field(min_length=20, max_length=4096)
    xp: int = Field(default=0, ge=0, le=_MAX_XP_PER_SAVE)
    word_ids: list[int] = Field(default_factory=list, max_length=120)
    use_boost: bool = False


def _issue_run_token(user_id: str, card_ids: list[int]) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "sub": user_id,
            "jti": uuid4().hex,
            "purpose": "minigame_run",
            "word_ids": card_ids,
            "exp": now + _MINIGAME_RUN_TTL,
        },
        settings.SUPABASE_SECRET_KEY,
        algorithm="HS256",
    )


def _verify_and_reserve_run_xp(
    user_id: str,
    run_token: str,
    requested_xp: int,
    requested_word_ids: list[int],
) -> list[int]:
    try:
        payload = jwt.decode(
            run_token,
            settings.SUPABASE_SECRET_KEY,
            algorithms=["HS256"],
        )
    except PyJWTError as exc:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Phiên chơi mini game không hợp lệ hoặc đã hết hạn.",
        ) from exc

    if payload.get("purpose") != "minigame_run" or payload.get("sub") != user_id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Phiên chơi mini game không thuộc tài khoản này.",
        )

    jti = str(payload.get("jti") or "")
    if not jti:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Phiên chơi mini game không hợp lệ.")

    allowed_ids = {
        int(wid) for wid in (payload.get("word_ids") or []) if isinstance(wid, int) and wid > 0
    }
    valid_word_ids = [
        wid for wid in set(requested_word_ids) if isinstance(wid, int) and wid in allowed_ids
    ]

    now_ts = datetime.now(timezone.utc).timestamp()
    exp_ts = float(payload.get("exp") or (now_ts + 7200))
    with _RUN_LOCK:
        # Dọn các run đã hết hạn
        expired = [k for k, (exp, _) in _RUN_AWARDED_XP.items() if exp < now_ts]
        for k in expired:
            _RUN_AWARDED_XP.pop(k, None)

        _, awarded_so_far = _RUN_AWARDED_XP.get(jti, (exp_ts, 0))
        if awarded_so_far + requested_xp > _MAX_XP_PER_RUN:
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "Đã đạt giới hạn XP cho phiên chơi mini game này.",
            )
        _RUN_AWARDED_XP[jti] = (exp_ts, awarded_so_far + requested_xp)

    return valid_word_ids


@router.post("/evaluate", response_model=dict)
def evaluate_answer(
    payload: MiniGameEvaluationRequest,
    profile: Dict[str, Any] = Depends(get_current_profile),
):
    """Evaluate one attack, judging structure and meaning only (never capitalization)."""
    consume_daily_ai_call(profile)
    try:
        evaluation: MiniGameEvaluationResponse = evaluate_minigame_answer(payload)
        return {"status": "success", "data": evaluation.model_dump()}
    except MiniGameAIError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Bộ chấm AI mini game hiện không khả dụng. Chưa ghi nhận lượt đánh.",
        ) from exc


@router.get("/state")
def get_state(
    card_count: int = Query(default=60, ge=6, le=120),
    language: Optional[str] = Query(default=None),
    profile: Dict[str, Any] = Depends(get_current_profile),
):
    """Return the authenticated player's vocabulary and RAG rules for the mini game."""
    try:
        state = get_minigame_state(profile, card_count, language)
        card_ids = [
            int(card["id"])
            for card in (state.get("cards") or [])
            if isinstance(card, dict) and isinstance(card.get("id"), int)
        ]
        state["run_token"] = _issue_run_token(str(profile["id"]), card_ids)
        return {"status": "success", "data": state}
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Không thể tải dữ liệu mini game từ cơ sở dữ liệu.",
        ) from exc


@router.post("/progress")
def save_progress(
    payload: MiniGameProgress,
    profile: Dict[str, Any] = Depends(get_current_profile),
):
    """Persist the completed run with server-signed run_token and XP caps."""
    user_id = str(profile["id"])
    valid_word_ids = _verify_and_reserve_run_xp(
        user_id, payload.run_token, payload.xp, payload.word_ids
    )
    try:
        if valid_word_ids:
            existing = (
                supabase_admin.table("user_words")
                .select("word_id,mastery_level,review_count")
                .eq("user_id", user_id)
                .in_("word_id", valid_word_ids)
                .execute()
                .data
                or []
            )
            by_word_id = {row["word_id"]: row for row in existing} # type: ignore
            reviewed_at = datetime.now(timezone.utc)
            rows = []
            for word_id in valid_word_ids:
                current = by_word_id.get(word_id, {})
                mastery = min(5, int(current.get("mastery_level") or 0) + 1) # type: ignore
                rows.append(
                    {
                        "user_id": user_id,
                        "word_id": word_id,
                        "mastery_level": mastery,
                        "review_count": int(current.get("review_count") or 0) + 1, # type: ignore
                        "last_reviewed_at": reviewed_at.isoformat(),
                        "next_review_at": (reviewed_at + timedelta(days=max(1, mastery))).isoformat(),
                    }
                )
            supabase_admin.table("user_words").upsert(
                rows, on_conflict="user_id,word_id"
            ).execute()

        xp = payload.xp
        boost = None
        if payload.use_boost:
            try:
                boost = supabase_admin.rpc(
                    "consume_shop_boost", {"p_user_id": user_id}
                ).execute().data
            except Exception:
                boost = None
            if boost:
                xp = int(xp * float(boost["multiplier"]))

        activity = supabase_admin.rpc(
            "record_lesson_activity",
            {"p_user_id": user_id, "p_xp": xp},
        ).execute().data
        return {"status": "success", "data": {"xp": xp, "boost": boost, "activity": activity}}
    except Exception as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Không thể lưu tiến độ mini game.",
        ) from exc
