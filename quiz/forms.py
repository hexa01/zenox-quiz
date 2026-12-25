from django import forms
from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.db.models import Q, Value
from django.db.models.functions import Lower, Replace

from .models import StudentProfile, normalize_phone

User = get_user_model()

EMAIL_TAKEN = "An account with this email already exists. Log in instead."
PHONE_TAKEN = "An account with this phone number already exists. Log in instead."
GMAIL = ("@gmail.com", "@googlemail.com")


def inbox_key(email):
    """What identifies the inbox an address delivers to: for limits and uniqueness."""
    email = email.strip().lower()
    return _gmail_key(email) or email


def _gmail_key(email):
    """Gmail delivers a.b+tag@gmail.com to ab@gmail.com: one inbox, so one account.

    Returns the address with the tag and every dot removed, or None for other
    providers, where dots and tags can be different people.
    """
    local, _, domain = email.rpartition("@")
    if f"@{domain}" not in GMAIL:
        return None
    # googlemail.com is the same service: both spellings are one inbox.
    return local.split("+", 1)[0].replace(".", "") + "@gmailcom"


def email_taken(email):
    if User.objects.filter(username__iexact=email).exists():
        return True
    key = _gmail_key(email)
    if key is None:
        return False
    return _gmail_account(key) is not None


def _gmail_account(key):
    """The first account whose username is any spelling of this Gmail inbox, or None."""
    base = key.split("@", 1)[0]
    # The database narrows it down (dots gone, starts with the name, a Gmail address);
    # the "+tag" part is compared here, since stored usernames may carry one.
    candidates = (
        User.objects.annotate(k=Replace(Lower("username"), Value("."), Value("")))
        .filter(Q(k__startswith=base + "@") | Q(k__startswith=base + "+"))
        .filter(Q(k__endswith="@gmailcom") | Q(k__endswith="@googlemailcom"))
        .order_by("pk")
    )
    for user in candidates:
        if _gmail_key(user.username.strip().lower()) == key:
            return user
    return None


def user_for_email(email):
    """The account an email address belongs to, or None.

    The same idea of "the same address" as email_taken: the username or the email
    as typed, in any case, then the Gmail inbox it delivers to. Used by the
    password reset, which must never say what this returned.
    """
    email = email.strip().lower()
    if not email:
        return None
    user = User.objects.filter(username__iexact=email).order_by("pk").first()
    if user:
        return user
    # An account made in the admin may have a username that is not its email.
    by_email = list(User.objects.filter(email__iexact=email).order_by("pk")[:2])
    if by_email:
        return by_email[0] if len(by_email) == 1 else None  # two accounts: nobody's to reset
    key = _gmail_key(email)
    if key is None:
        return None
    return _gmail_account(key)


def phone_taken(phone):
    return bool(phone) and StudentProfile.objects.filter(phone=phone).exists()


def create_student(data):
    """Create the account from cleaned signup data. `password_hash` may stand in for
    `password` (a signup that waited for its email code keeps only the hash).

    Raises IntegrityError when the email or phone was taken in the meantime.
    """
    with transaction.atomic():
        user = User(username=data["email"], email=data["email"], first_name=data["full_name"])
        if data.get("password_hash"):
            user.password = data["password_hash"]
        else:
            user.set_password(data["password"])
        user.save()
        StudentProfile.objects.create(user=user, phone=data.get("phone") or None)
    return user


class SignupForm(forms.Form):
    full_name = forms.CharField(
        max_length=80,
        label="Full name",
        help_text="Shown on the leaderboard.",
        widget=forms.TextInput(attrs={"autocomplete": "name"}),
    )
    email = forms.EmailField(
        label="Email",
        max_length=150,  # it is stored as the username, which holds 150 characters
        widget=forms.EmailInput(attrs={"autocomplete": "email"})
    )
    phone = forms.CharField(
        label="Phone number",
        max_length=20,
        help_text="Your mobile number, so we can reach you if you win. It is never shown publicly.",
        error_messages={"required": "Enter your mobile number."},
        widget=forms.TextInput(attrs={"autocomplete": "tel", "inputmode": "tel"}),
    )
    password = forms.CharField(
        label="Password",
        min_length=6,
        strip=False,  # the log-in form checks the password exactly as typed, so store it that way
        help_text="At least 6 characters.",
        error_messages={"min_length": "Use at least 6 characters.", "required": "Choose a password."},
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def clean_full_name(self):
        return " ".join(self.cleaned_data["full_name"].split())

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if email_taken(email):
            raise forms.ValidationError(EMAIL_TAKEN)
        return email

    def clean_phone(self):
        phone = normalize_phone(self.cleaned_data["phone"])
        if not phone:
            raise forms.ValidationError(
                "Enter a 10-digit mobile number, for example 98XXXXXXXX."
            )
        if phone_taken(phone):
            raise forms.ValidationError(PHONE_TAKEN)
        return phone

    def clean_password(self):
        password = self.cleaned_data["password"]
        password_validation.validate_password(password)
        return password

    def save(self):
        return create_student(self.cleaned_data)

    def pending_data(self):
        """What a signup waiting for its email code keeps: never the password itself."""
        data = self.cleaned_data
        return {
            "full_name": data["full_name"],
            "email": data["email"],
            "phone": data["phone"],
            "password_hash": make_password(data["password"]),
        }


class ResetEmailForm(forms.Form):
    """Step one of the password reset: only the address. It never looks the account up."""

    email = forms.EmailField(
        label="Email",
        max_length=150,
        error_messages={"required": "Enter your email."},
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()


class NewPasswordForm(forms.Form):
    """The new password of a reset: the same rules as the password at signup."""

    password = forms.CharField(
        label="New password",
        min_length=6,
        strip=False,
        help_text="At least 6 characters.",
        error_messages={"min_length": "Use at least 6 characters.", "required": "Choose a password."},
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    clean_password = SignupForm.clean_password


class EmailLoginForm(AuthenticationForm):
    username = forms.CharField(
        label="Email",
        widget=forms.EmailInput(attrs={"autocomplete": "username"}),
    )

    error_messages = {
        **AuthenticationForm.error_messages,
        "invalid_login": "That email and password don't match. Check both and try again.",
    }

    def clean_username(self):
        return self.cleaned_data["username"].strip().lower()


class ImportQuestionsForm(forms.Form):
    text = forms.CharField(
        label="Questions",
        widget=forms.Textarea(attrs={"rows": 18, "spellcheck": "false"}),
    )
    replace = forms.BooleanField(
        required=False,
        label="Replace this quiz's existing questions",
        help_text="Deletes current questions and any answers students gave to them.",
    )


def parse_questions(text):
    """Parse the paste-in format. Returns (questions, errors).

    Q: question text
    * correct choice
    - wrong choice
    E: optional explanation
    """
    questions, errors, current = [], [], None
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        head = line[:2].upper()
        if head == "Q:":
            current = {"text": line[2:].strip(), "choices": [], "explanation": "", "line": number}
            questions.append(current)
        elif current is None:
            errors.append(f"Line {number}: expected a question starting with 'Q:'.")
        elif line[0] in "*-":
            current["choices"].append((line[1:].strip(), line[0] == "*"))
        elif head == "E:":
            current["explanation"] = line[2:].strip()
        else:
            errors.append(
                f"Line {number}: start lines with 'Q:', '*' (correct), '-' (wrong) or 'E:'."
            )
    for q in questions:
        where = f"Question on line {q['line']}"
        if not q["text"]:
            errors.append(f"{where}: the question text is empty.")
        if len(q["choices"]) < 2:
            errors.append(f"{where}: needs at least 2 choices.")
        if sum(1 for _, ok in q["choices"] if ok) != 1:
            errors.append(f"{where}: mark exactly one choice as correct with '*'.")
        if any(not t for t, _ in q["choices"]):
            errors.append(f"{where}: a choice is empty.")
        if any(len(t) > 500 for t, _ in q["choices"]):
            errors.append(f"{where}: a choice is longer than 500 characters.")
    if not questions and not errors:
        errors.append("No questions found.")
    return questions, errors
