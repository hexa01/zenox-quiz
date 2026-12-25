"""Forgot password: /password-reset/.

One page, two steps, like signup with an email code. Step one asks for the
email. Step two shows it locked, with a field for the code and one for the new
password. The buttons of step two post an `action`: verify, resend or edit.

The page never says whether an email has an account: step two looks and behaves
the same either way (quiz/reset_codes.py). It works with SIGNUP_EMAIL_CODE on or off.
"""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.shortcuts import redirect, render

from . import reset_codes
from .forms import NewPasswordForm, ResetEmailForm
from .views import _finish_pending_checkins, _safe_next

SENT = "If there is an account for that email, we have sent it a 6-digit code."
NEW_CODE = "If there is an account for that email, we have sent it a new code. The old one no longer works."
CHANGED = "Your password has been changed."


def password_reset(request):
    if request.user.is_authenticated:
        return redirect("home")
    data = request.POST if request.method == "POST" else request.GET
    next_url = _safe_next(request, data.get("next")) or ""
    try:
        return _reset(request, next_url)
    except reset_codes.Unavailable:
        # Only step one posts an email; the code page's buttons post none.
        typed = ""
        if request.method == "POST" and not request.POST.get("action"):
            typed = _typed_email(request)
        return _email_page(request, next_url, email=typed, error=reset_codes.UNAVAILABLE)


def _typed_email(request):
    """What was typed as the email, safe to show again in the field."""
    return str(request.POST.get("email", "")).replace("\x00", "")[:150]


def _email_page(request, next_url, email="", email_error="", error=""):
    return render(
        request,
        "registration/password_reset.html",
        {"next": next_url, "email": email, "email_error": email_error, "error": error},
    )


def _code_page(request, pending, next_url, code_error="", password_error="", notice=""):
    """The second step. Nothing typed into it (code, new password) is shown again."""
    return render(
        request,
        "registration/password_reset.html",
        {
            "next": next_url,
            "code_step": True,
            "email": pending["email"],
            "sent": SENT,
            "code_error": code_error,
            "password_error": password_error,
            "notice": notice,
            "resend_in": pending.get("resend_in", 0),
            "minutes": settings.SIGNUP_CODE_MINUTES,
        },
    )


def _forget_reset(request):
    """Drop the waiting reset. A cache that fails here must not undo a finished reset."""
    try:
        reset_codes.clear(request)
    except reset_codes.Unavailable:
        request.session.pop(reset_codes.SESSION_KEY, None)


def _reset(request, next_url):
    pending = reset_codes.waiting(request)
    if request.method != "POST":
        if pending:
            return _code_page(request, pending, next_url)
        return _email_page(request, next_url)

    action = request.POST.get("action", "")
    if action in ("verify", "resend", "edit") and pending is None:
        return _email_page(request, next_url, error=reset_codes.EXPIRED)

    if action == "edit":
        return _email_page(request, next_url, email=pending["email"])

    if action == "resend":
        error = reset_codes.start(request, pending["email"], resend=True)
        pending = reset_codes.waiting(request) or pending
        if error:
            return _code_page(request, pending, next_url, code_error=error)
        return _code_page(request, pending, next_url, notice=NEW_CODE)

    if action == "verify":
        # The password first: one that is refused must not cost a try of the code.
        form = NewPasswordForm(request.POST)
        if not form.is_valid():
            problem = " ".join(str(e) for e in form.errors.get("password", [])) or "Choose a password."
            return _code_page(request, pending, next_url, password_error=problem)
        result, detail = reset_codes.check(request, request.POST.get("code", ""))
        if result == reset_codes.GONE:
            return _email_page(request, next_url, error=detail)
        if result != reset_codes.OK:
            pending = reset_codes.waiting(request) or pending
            return _code_page(request, pending, next_url, code_error=detail)
        # The account may have been switched off or made staff while the code was
        # on its way: look again.
        user = reset_codes.resettable_user(detail.get("user_id"))
        _forget_reset(request)
        if user is None:
            return _email_page(request, next_url, error=reset_codes.EXPIRED)
        user.set_password(form.cleaned_data["password"])
        user.save(update_fields=["password"])
        # A new password ends every other session of the account (Django ties a
        # session to the password hash); this browser gets a fresh one.
        login(request, user)
        _finish_pending_checkins(request)
        messages.success(request, CHANGED)
        return redirect(next_url or "home")

    # Step one: the email.
    form = ResetEmailForm(request.POST)
    if not form.is_valid():
        problem = " ".join(str(e) for e in form.errors.get("email", [])) or "Enter your email."
        return _email_page(request, next_url, email=_typed_email(request), email_error=problem)
    email = form.cleaned_data["email"]
    error = reset_codes.start(request, email)
    pending = None if error else reset_codes.waiting(request)
    if pending is None:
        return _email_page(request, next_url, email=email, error=error or reset_codes.EXPIRED)
    return _code_page(request, pending, next_url)
