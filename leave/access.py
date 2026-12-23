from functools import wraps
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, resolve_url

from .models import Role


def get_profile(user):
    return getattr(user, "profile", None)


def resolve_dashboard_url_name(user) -> str:
    if not user or not user.is_authenticated:
        return "login"
    if user.is_superuser:
        return "superuser_dashboard"

    profile = get_profile(user)
    if profile and profile.role_obj_id and profile.role_obj.is_active:
        if profile.role_obj.dashboard_tier == Role.DashboardTier.SUPERUSER:
            return "superuser_dashboard"
        if profile.role_obj.dashboard_tier == Role.DashboardTier.AGENT:
            return "agent_dashboard"
        return profile.role_obj.dashboard_url_name or "admin_dashboard"

    if profile and profile.role == "agent":
        return "agent_dashboard"
    return "admin_dashboard"


def superuser_required(view_func):
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        if not request.user.is_superuser:
            return HttpResponseForbidden("Superuser access required.")
        return view_func(request, *args, **kwargs)
    return _wrapped


def agent_required(view_func):
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        profile = get_profile(request.user)
        if not profile or not profile.is_agent_profile():
            return redirect(resolve_dashboard_url_name(request.user))
        return view_func(request, *args, **kwargs)
    return _wrapped


def staff_perm_required(*codenames):
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect("login")
            if request.user.is_superuser:
                return view_func(request, *args, **kwargs)

            profile = get_profile(request.user)
            if not profile or profile.is_agent_profile():
                return HttpResponseForbidden("Staff access required.")
            if codenames and not any(profile.has_perm_codename(c) for c in codenames):
                return HttpResponseForbidden("Missing required permission.")
            return view_func(request, *args, **kwargs)
        return _wrapped
    return decorator