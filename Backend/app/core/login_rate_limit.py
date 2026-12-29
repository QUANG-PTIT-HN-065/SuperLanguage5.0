import hashlib
import hmac
import logging
import threading
import time
from collections import deque

from fastapi import HTTPException, Request, status

from app.core.config import settings
from app.db.supabase import supabase_admin

logger = logging.getLogger(__name__)
_OTP_RATE_LOCK = threading.Lock()
_OTP_BUCKETS: dict[str, deque[float]] = {}
_OTP_WINDOW_SECONDS = 300.0
_OTP_MAX_PER_BUCKET = 5


def _client_ip(request: Request) -> str:
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        return xff.split(",", 1)[0].strip()
    return request.client.host if request.client else "unknown"


def _bucket_key(value: str) -> str:
    return hmac.new(
        settings.SUPABASE_SECRET_KEY.encode("utf-8"),
        value.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def check_otp_rate_limit(request: Request, email: str, action: str = "otp") -> None:
    """Giới hạn tần suất gửi/xác thực OTP theo IP và email để chống spam/email bombing."""
    client_ip = _client_ip(request)
    normalized_email = email.strip().lower()
    now = time.monotonic()
    keys = [
        _bucket_key(f"{action}:email:{normalized_email}"),
        _bucket_key(f"{action}:ip:{client_ip}"),
    ]
    with _OTP_RATE_LOCK:
        for key in keys:
            bucket = _OTP_BUCKETS.setdefault(key, deque())
            while bucket and now - bucket[0] > _OTP_WINDOW_SECONDS:
                bucket.popleft()
            if len(bucket) >= _OTP_MAX_PER_BUCKET:
                retry_after = max(1, int(_OTP_WINDOW_SECONDS - (now - bucket[0])))
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "Bạn thao tác quá nhanh. Vui lòng thử lại sau ít phút.",
                    headers={"Retry-After": str(retry_after)},
                )
        for key in keys:
            _OTP_BUCKETS[key].append(now)


def check_login_rate_limit(request: Request, email: str) -> None:
    client_ip = _client_ip(request)
    normalized_email = email.strip().lower()
    try:
        result = supabase_admin.rpc(
            "consume_login_attempts",
            {
                "p_email_ip_key": _bucket_key(f"email:{normalized_email}|ip:{client_ip}"),
                "p_ip_key": _bucket_key(f"ip:{client_ip}"),
            },
        ).execute()
    except Exception as exc:
        logger.exception("Could not enforce the login rate limit.")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Không thể kiểm tra giới hạn đăng nhập lúc này. Vui lòng thử lại sau.",
        ) from exc

    if (
        not isinstance(result.data, list)
        or not result.data
        or not isinstance(result.data[0], dict)
        or not isinstance(result.data[0].get("allowed"), bool)
    ):
        logger.error("Login rate-limit function returned an invalid response.")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Không thể kiểm tra giới hạn đăng nhập lúc này. Vui lòng thử lại sau.",
        )

    decision = result.data[0]
    if not decision["allowed"]:
        retry_after = max(1, int(decision.get("retry_after") or 1)) # type: ignore
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Bạn đã vượt quá số lượt đăng nhập cho phép. Vui lòng thử lại sau.",
            headers={"Retry-After": str(retry_after)},
        )
