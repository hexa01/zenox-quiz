from django import forms
from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.forms import AuthenticationForm

User = get_user_model()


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
        if User.objects.filter(username__iexact=email).exists():
            raise forms.ValidationError(
                "An account with this email already exists. Log in instead."
            )
        return email

    def clean_password(self):
        password = self.cleaned_data["password"]
        password_validation.validate_password(password)
        return password

    def save(self):
        data = self.cleaned_data
        return User.objects.create_user(
            username=data["email"],
            email=data["email"],
            password=data["password"],
            first_name=data["full_name"],
        )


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
