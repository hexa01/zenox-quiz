"""Settings for the Zenox Academy workshop quiz."""
import os
import sys
from pathlib import Path

from django.core.management.utils import get_random_secret_key

BASE_DIR = Path(__file__).resolve().parent.parent


def _secret_key():
    """Use DJANGO_SECRET_KEY if set, otherwise a key persisted next to the DB."""
    key = os.environ.get("DJANGO_SECRET_KEY")
    if key:
        return key
    key_file = BASE_DIR / ".secret_key"
    if not key_file.exists():
        key_file.write_text(get_random_secret_key())
        key_file.chmod(0o600)
    return key_file.read_text().strip()


SECRET_KEY = _secret_key()

# DEBUG is on unless DJANGO_DEBUG=0. Turn it off when students are connected.
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"

ALLOWED_HOSTS = [
    h.strip() for h in (os.environ.get("DJANGO_ALLOWED_HOSTS") or "*").split(",") if h.strip()
]
if "*" not in ALLOWED_HOSTS:
    # The container healthcheck talks to the app on localhost.
    ALLOWED_HOSTS += ["localhost", "127.0.0.1"]
CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()
]

# Behind a reverse proxy / tunnel that terminates HTTPS (Caddy, nginx, Cloudflare
# Tunnel...): trust its X-Forwarded-Proto header so Django knows the request was
# secure. Only turn this on when students can reach the app only through the proxy.
TRUST_PROXY = os.environ.get("DJANGO_TRUST_PROXY", "0") == "1"
if TRUST_PROXY:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# Set DJANGO_HTTPS_ONLY=1 once every student reaches the site over https://.
# Leave it off for plain http://<laptop-ip>:8000 on classroom Wi-Fi, or logins break.
if os.environ.get("DJANGO_HTTPS_ONLY", "0") == "1":
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

INSTALLED_APPS = [
    "unfold",  # admin theme; must come before django.contrib.admin
    "unfold.contrib.filters",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "quiz",
    "agent_content",  # API for the organiser's assistant, at /api/agent/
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

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "quiz.context_processors.server_time",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _postgres_config():
    """Postgres settings from DATABASE_URL or POSTGRES_* env vars, or None."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if url:
        from urllib.parse import unquote, urlparse

        u = urlparse(url)
        if u.scheme not in ("postgres", "postgresql"):
            raise ValueError("DATABASE_URL must start with postgres:// or postgresql://")
        conf = {
            "NAME": unquote(u.path.lstrip("/")),
            "USER": unquote(u.username or ""),
            "PASSWORD": unquote(u.password or ""),
            "HOST": u.hostname or "",
            "PORT": str(u.port or ""),
        }
    elif os.environ.get("POSTGRES_HOST"):
        conf = {
            "NAME": os.environ.get("POSTGRES_DB", "zenox"),
            "USER": os.environ.get("POSTGRES_USER", "zenox"),
            "PASSWORD": os.environ.get("POSTGRES_PASSWORD", ""),
            "HOST": os.environ["POSTGRES_HOST"],
            "PORT": os.environ.get("POSTGRES_PORT", "5432"),
        }
    else:
        return None
    conf["ENGINE"] = "django.db.backends.postgresql"
    # One connection pool per gunicorn worker process, shared by its threads.
    # Sized to the thread count so a request never waits for a connection, and
    # workers x threads stays under Postgres' max_connections.
    pool_max = _env_int("DB_POOL_MAX", _env_int("GUNICORN_THREADS", 16))
    conf["CONN_MAX_AGE"] = 0  # required when the pool is used
    # Test each connection as it is handed out, so the site recovers by itself
    # after the database restarts instead of serving errors until every stale
    # connection has failed once.
    conf["CONN_HEALTH_CHECKS"] = True
    conf["OPTIONS"] = {
        "pool": {"min_size": min(4, max(pool_max, 1)), "max_size": max(pool_max, 1), "timeout": 20}
    }
    return conf


# Postgres when DATABASE_URL (or POSTGRES_HOST + friends) is set: that is how
# docker compose runs it. With no env at all, a local SQLite file, which is only
# a no-config convenience for `manage.py runserver` on a developer's machine.
DATABASES = {
    "default": _postgres_config()
    or {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
        "OPTIONS": {
            # A whole class submits at once: WAL + a busy timeout keeps SQLite calm.
            "timeout": 20,
            "transaction_mode": "IMMEDIATE",
            "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;",
        },
    }
}

# Leaderboards are polled by every open tab every 5 seconds. The ranked rows are
# kept in a per-process memory cache for this many seconds (0 = no caching).
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    # Signup codes and their rate limits (quiz/signup_codes.py). These have to be
    # shared by every gunicorn worker, so the server uses Redis (REDIS_URL). Without
    # it (tests, runserver: one process) a memory cache does. Nothing else uses this
    # cache, so a Redis outage only stops signups that need a code.
    "signup": (
        {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.environ["REDIS_URL"],
            "KEY_PREFIX": "zenox",
            "OPTIONS": {"socket_connect_timeout": 2, "socket_timeout": 2},
        }
        if os.environ.get("REDIS_URL")
        else {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "signup-codes",
        }
    ),
}
LEADERBOARD_CACHE_SECONDS = _env_int("LEADERBOARD_CACHE_SECONDS", 2)
if "test" in sys.argv[1:2]:
    LEADERBOARD_CACHE_SECONDS = 0  # tests assert on leaderboards right after writing rows

# Check-in with a changing QR code: how long one code is shown, in seconds. A code
# is accepted during its own window and the one after it (60 to 120 s by default).
CHECKIN_ROTATE_SECONDS = max(10, _env_int("CHECKIN_ROTATE_SECONDS", 60))

# Agent API (django-agent-content, /api/agent/): lets an organiser's assistant set
# up programmes and quizzes with an API key. What it may touch is listed in
# quiz/agent_resources.py. Without a key (made with `manage.py agent_key`) every
# request is refused. Keys travel in a header, so HTTPS is required when DEBUG is
# off; AGENT_API_ALLOW_HTTP=1 lifts that for a laptop reached as http://localhost.
AGENT_CONTENT_ADMIN_BASE = "unfold.admin.ModelAdmin"
AGENT_CONTENT_MAX_UPLOAD = 2_000_000
AGENT_CONTENT_REQUIRE_HTTPS = False if os.environ.get("AGENT_API_ALLOW_HTTP", "0") == "1" else None

# Email code at signup. Off: signup creates the account straight away, as before.
# On: the student gets a 6-digit code by email and the account is created only
# after they type it in. Codes and limits live in the "signup" cache above.
SIGNUP_EMAIL_CODE = os.environ.get("SIGNUP_EMAIL_CODE", "0") == "1"
SIGNUP_CODE_MINUTES = max(1, _env_int("SIGNUP_CODE_MINUTES", 10))  # how long a code works
SIGNUP_CODE_RESEND_SECONDS = max(5, _env_int("SIGNUP_CODE_RESEND_SECONDS", 60))
SIGNUP_CODE_FREE_TRIES = max(1, _env_int("SIGNUP_CODE_FREE_TRIES", 2))  # wrong tries with no wait
SIGNUP_CODE_TRY_WAIT_SECONDS = max(1, _env_int("SIGNUP_CODE_TRY_WAIT_SECONDS", 15))
SIGNUP_CODE_MAX_TRIES = max(2, _env_int("SIGNUP_CODE_MAX_TRIES", 10))  # then a new code is needed
SIGNUP_CODES_PER_EMAIL_HOUR = max(1, _env_int("SIGNUP_CODES_PER_EMAIL_HOUR", 3))
# Signup and password-reset code mails to one inbox in a day, counted together.
MAIL_CODES_PER_EMAIL_DAY = max(1, _env_int("MAIL_CODES_PER_EMAIL_DAY", 6))
# One Wi-Fi network shows up as one address, so a class or a stall shares this limit.
SIGNUP_CODES_PER_NETWORK_HOUR = max(1, _env_int("SIGNUP_CODES_PER_NETWORK_HOUR", 200))
# Gmail lets a free account send 500 mails a day and blocks it for a day beyond that.
SIGNUP_CODES_PER_DAY = max(1, _env_int("SIGNUP_CODES_PER_DAY", 450))

# Outgoing mail (the signup and password-reset codes; wording in quiz/emails.py). With no account set, mails are
# printed to the log instead of sent, which is what local development wants.
EMAIL_HOST = os.environ.get("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = _env_int("EMAIL_PORT", 587)
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "1") == "1"
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_TIMEOUT = _env_int("EMAIL_TIMEOUT", 10)  # seconds; a signup never hangs on the mail server
DEFAULT_FROM_EMAIL = os.environ.get("EMAIL_FROM", "") or (
    f"Zenox Academy <{EMAIL_HOST_USER}>" if EMAIL_HOST_USER else "Zenox Academy <no-reply@localhost>"
)
if not EMAIL_HOST_USER:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
if "test" in sys.argv[1:2]:
    EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

# Workshop accounts: keep signup friction low.
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 6},
    },
]

# scrypt (N=2^14, r=8, p=1) for new passwords; hashes stored with Django's scrypt
# default or with PBKDF2 still verify and are upgraded at the next login. Both run
# through a small per-process queue. The why and the trade-off are in quiz/hashers.py.
PASSWORD_HASHERS = [
    "quiz.hashers.QueuedScryptPasswordHasher",
    "quiz.hashers.QueuedPBKDF2PasswordHasher",
]

# A form sent with a stale security token goes back to its page with a message
# instead of Django's bare 403 page (quiz/views.py: csrf_failure).
CSRF_FAILURE_VIEW = "quiz.views.csrf_failure"

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "home"

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Kathmandu"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
# Pictures uploaded in the admin (event covers, partner logos). Served by the
# app itself at /media/ (config/urls.py). In Docker this folder is the "media"
# volume, so uploads survive a rebuild; back it up along with the database.
MEDIA_URL = "/media/"
MEDIA_ROOT = os.environ.get("DJANGO_MEDIA_ROOT") or BASE_DIR / "media"

# The Docker image sets DJANGO_STATIC_MANIFEST=1 and runs collectstatic, so
# whitenoise serves compressed, cache-busted files. Left off for runserver/tests.
if os.environ.get("DJANGO_STATIC_MANIFEST", "0") == "1":
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
    }

# Organiser admin (django-unfold). The callbacks live in quiz/admin_site.py.
UNFOLD = {
    "SITE_TITLE": "Zenox Quiz admin",
    "SITE_HEADER": "Zenox Academy",
    "SITE_SUBHEADER": "Quiz admin",
    "SITE_ICON": "quiz.admin_site.site_icon",
    "SITE_FAVICONS": [{"rel": "icon", "type": "image/png", "href": "quiz.admin_site.favicon"}],
    "SITE_URL": "/",
    "SHOW_HISTORY": False,
    "SHOW_VIEW_ON_SITE": False,
    "DASHBOARD_CALLBACK": "quiz.admin_site.dashboard",
    "SIDEBAR": {
        "show_search": False,
        "show_all_applications": False,
        "navigation": "quiz.admin_site.navigation",
    },
    # Zenox orange. 600 is the button colour: dark enough for white text (5:1).
    "COLORS": {
        "primary": {
            "50": "#fff9eb",
            "100": "#ffefc2",
            "200": "#ffe08a",
            "300": "#ffd24c",
            "400": "#fdb323",
            "500": "#f08819",
            "600": "#b45309",
            "700": "#8a4208",
            "800": "#713609",
            "900": "#5c2d0b",
            "950": "#341704",
        },
    },
}

# Errors (tracebacks for any 500) go to the console, i.e. `docker compose logs web`.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "loggers": {"django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False}},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Seconds after a student's deadline during which a submit is still accepted
# (covers network lag on the auto-submit).
SUBMIT_GRACE_SECONDS = 15
