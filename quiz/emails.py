"""Every mail the site sends, and its wording. Plain text only.

To change what a mail says, edit the constants below. The names in braces are
filled in when the mail is sent: {code}, {minutes} (how long the code works)
and, in the reset mail, {name} (the student's first name, or "there").
"""

from django.conf import settings
from django.core.mail import send_mail

SIGNUP_SUBJECT = "{code} is your Zenox Academy code"
SIGNUP_BODY = (
    "Your Zenox Academy sign-up code is {code}\n\n"
    "Type it into the sign-up page. It works for {minutes} minutes.\n\n"
    "If you did not try to sign up, you can ignore this email.\n"
)

RESET_SUBJECT = "{code} is your Zenox Academy password reset code"
RESET_BODY = (
    "Hi {name},\n\n"
    "Your code to reset your Zenox Academy password is {code}\n\n"
    "Type it into the reset page and choose a new password. It works for {minutes} minutes.\n\n"
    "If you did not ask for this, ignore this email: your password stays the same.\n"
)

# Not sent yet: the wording is kept here so that it is ready when the welcome
# mail is wired up. Nothing in the code uses these two.
WELCOME_SUBJECT = "Welcome to Zenox Academy"
WELCOME_BODY = (
    "Hi {name},\n\n"
    "Your Zenox Academy account is ready. Log in with this email at events.zenoxacademy.com "
    "to join quizzes at our workshops and events.\n\n"
    "See you there,\n"
    "Zenox Academy\n"
    "zenoxacademy.com\n"
)


def _deliver(email, subject, body, sender=None):
    # `sender` lets a caller pass its own send_mail; without one, this module's is
    # looked up now, so a test that replaces it is seen.
    (sender or send_mail)(
        subject=subject,
        message=body,
        from_email=None,  # DEFAULT_FROM_EMAIL
        recipient_list=[email],
        fail_silently=False,
    )


def send_signup_code(email, code, sender=None):
    values = {"code": code, "minutes": settings.SIGNUP_CODE_MINUTES}
    _deliver(email, SIGNUP_SUBJECT.format(**values), SIGNUP_BODY.format(**values), sender)


def send_reset_code(email, name, code, sender=None):
    # One word of the name, and nothing that could start a new line in the mail.
    first = " ".join((name or "").split()).split(" ")[0][:40]
    values = {"code": code, "minutes": settings.SIGNUP_CODE_MINUTES, "name": first or "there"}
    _deliver(email, RESET_SUBJECT.format(**values), RESET_BODY.format(**values), sender)
