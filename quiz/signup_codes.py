"""Email codes at signup (settings.SIGNUP_EMAIL_CODE).

A signup that needs a code creates nothing in the database. What the student
typed waits in the "signup" cache (Redis on the server) for a few minutes, with
the password already hashed and the code stored as a keyed hash; the browser's
session only remembers which waiting signup is its own. The account is created
by the view once `check` says the code is right.

Limits, all counted in the same cache so every worker sees them and clearing
cookies does not reset them:

- a new code for an email at most every SIGNUP_CODE_RESEND_SECONDS;
- SIGNUP_CODES_PER_EMAIL_HOUR, SIGNUP_CODES_PER_NETWORK_HOUR, SIGNUP_CODES_PER_DAY;
- MAIL_CODES_PER_EMAIL_DAY for one inbox, counted together with the password-reset
  mails (quiz/reset_codes.py);
- per code: SIGNUP_CODE_FREE_TRIES wrong tries with no wait, then
  SIGNUP_CODE_TRY_WAIT_SECONDS between tries, and after SIGNUP_CODE_MAX_TRIES
  tries the code is dead and a new one has to be sent.

Every public function raises Unavailable when the cache cannot be reached.
"""

import hashlib
import hmac
import logging
import math
import secrets
import time
from functools import wraps

from django.conf import settings
from django.core.cache import caches
from django.core.mail import send_mail
from django.utils import timezone

from . import emails
from .forms import inbox_key

log = logging.getLogger(__name__)

SESSION_KEY = "signup_pending"
FIELDS = ("full_name", "email", "phone", "password_hash")

ASK_STAFF = "Please ask a Zenox team member to help you sign up."
UNAVAILABLE = f"We can't send codes right now. {ASK_STAFF}"
NOT_SENT = f"We couldn't send the email. Check the address and try again. {ASK_STAFF}"
TOO_MANY_FOR_EMAIL = (
    "Too many codes were sent to this email. Try again in an hour, or ask a Zenox team "
    "member to help you sign up."
)
# Signup and password-reset mails to one inbox are counted together (MAIL_CODES_PER_EMAIL_DAY).
TOO_MANY_FOR_EMAIL_TODAY = (
    "Too many codes were sent to this email today. Ask a Zenox team member for help."
)
TOO_MANY = f"Too many codes have been sent for now. {ASK_STAFF}"
EXPIRED = "That code has expired. Fill in the form again to get a new one."
WRONG = "That code isn't right. Check the email and try again."
INCOMPLETE = "Type the 6-digit code from the email."
DEAD = "Too many wrong codes. Send a new code and use that one."

OK, WRONG_CODE, WAIT, DEAD_CODE, GONE = "ok", "wrong", "wait", "dead", "gone"


class Unavailable(Exception):
    """The cache that holds the codes cannot be reached."""


def _guarded(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Unavailable:
            raise
        except Exception as exc:  # noqa: BLE001  (a Redis outage must not be a 500)
            log.exception("signup codes: the cache failed in %s", fn.__name__)
            raise Unavailable from exc

    return wrapper


def _cache():
    return caches["signup"]


def _id(kind, value):
    """A cache key part that does not contain the email or address itself."""
    return hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()[:40]


def _code_hash(code, token):
    return hmac.new(
        settings.SECRET_KEY.encode(), f"signup-code:{token}:{code}".encode(), "sha256"
    ).hexdigest()


def client_address(request):
    """The network the request came from, for the per-network limit.

    Behind the proxy (DJANGO_TRUST_PROXY=1) that is the address Cloudflare or
    nginx reports; otherwise the socket's. It only feeds a rate limit, and the
    daily cap is the backstop if somebody forges it.
    """
    if settings.TRUST_PROXY:
        for header in ("HTTP_CF_CONNECTING_IP", "HTTP_X_REAL_IP"):
            value = request.META.get(header, "").strip()
            if value:
                return value[:64]
    return request.META.get("REMOTE_ADDR") or "unknown"


def _bump(key, ttl):
    cache = _cache()
    cache.add(key, 0, ttl)
    try:
        return cache.incr(key)
    except ValueError:  # expired between the two calls
        cache.set(key, 1, ttl)
        return 1


def _unbump(key):
    try:
        _cache().decr(key)
    except ValueError:
        pass


def inbox_day_key(email):
    """The counter of code mails (signup and password reset together) to one inbox today."""
    return f"count:inboxday:{_id('email', inbox_key(email))}:{timezone.localdate():%Y%m%d}"


def _keys(email, token=None):
    # By inbox, not by spelling: a.b+x@gmail.com and ab@gmail.com share one waiting
    # signup, one resend wait and one hourly limit.
    eid = _id("email", inbox_key(email))
    keys = {"pending": f"pending:{eid}", "sent": f"sent:{eid}", "per_email": f"count:email:{eid}"}
    if token:
        keys["tries"] = f"tries:{token}"
        keys["wait"] = f"wait:{token}"
    return keys


def _send(email, code):
    # The wording lives in quiz/emails.py. This module's send_mail is handed over
    # so that it stays the one name to replace when testing a mail failure here.
    emails.send_signup_code(email, code, sender=send_mail)


@_guarded
def start(request, data, resend=False):
    """Send a code for this signup and remember it. Returns an error text, or None.

    `data` is SignupForm.pending_data(), or a waiting signup when a new code is
    asked for (resend=True). A new code replaces the old one and gets its own tries.
    """
    cache = _cache()
    now = time.time()
    email = data["email"]
    keys = _keys(email)

    last = cache.get(keys["sent"])
    if last and now - last < settings.SIGNUP_CODE_RESEND_SECONDS:
        # Changed a detail (not the email) and sent the form again straight away:
        # the code already in their inbox still stands, with the new details.
        mine = request.session.get(SESSION_KEY) or {}
        pending = cache.get(keys["pending"])
        if (
            not resend
            and pending
            and pending.get("code")
            and mine.get("email") == email
            and mine.get("token") == pending.get("token")
        ):
            pending.update({name: data.get(name) for name in FIELDS})
            cache.set(keys["pending"], pending, max(1, int(pending["expires"] - now)))
            return None
        left = max(1, math.ceil(settings.SIGNUP_CODE_RESEND_SECONDS - (now - last)))
        return f"A code was just sent. You can ask for a new one in {left} seconds."

    limits = [
        (keys["per_email"], 3600, settings.SIGNUP_CODES_PER_EMAIL_HOUR, TOO_MANY_FOR_EMAIL),
        (inbox_day_key(email), 86400, settings.MAIL_CODES_PER_EMAIL_DAY, TOO_MANY_FOR_EMAIL_TODAY),
        (
            f"count:net:{_id('net', client_address(request))}",
            3600,
            settings.SIGNUP_CODES_PER_NETWORK_HOUR,
            TOO_MANY,
        ),
        (f"count:day:{timezone.localdate():%Y%m%d}", 86400, settings.SIGNUP_CODES_PER_DAY, TOO_MANY),
    ]
    counted = []
    for key, ttl, limit, message in limits:
        counted.append(key)
        if _bump(key, ttl) > limit:
            for k in counted:
                _unbump(k)
            return message

    code = f"{secrets.randbelow(10**6):06d}"
    token = secrets.token_urlsafe(18)
    try:
        _send(email, code)
    except Exception:  # noqa: BLE001  (SMTP errors of every kind)
        log.exception("signup codes: the email could not be sent")
        for k in counted:
            _unbump(k)  # a mail that was never sent does not count against anyone
        return NOT_SENT

    life = settings.SIGNUP_CODE_MINUTES * 60
    pending = {name: data.get(name) for name in FIELDS}
    pending.update(token=token, code=_code_hash(code, token), expires=now + life)
    cache.set(keys["pending"], pending, life)
    cache.set(keys["sent"], now, settings.SIGNUP_CODE_RESEND_SECONDS)
    request.session[SESSION_KEY] = {"email": email, "token": token}
    return None


def _mine(request):
    """What this browser's session says about its waiting signup, if it makes sense."""
    mine = request.session.get(SESSION_KEY)
    if isinstance(mine, dict) and all(
        isinstance(mine.get(name), str) and mine[name] for name in ("email", "token")
    ):
        return mine
    return None


@_guarded
def waiting(request):
    """This browser's waiting signup, or None. Adds `resend_in` and `wait` (seconds)."""
    mine = _mine(request)
    if mine is None:
        request.session.pop(SESSION_KEY, None)
        return None
    cache = _cache()
    keys = _keys(mine["email"], mine["token"])
    pending = cache.get(keys["pending"])
    # Another browser asking for a code for the same email replaces the token:
    # this one's signup is then over, as if it had expired.
    if not pending or pending.get("token") != mine["token"]:
        request.session.pop(SESSION_KEY, None)
        return None
    now = time.time()
    last = cache.get(keys["sent"])
    until = cache.get(keys["wait"])
    pending["resend_in"] = (
        max(0, math.ceil(settings.SIGNUP_CODE_RESEND_SECONDS - (now - last))) if last else 0
    )
    pending["wait"] = max(1, math.ceil(until - now)) if until and until > now else 0
    return pending


@_guarded
def check(request, typed):
    """Try a code: (OK, waiting signup), or (WRONG_CODE | WAIT | DEAD_CODE | GONE, message)."""
    pending = waiting(request)
    if pending is None:
        return GONE, EXPIRED
    if pending["wait"]:
        return WAIT, f"Wait {pending['wait']} seconds before trying another code."
    if not pending["code"]:
        return DEAD_CODE, DEAD
    cache = _cache()
    keys = _keys(pending["email"], pending["token"])
    life = max(1, int(pending["expires"] - time.time()))

    digits = "".join(ch for ch in str(typed or "") if ch in "0123456789")
    if len(digits) != 6:
        return WRONG_CODE, INCOMPLETE  # cannot be the code, so it is not a guess

    # Counted before the comparison, and atomically, so requests sent at the same
    # moment cannot share a try. The counter outlives the code by a few seconds.
    tries = _bump(keys["tries"], life + 5)
    right = tries <= settings.SIGNUP_CODE_MAX_TRIES and hmac.compare_digest(
        pending["code"], _code_hash(digits, pending["token"])
    )
    if right:
        return OK, pending
    if tries >= settings.SIGNUP_CODE_MAX_TRIES:
        stored = {name: pending.get(name) for name in (*FIELDS, "token", "expires")}
        stored["code"] = None  # dead: only a new code can finish this signup
        cache.set(keys["pending"], stored, life)
        return DEAD_CODE, DEAD
    if tries >= settings.SIGNUP_CODE_FREE_TRIES:
        wait = settings.SIGNUP_CODE_TRY_WAIT_SECONDS
        cache.set(keys["wait"], time.time() + wait, wait)
    return WRONG_CODE, WRONG


@_guarded
def clear(request):
    """Forget this browser's waiting signup (it was finished, or the details are being changed)."""
    mine = _mine(request)
    request.session.pop(SESSION_KEY, None)
    if mine:
        cache = _cache()
        keys = _keys(mine["email"], mine["token"])
        pending = cache.get(keys["pending"])
        if pending and pending.get("token") == mine["token"]:
            cache.delete(keys["pending"])
        cache.delete_many([keys["tries"], keys["wait"]])
