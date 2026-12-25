"""Email codes for a forgotten password.

The same machinery as the signup codes (quiz/signup_codes.py), in the same
"signup" cache and with the same settings, but under its own cache keys and its
own session key, so a reset code can never finish a signup and a signup code can
never reset a password. Two counters are shared with signup on purpose: the
per-network and the per-day one, because every mail leaves from one Gmail account,
and the per-inbox daily one (MAIL_CODES_PER_EMAIL_DAY), so that signup and reset
mails to one person are capped together.

Nothing here may tell a visitor whether an email has an account. So every
request is counted against the limits before the account is looked up, and an
email with no account (or with one that may not be reset) gets a waiting reset
like any other: no mail is sent, and no code typed for it can ever be right.

Every public function raises signup_codes.Unavailable when the cache cannot be
reached.
"""

import hmac
import logging
import math
import secrets
import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone

from . import emails, signup_codes
from .forms import inbox_key, user_for_email
from .signup_codes import (
    DEAD, DEAD_CODE, GONE, INCOMPLETE, OK, WAIT, WRONG, WRONG_CODE,
    TOO_MANY_FOR_EMAIL_TODAY, Unavailable, _bump, _code_hash, _guarded, _id, _unbump,
    client_address, inbox_day_key,
)

log = logging.getLogger(__name__)

SESSION_KEY = "reset_pending"

ASK_STAFF = "Please ask a Zenox team member to help you."
UNAVAILABLE = f"We can't send codes right now. {ASK_STAFF}"
TOO_MANY_FOR_EMAIL = (
    "Too many codes were sent to this email. Try again in an hour, or ask a Zenox team "
    "member to help you."
)
TOO_MANY = f"Too many codes have been sent for now. {ASK_STAFF}"
EXPIRED = "That code has expired. Enter your email again to get a new one."

__all__ = [
    "DEAD", "DEAD_CODE", "EXPIRED", "GONE", "INCOMPLETE", "OK", "SESSION_KEY", "TOO_MANY",
    "TOO_MANY_FOR_EMAIL", "TOO_MANY_FOR_EMAIL_TODAY", "UNAVAILABLE", "Unavailable", "WAIT", "WRONG", "WRONG_CODE",
    "check", "clear", "resettable_user", "start", "waiting",
]


def _cache():
    return signup_codes._cache()  # the one cache, and the one name to replace in a test


def _keys(email, token=None):
    # By inbox, like signup: a.b+x@gmail.com and ab@gmail.com share one waiting
    # reset, one resend wait and one hourly limit.
    eid = _id("email", inbox_key(email))
    keys = {
        "pending": f"reset:pending:{eid}",
        "sent": f"reset:sent:{eid}",
        "per_email": f"reset:count:email:{eid}",
    }
    if token:
        keys["tries"] = f"reset:tries:{token}"
        keys["wait"] = f"reset:wait:{token}"
    return keys


def _may_reset(user):
    """Students only. Staff use `manage.py changepassword`; an account that is
    switched off or has no password (agent-bot) is not given one this way."""
    return bool(
        user
        and user.is_active
        and not user.is_staff
        and not user.is_superuser
        and user.has_usable_password()
        and "@" in (user.email or user.username)
    )


def _address(user):
    return user.email or user.username


def resettable_user(pk):
    """The account of a waiting reset, if it may still be reset. Not a cache call."""
    user = get_user_model().objects.filter(pk=pk).first() if pk else None
    return user if _may_reset(user) else None


@_guarded
def start(request, email, resend=False):
    """Begin a reset for the email as typed. Returns an error text, or None.

    None means "go on to the code page", whether or not a mail was sent: the
    caller must not be able to tell. The mail goes to the address stored on the
    account, never to the one that was typed.
    """
    cache = _cache()
    now = time.time()
    keys = _keys(email)

    last = cache.get(keys["sent"])
    if last and now - last < settings.SIGNUP_CODE_RESEND_SECONDS:
        # Went back to the email and sent the same one again straight away: the
        # code already on its way still stands.
        mine = _mine(request) or {}
        pending = cache.get(keys["pending"])
        if (
            not resend
            and pending
            and mine.get("email") == email
            and mine.get("token") == pending.get("token")
        ):
            return None
        left = max(1, math.ceil(settings.SIGNUP_CODE_RESEND_SECONDS - (now - last)))
        return f"A code was just sent. You can ask for a new one in {left} seconds."

    # Counted before the account is looked up, so that the limits say the same
    # thing for an email with an account and one without. The network, day and
    # inbox-per-day counters are signup's own keys: one Gmail quota.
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
                _unbump(k)  # a refusal is not a send
            return message

    token = secrets.token_urlsafe(18)
    user = user_for_email(email)
    if _may_reset(user):
        code = f"{secrets.randbelow(10**6):06d}"
        stored = {"user_id": user.pk, "code": _code_hash(code, token)}
        try:
            emails.send_reset_code(_address(user), user.first_name, code)
        except Exception:  # noqa: BLE001  (SMTP errors of every kind)
            # Saying so would tell the visitor that the account exists. The code
            # page is shown as usual; "Send a new code" tries again in a minute.
            log.exception("reset codes: the email could not be sent")
            for k in counted:
                _unbump(k)  # a mail that was never sent does not count against anyone
    else:
        # No account to reset: nothing is sent, and this can match no code.
        stored = {"user_id": None, "code": "none:" + secrets.token_hex(16)}

    life = settings.SIGNUP_CODE_MINUTES * 60
    stored.update(email=email, token=token, expires=now + life)
    cache.set(keys["pending"], stored, life)
    cache.set(keys["sent"], now, settings.SIGNUP_CODE_RESEND_SECONDS)
    request.session[SESSION_KEY] = {"email": email, "token": token}
    return None


def _mine(request):
    """What this browser's session says about its waiting reset, if it makes sense."""
    mine = request.session.get(SESSION_KEY)
    if isinstance(mine, dict) and all(
        isinstance(mine.get(name), str) and mine[name] for name in ("email", "token")
    ):
        return mine
    return None


@_guarded
def waiting(request):
    """This browser's waiting reset, or None. Adds `resend_in` and `wait` (seconds)."""
    mine = _mine(request)
    if mine is None:
        request.session.pop(SESSION_KEY, None)
        return None
    cache = _cache()
    keys = _keys(mine["email"], mine["token"])
    pending = cache.get(keys["pending"])
    # Another browser asking for a code for the same email replaces the token:
    # this one's reset is then over, as if it had expired.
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
    """Try a code: (OK, waiting reset), or (WRONG_CODE | WAIT | DEAD_CODE | GONE, message).

    The same rules and the same texts as a signup code.
    """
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
    # moment cannot share a try.
    tries = _bump(keys["tries"], life + 5)
    right = (
        tries <= settings.SIGNUP_CODE_MAX_TRIES
        and pending.get("user_id")
        and hmac.compare_digest(pending["code"], _code_hash(digits, pending["token"]))
    )
    if right:
        return OK, pending
    if tries >= settings.SIGNUP_CODE_MAX_TRIES:
        stored = {name: pending.get(name) for name in ("email", "user_id", "token", "expires")}
        stored["code"] = None  # dead: only a new code can finish this reset
        cache.set(keys["pending"], stored, life)
        return DEAD_CODE, DEAD
    if tries >= settings.SIGNUP_CODE_FREE_TRIES:
        wait = settings.SIGNUP_CODE_TRY_WAIT_SECONDS
        cache.set(keys["wait"], time.time() + wait, wait)
    return WRONG_CODE, WRONG


@_guarded
def clear(request):
    """Forget this browser's waiting reset (the password was changed)."""
    mine = _mine(request)
    request.session.pop(SESSION_KEY, None)
    if mine:
        cache = _cache()
        keys = _keys(mine["email"], mine["token"])
        pending = cache.get(keys["pending"])
        if pending and pending.get("token") == mine["token"]:
            cache.delete(keys["pending"])
        cache.delete_many([keys["tries"], keys["wait"]])
