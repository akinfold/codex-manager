import os
from pathlib import Path

STATE_DIR = Path(os.environ.get("CODEX_MANAGER_STATE_DIR", "/var/lib/codex-manager-registry"))
PROJECTS_DIR = Path(os.environ.get("CODEX_MANAGER_PROJECTS_DIR", "/srv/codex/projects"))
PROJECT_HELPER = os.environ.get(
    "CODEX_MANAGER_PROJECT_HELPER",
    "/opt/codex-manager-registry/codex_manager/registry/system_helper.py",
)

SECRET_KEY = (STATE_DIR / "django-key").read_text().strip()
DEBUG = False
REGISTRY_HOST = os.environ.get("CODEX_MANAGER_REGISTRY_HOST", "")
ALLOWED_HOSTS = [REGISTRY_HOST] if REGISTRY_HOST else ["localhost", "127.0.0.1", "[::1]"]
ROOT_URLCONF = "codex_manager.registry.urls"
WSGI_APPLICATION = "codex_manager.registry.wsgi.application"

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "codex_manager.registry",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]
DATABASES = {"default": {
    "ENGINE": "django.db.backends.sqlite3",
    "NAME": STATE_DIR / "registry.sqlite3",
    "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 10},
}}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{validator}"}
    for validator in (
        "UserAttributeSimilarityValidator", "MinimumLengthValidator",
        "CommonPasswordValidator", "NumericPasswordValidator",
    )
]
LANGUAGE_CODE = "en-us"
USE_I18N = False
USE_TZ = True
TIME_ZONE = "UTC"
STATIC_URL = "/static/"
STATIC_ROOT = STATE_DIR / "static"
if os.environ.get("CODEX_MANAGER_BROWSER") == "1":
    STATICFILES_DIRS = [
        ("novnc/core", "/usr/share/novnc/core"),
        ("novnc/vendor", "/usr/share/novnc/vendor"),
    ]
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "projects"
LOGOUT_REDIRECT_URL = "login"
CSRF_FAILURE_VIEW = "codex_manager.registry.views.csrf_error"
CSRF_COOKIE_HTTPONLY = True
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "same-origin"

# The installed HTTPS proxy replaces the forwarded scheme before passing the request.
LOOPBACK_HTTP = os.environ.get("CODEX_MANAGER_LOOPBACK_HTTP") == "1"
SESSION_COOKIE_SECURE = not LOOPBACK_HTTP
CSRF_COOKIE_SECURE = not LOOPBACK_HTTP
SECURE_SSL_REDIRECT = not LOOPBACK_HTTP
SECURE_HSTS_SECONDS = 0 if LOOPBACK_HTTP else 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = not LOOPBACK_HTTP
SECURE_HSTS_PRELOAD = not LOOPBACK_HTTP

if REGISTRY_HOST and not LOOPBACK_HTTP:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
