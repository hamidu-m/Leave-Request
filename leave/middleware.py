from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import NoReverseMatch, reverse


class ForcePasswordChangeMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            try:
                profile = user.profile
            except ObjectDoesNotExist:
                profile = None

            if profile and getattr(profile, "must_change_password", False):
                allowed_names = (
                    "change_password_with_questions",
                    "password_change",
                    "password_change_done",
                    "logout",
                )
                allowed_paths = set()
                for name in allowed_names:
                    try:
                        allowed_paths.add(reverse(name))
                    except NoReverseMatch:
                        continue

                static_url = (getattr(settings, "STATIC_URL", "/static/") or "/static/").lstrip("/")
                media_url = (getattr(settings, "MEDIA_URL", "") or "").lstrip("/")
                path = request.path
                normalized_path = path.lstrip("/")

                is_static = path.startswith("/static/") or (
                    static_url and normalized_path.startswith(static_url)
                )
                is_media = bool(media_url and normalized_path.startswith(media_url))

                if path not in allowed_paths and not is_static and not is_media:
                    wants_json = (
                        request.headers.get("x-requested-with") == "XMLHttpRequest"
                        or "application/json" in request.headers.get("accept", "")
                    )
                    for target in ("change_password_with_questions", "password_change"):
                        try:
                            target_url = reverse(target)
                        except NoReverseMatch:
                            continue

                        if wants_json:
                            return JsonResponse(
                                {
                                    "detail": "Password change required.",
                                    "redirect_url": target_url,
                                },
                                status=403,
                            )
                        return redirect(target_url)

        return self.get_response(request)