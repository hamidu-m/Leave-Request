from __future__ import annotations

from django.core.cache import cache

from .models import Permission, RolePermission
from .permissions import get_role_permissions, user_has_permission

# Codenames exposed to templates under `rbac_caps` / `caps`
UI_PERMISSION_CODENAMES: tuple[str, ...] = (
    "view_agent_dashboard",
    "view_admin_dashboard",
    "view_own_balances",
    "book_own_leave",
    "cancel_own_leave",
    "approve_team_leave",
    "approve_ops_leave",
    "approve_scheduler_leave",
    "export_approved_leaves",
    "export_reports",
    "manage_agents",
    "manage_staff",
    "manage_hr_accounts",
    "reset_security_qa",
    "view_audit_log",
)

_ALL_CODENAMES_CACHE_KEY = "rbac:all_permission_codenames:v1"
_ALL_CODENAMES_TTL_SECONDS = 300


def _known_permission_codenames() -> set[str]:
    """Return active Permission codenames from DB with short-lived caching."""
    cached = cache.get(_ALL_CODENAMES_CACHE_KEY)
    if cached is not None:
        return set(cached)

    codenames = set(Permission.objects.values_list("codename", flat=True))
    cache.set(_ALL_CODENAMES_CACHE_KEY, list(codenames), _ALL_CODENAMES_TTL_SECONDS)
    return codenames


def _user_role_slug(user) -> str | None:
    profile = getattr(user, "profile", None)
    if profile is None:
        return None
    role_obj = getattr(profile, "role_obj", None)
    if role_obj is not None and getattr(role_obj, "is_active", True):
        return role_obj.slug
    role = getattr(profile, "role", None)
    return role or None


def rbac_permissions(request) -> dict:
    """
    Inject capability flags and program-scoping metadata into every template.

    Context keys:
      - `caps`: dict[str, bool] for all tracked codenames (plus any DB codenames)
      - `scoped_caps`: dict[str, bool] indicating `RolePermission.program_scoped`
      - `user_role_slug`: active role slug for the user (or None)
    """
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        empty_caps = {code: False for code in UI_PERMISSION_CODENAMES}
        return {
            "caps": empty_caps,
            "scoped_caps": {},
            "user_role_slug": None,
        }

    known_codes = _known_permission_codenames()
    all_codes = sorted(set(UI_PERMISSION_CODENAMES) | known_codes)

    role_slug = _user_role_slug(user)
    scoped_caps: dict[str, bool] = {}

    if user.is_superuser:
        caps = {code: True for code in all_codes}
    else:
        role_perms = get_role_permissions(role_slug) if role_slug else set()
        caps = {}
        for code in all_codes:
            if code in role_perms:
                caps[code] = True
            else:
                caps[code] = bool(user_has_permission(user, code))

        profile = getattr(user, "profile", None)
        role_obj = getattr(profile, "role_obj", None) if profile else None
        if role_obj is not None and getattr(role_obj, "is_active", True):
            links = RolePermission.objects.filter(
                role=role_obj,
                permission__codename__in=all_codes,
            ).values_list("permission__codename", "program_scoped")
            scoped_caps = {code: bool(is_scoped) for code, is_scoped in links}

    return {
        "caps": caps,
        "scoped_caps": scoped_caps,
        "user_role_slug": role_slug,
    }