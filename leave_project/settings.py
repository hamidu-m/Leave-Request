import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(BASE_DIR / ".env")
getenv = os.getenv

# Change these before deploying anywhere public.
SECRET_KEY = getenv("DJANGO_SECRET_KEY", "change-me-in-production")

_raw_debug = str(getenv("IS_DEVELOPMENT", "true")).strip().lower()
DEBUG = _raw_debug in ("1", "true", "yes", "on")

_raw_hosts = getenv("DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost")
ALLOWED_HOSTS = [h.strip() for h in _raw_hosts.split(",") if h.strip()]

_raw_csrf_origins = getenv("DJANGO_CSRF_TRUSTED_ORIGINS", "")
CSRF_TRUSTED_ORIGINS = [o.strip() for o in _raw_csrf_origins.split(",") if o.strip()]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "leave",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "leave.middleware.ForcePasswordChangeMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "leave_project.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "leave.context_processors.rbac_permissions",
            ],
        },
    },
]

WSGI_APPLICATION = "leave_project.wsgi.application"

if getenv("DB_HOST"):
    db_options = {}
    ssl_mode = getenv("DB_SSLMODE", "require").strip()
    if ssl_mode:
        db_options["sslmode"] = ssl_mode

    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": getenv("DB_NAME", "desk_escape"),
            "USER": getenv("DB_USER", "desk_escape_app"),
            "PASSWORD": getenv("DB_PASSWORD", ""),
            "HOST": getenv("DB_HOST"),
            "PORT": getenv("DB_PORT", "5432"),
            "CONN_MAX_AGE": int(getenv("DB_CONN_MAX_AGE", "60")),
            "OPTIONS": db_options,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
    {"NAME": "leave.validators.ComplexityPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Africa/Accra"
USE_I18N = True
USE_TZ = True

STATIC_ROOT = BASE_DIR / "staticfiles"
STATIC_URL = "static/"

MEDIA_ROOT = Path(getenv("DJANGO_MEDIA_ROOT", str(BASE_DIR / "leave_attachments")))
MEDIA_URL = "media/"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard_router"
LOGOUT_REDIRECT_URL = "login"

# Session & inactivity timeout (defaults to 15 minutes of idle time)
SESSION_COOKIE_AGE = int(getenv("DJANGO_SESSION_COOKIE_AGE", "900"))
SESSION_SAVE_EVERY_REQUEST = getenv("DJANGO_SESSION_SAVE_EVERY_REQUEST", "true").strip().lower() in ("1", "true", "yes", "on")
SESSION_EXPIRE_AT_BROWSER_CLOSE = getenv("DJANGO_SESSION_EXPIRE_AT_BROWSER_CLOSE", "false").strip().lower() in ("1", "true", "yes", "on")
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = getenv("DJANGO_SESSION_COOKIE_SAMESITE", "Lax").strip() or "Lax"

CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = getenv("DJANGO_CSRF_COOKIE_SAMESITE", "Lax").strip() or "Lax"

# Real inbox delivery (SMTP — Brevo defaults)
EMAIL_BACKEND = getenv("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = getenv("EMAIL_HOST", "smtp-relay.brevo.com")
EMAIL_PORT = int(getenv("EMAIL_PORT", "587"))
EMAIL_USE_TLS = getenv("EMAIL_USE_TLS", "true").strip().lower() in ("1", "true", "yes", "on")
EMAIL_USE_SSL = getenv("EMAIL_USE_SSL", "false").strip().lower() in ("1", "true", "yes", "on")
EMAIL_HOST_USER = getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = getenv("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = getenv("DEFAULT_FROM_EMAIL", "hamidum05@gmail.com")
EMAIL_TIMEOUT = int(getenv("EMAIL_TIMEOUT", "15"))

# Production HTTPS & cookie hardening (enable explicitly behind TLS reverse proxy)
ENABLE_SSL = getenv("DJANGO_ENABLE_SSL", "false").strip().lower() in ("1", "true", "yes", "on")
if not DEBUG and ENABLE_SSL:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True