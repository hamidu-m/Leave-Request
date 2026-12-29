from functools import wraps

from django.contrib import messages
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import redirect

ROLE_PERMISSIONS_CACHE_TTL = 300
ATTACH_LEAVE_FILES_PERMISSION = "attach_leave_files"

# Reference/fallback metadata for legacy role labels (DB RolePermission is source of truth).
ROLE_GROUPS = {
    "agent": {
        "label": "Agent",
        "permissions": [ATTACH_LEAVE_FILES_PERMISSION],
    },
    "team_leader": {
        "label": "Team Leader",
        "permissions": [
            "view_admin_dashboard",
            "approve_team_leave",
            ATTACH_LEAVE_FILES_PERMISSION,
        ],
    },
    "ops_manager": {
        "label": "Operations Manager",
        "permissions": [
            "view_admin_dashboard",
            "approve_team_leave",
            "approve_ops_leave",
        ],
    },
    "senior_operations_manager": {
        "label": "Senior Operations Manager",
        "permissions": ["view_ops_dashboard"],
    },
    "scheduler": {
        "label": "Scheduler",
        "permissions": ["view_admin_dashboard", "export_reports"],
    },
    "hr": {
        "label": "HR",
        "permissions": ["view_admin_dashboard", "manage_agents", "manage_staff"],
    },
    "hr_head": {
        "label": "HR Head",
        "permissions": [
            "view_admin_dashboard",
            "manage_agents",
            "manage_staff",
            "view_audit_log",
        ],
    },
}

KNOWN_ROLE_SLUGS_CACHE_KEY = "role_perms:known_slugs"

# Update these URL names/paths to match your project's actual dashboard routes.
ROLE_HOME_DASHBOARDS = {
    "agent": "/agent/dashboard/",
    "staff": "/staff/dashboard/",
    "team_leader": "/team-leader/",
    "ops_manager": "/ops/",
    "senior_operations_manager": "/ops/",
    "senior_ops_manager": "/ops/",
    "scheduler": "/scheduler/",
    "hr": "/hr/",
    "hr_head": "/hr/",
}

PERMISSION_FALLBACK_DASHBOARDS = (
    ("view_audit_log", "/hr/"),
    ("manage_agents", "/hr/"),
    ("manage_staff", "/hr/"),
    ("approve_ops_leave", "/ops/"),
    ("view_ops_dashboard", "/ops/"),
    ("approve_team_leave", "/team-leader/"),
    ("export_reports", "/scheduler/"),
    ("view_admin_dashboard", "/admin/"),
)

SAFE_FALLBACK_DASHBOARD = "/"


def _normalize_slug(role_slug: str | None) -> str:
    return (role_slug or "").strip().lower()


def _cache_key(role_slug: str) -> str:
    return f"role_perms:{_normalize_slug(role_slug)}"


def _track_known_slug(role_slug: str) -> None:
    slug = _normalize_slug(role_slug)
    if not slug:
        return
    known = set(cache.get(KNOWN_ROLE_SLUGS_CACHE_KEY) or [])
    if slug not in known:
        known.add(slug)
        cache.set(
            KNOWN_ROLE_SLUGS_CACHE_KEY,
            sorted(known),
            timeout=ROLE_PERMISSIONS_CACHE_TTL * 4,
        )


def get_role_permission_scopes(role_slug: str) -> dict[str, bool]:
    """Return {codename: program_scoped} for an active role, cached."""
    slug = _normalize_slug(role_slug)
    if not slug:
        return {}

    key = _cache_key(slug)
    cached = cache.get(key)
    if isinstance(cached, dict):
        return dict(cached)

    from .models import RolePermission

    rows = RolePermission.objects.filter(
        role__slug__iexact=slug,
        role__is_active=True,
    ).values_list("permission__codename", "program_scoped")
    scope_map = {code: bool(scoped) for code, scoped in rows}

    cache.set(key, scope_map, timeout=ROLE_PERMISSIONS_CACHE_TTL)
    _track_known_slug(slug)
    return dict(scope_map)


def get_role_permissions(role_slug: str) -> set[str]:
    return set(get_role_permission_scopes(role_slug).keys())


def _effective_role_slug(user) -> str | None:
    profile = getattr(user, "profile", None)
    if not profile:
        return None
    if hasattr(profile, "effective_role_slug"):
        return profile.effective_role_slug()
    return getattr(profile, "role", None)


def user_has_permission(user, codename: str) -> bool:
    if not user or not user.is_authenticated or not codename:
        return False
    if user.is_superuser:
        return True
    slug = _effective_role_slug(user)
    return codename in get_role_permission_scopes(slug or "")


def user_can_attach_leave_files(user) -> bool:
    """Return True if the user is permitted to attach a single file to a leave request."""
    return user_has_permission(user, ATTACH_LEAVE_FILES_PERMISSION)


def user_is_permission_program_scoped(user, codename: str) -> bool:
    if not user or not user.is_authenticated or not codename:
        return False
    if user.is_superuser:
        return False
    slug = _effective_role_slug(user)
    return bool(get_role_permission_scopes(slug or "").get(codename, False))


def invalidate_role_permissions_cache(role_slug: str | None = None) -> None:
    slug = _normalize_slug(role_slug)
    if slug:
        cache.delete(_cache_key(slug))
        return

    known = cache.get(KNOWN_ROLE_SLUGS_CACHE_KEY) or []
    if known:
        cache.delete_many([_cache_key(s) for s in known if _normalize_slug(s)])
    cache.delete(KNOWN_ROLE_SLUGS_CACHE_KEY)


def get_user_dashboard_url(user, exclude_path: str | None = None) -> str:
    """Resolve a user's home dashboard URL across any role/permission set."""
    if not user or not user.is_authenticated:
        return "/login/"

    normalized_exclude = (exclude_path or "").rstrip("/") or "/"

    if user.is_superuser:
        candidate = "/admin/"
        return SAFE_FALLBACK_DASHBOARD if candidate.rstrip("/") == normalized_exclude else candidate

    slug = _normalize_slug(_effective_role_slug(user))
    candidates: list[str] = []

    if slug in ROLE_HOME_DASHBOARDS:
        candidates.append(ROLE_HOME_DASHBOARDS[slug])

    perms = get_role_permissions(slug)
    for codename, url in PERMISSION_FALLBACK_DASHBOARDS:
        if codename in perms and url not in candidates:
            candidates.append(url)

    candidates.append(SAFE_FALLBACK_DASHBOARD)

    for url in candidates:
        if url.rstrip("/") != normalized_exclude:
            return url
    return SAFE_FALLBACK_DASHBOARD


def _is_json_request(request) -> bool:
    accept = request.headers.get("Accept", "")
    requested_with = request.headers.get("X-Requested-With", "")
    return requested_with == "XMLHttpRequest" or "application/json" in accept


def redirect_unauthorized_user(
    request,
    message: str = "You do not have permission to access that dashboard. You were redirected to your dashboard.",
):
    """Return a JSON 403 for API/AJAX requests or redirect HTML users to their dashboard."""
    if _is_json_request(request):
        return JsonResponse({"detail": "You do not have permission to access this page."}, status=403)

    if not request.user or not request.user.is_authenticated:
        return redirect("login")

    target_url = get_user_dashboard_url(request.user, exclude_path=request.path)
    messages.warning(request, message)
    return redirect(target_url)


def require_dashboard_access(*permissions: str, roles: tuple[str, ...] | list[str] | None = None):
    """Guard any dashboard view; redirect unauthorized users to their own dashboard."""
    allowed_roles = {_normalize_slug(r) for r in (roles or ()) if _normalize_slug(r)}

    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            user = request.user
            if not user or not user.is_authenticated:
                return redirect_unauthorized_user(request)

            if user.is_superuser:
                return view_func(request, *args, **kwargs)

            role_ok = True
            if allowed_roles:
                role_ok = _normalize_slug(_effective_role_slug(user)) in allowed_roles

            perms_ok = True
            if permissions:
                perms_ok = any(user_has_permission(user, codename) for codename in permissions)

            if not (role_ok and perms_ok):
                return redirect_unauthorized_user(request)

            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator


def permission_denied_redirect_handler(request, exception=None):
    """Optional Django handler403 safety net for any view raising PermissionDenied."""
    return redirect_unauthorized_user(request)