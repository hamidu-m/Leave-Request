import hashlib
from django.core.cache import cache

MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 300  # 5 minutes


def _throttle_key(scope: str, username: str, ip: str) -> str:
    norm_user = (username or "").strip().lower()
    raw = f"{scope}:{norm_user}:{ip or 'unknown'}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"pw_throttle:{digest}"


def get_client_ip(request) -> str:
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR") or "unknown"


def is_password_locked(request, username: str, scope: str = "login") -> tuple[bool, int]:
    key = _throttle_key(scope, username, get_client_ip(request))
    state = cache.get(key)
    if not state:
        return False, 0

    import time
    remaining = int(state.get("locked_until", 0) - time.time())
    if remaining > 0:
        return True, remaining
    return False, 0


def record_failed_password(request, username: str, scope: str = "login") -> tuple[bool, int]:
    import time
    key = _throttle_key(scope, username, get_client_ip(request))
    state = cache.get(key) or {"failures": 0, "locked_until": 0}

    now = time.time()
    if state.get("locked_until", 0) > now:
        return True, int(state["locked_until"] - now)

    failures = int(state.get("failures", 0)) + 1
    if failures >= MAX_FAILED_ATTEMPTS:
        locked_until = now + LOCKOUT_SECONDS
        cache.set(key, {"failures": failures, "locked_until": locked_until}, timeout=LOCKOUT_SECONDS + 5)
        return True, LOCKOUT_SECONDS

    cache.set(key, {"failures": failures, "locked_until": 0}, timeout=LOCKOUT_SECONDS + 5)
    return False, 0


def clear_failed_password(request, username: str, scope: str = "login") -> None:
    cache.delete(_throttle_key(scope, username, get_client_ip(request)))