from django.core.cache import cache

ROLE_PERMISSIONS_CACHE_TTL = 300

# Reference/fallback metadata for legacy role labels (DB RolePermission is source of truth).
ROLE_GROUPS = {
    "agent": {"label": "Agent", "permissions": []},
    "team_leader": {"label": "Team Leader", "permissions": ["view_admin_dashboard", "approve_team_leave"]},
    "ops_manager": {"label": "Operations Manager", "permissions": ["view_admin_dashboard", "approve_team_leave", "approve_ops_leave"]},
    "scheduler": {"label": "Scheduler", "permissions": ["view_admin_dashboard", "export_reports"]},
    "hr": {"label": "HR", "permissions": ["view_admin_dashboard", "manage_agents", "manage_staff"]},
    "hr_head": {"label": "HR Head", "permissions": ["view_admin_dashboard", "manage_agents", "manage_staff", "view_audit_log"]},
}

KNOWN_ROLE_SLUGS_CACHE_KEY = "role_perms:known_slugs"


def _cache_key(role_slug: str) -> str:
    return f"role_perms:{role_slug.strip().lower()}"


def _track_known_slug(role_slug: str) -> None:
    slug = (role_slug or "").strip().lower()
    if not slug:
        return
    known = set(cache.get(KNOWN_ROLE_SLUGS_CACHE_KEY) or [])
    if slug not in known:
        known.add(slug)
        cache.set(KNOWN_ROLE_SLUGS_CACHE_KEY, sorted(known), timeout=ROLE_PERMISSIONS_CACHE_TTL * 4)


def get_role_permission_scopes(role_slug: str) -> dict[str, bool]:
    """Return {codename: program_scoped} for an active role, cached."""
    slug = (role_slug or "").strip().lower()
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


def user_is_permission_program_scoped(user, codename: str) -> bool:
    if not user or not user.is_authenticated or not codename:
        return False
    if user.is_superuser:
        return False
    slug = _effective_role_slug(user)
    return bool(get_role_permission_scopes(slug or "").get(codename, False))


def invalidate_role_permissions_cache(role_slug: str | None = None) -> None:
    if role_slug:
        cache.delete(_cache_key(role_slug))
        return

    known = cache.get(KNOWN_ROLE_SLUGS_CACHE_KEY) or []
    if known:
        cache.delete_many([_cache_key(s) for s in known])
    cache.delete(KNOWN_ROLE_SLUGS_CACHE_KEY)