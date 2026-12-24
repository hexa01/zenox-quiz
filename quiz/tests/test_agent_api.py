"""The agent API (django-agent-content at /api/agent/): what quiz/agent_resources.py
exposes, what it keeps out, and the `agent_key` command that makes its keys."""

import io
import json
import shutil
import tempfile
import unittest
from datetime import timedelta

from django.contrib.admin.models import ADDITION, CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from agent_content.models import APIKey

from ..models import (
    CHECKIN_ROTATING_CODE_LENGTH, CHECKIN_STATIC_CODE_LENGTH, Answer, Attempt, Choice,
    Partner, Question, Quiz, SignupSource, Workshop, WorkshopPartner,
)
from .base import Base, minutes
from ..views import ranked_attempts

User = get_user_model()

# Uploads made by these tests go here, never into the project's media folder.
MEDIA = tempfile.mkdtemp(prefix="zenox-test-agent-media-")
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
API = "/api/agent/"
GOOD = [{"text": "Paris", "is_correct": True}, {"text": "Rome", "is_correct": False},
        {"text": "Oslo"}]
GOOD_SAVED = [{"text": "Paris", "is_correct": True}, {"text": "Rome", "is_correct": False},
              {"text": "Oslo", "is_correct": False}]


def tearDownModule():
    shutil.rmtree(MEDIA, ignore_errors=True)


def upload(name="cover.png", content=PNG, content_type="image/png"):
    return SimpleUploadedFile(name, content, content_type=content_type)


def make_key(label="t", *extra):
    """Run `agent_key` and return the raw key it prints."""
    out = io.StringIO()
    call_command("agent_key", "--label", label, *extra, stdout=out)
    lines = [line.strip() for line in out.getvalue().splitlines() if line.strip().startswith("ac_")]
    assert len(lines) == 1, out.getvalue()
    return lines[0]


def bad_choices():
    """Every shape of `choices` that must be refused, by label."""
    yes, no = {"text": "Yes", "is_correct": True}, {"text": "No", "is_correct": False}
    return {
        "none correct": [no, no],
        "two correct": [yes, yes, no],
        "one choice": [yes],
        "empty list": [],
        "blank text": [yes, {"text": "   ", "is_correct": False}],
        "missing text": [yes, {"is_correct": False}],
        "too long": [yes, {"text": "x" * 501}],
        "truthy but not true": [{"text": "Yes", "is_correct": "true"}, {"text": "Maybe", "is_correct": 1}],
        "list of strings": ["Yes", "No"],
        "a dict": {"text": "Yes", "is_correct": True},
        "a number": 7,
        "null": None,
        "garbage string": "Paris, Rome",
        "json string of a dict": '{"text": "Yes"}',
        "json string, none correct": json.dumps([no, no]),
    }


@override_settings(MEDIA_ROOT=MEDIA, AGENT_CONTENT_RATE_LIMIT=100_000)
class AgentBase(Base):
    def setUp(self):
        super().setUp()
        self.raw = make_key()
        self.bot = User.objects.get(username="agent-bot")

    # ---- requests ----
    def auth(self, raw=None):
        return {"HTTP_AUTHORIZATION": f"Bearer {raw or self.raw}"}

    def call(self, method, path, data=None, raw=None, secure=True):
        kwargs = {"secure": secure, **self.auth(raw)}
        if data is not None:
            kwargs.update(data=json.dumps(data), content_type="application/json")
        response = getattr(self.client, method)(API + path, **kwargs)
        self.assert_no_secrets(response)
        return response

    def get(self, path="", **kw):
        return self.call("get", path, **kw)

    def post(self, path, data=None, **kw):
        return self.call("post", path, {} if data is None else data, **kw)

    def patch(self, path, data, **kw):
        return self.call("patch", path, data, **kw)

    def send_file(self, path, file, part="file", data=None):
        body = {part: file}
        if data is not None:
            body["data"] = json.dumps(data)
        response = self.client.post(API + path, body, secure=True, **self.auth())
        self.assert_no_secrets(response)
        return response

    def ok(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content[:600])
        return response.json()

    def refused(self, response, status=400):
        self.assertEqual(response.status_code, status, response.content[:600])
        return response.json()

    # ---- the secrets rule, checked on every response ----
    def secrets_of(self, programme):
        """The secret and every code that can be made from it now, whatever the mode."""
        return [
            programme.checkin_secret,
            programme._checkin_code("static", CHECKIN_STATIC_CODE_LENGTH),
            programme._checkin_code(str(programme._checkin_window()), CHECKIN_ROTATING_CODE_LENGTH),
        ]

    def assert_no_secrets(self, response):
        body = response.content.decode()
        if response.status_code < 400:  # a refusal may echo the name the request itself sent
            self.assertNotIn("checkin_secret", body)
        for programme in Workshop.objects.all():
            self.assertTrue(programme.checkin_secret)
            for value in self.secrets_of(programme):
                self.assertNotIn(value, body)

    # ---- builders ----
    def make_programme(self, slug="expo", **kw):
        kw.setdefault("name", slug.replace("-", " ").title())
        kw.setdefault("kind", Workshop.EVENT)
        return Workshop.objects.create(slug=slug, **kw)

    def new_programme(self, slug="summit", **extra):
        data = {"name": "Summit", "slug": slug, "kind": "event", "checkin_mode": "off",
                "starts_on": str(timezone.localdate()), **extra}
        return self.post("programmes/", data)

    def new_quiz(self, workshop=None, **extra):
        data = {"workshop": workshop or self.workshop.slug, "title": "Recap", "day": 1,
                "opens_at": (self.now + minutes(60)).isoformat(), "open_minutes": 15,
                "time_limit_minutes": 10, "entry_minutes": 15, **extra}
        return self.post("quizzes/", data)

    def add_q(self, quiz_id, **extra):
        data = {"text": "Capital of France?", "choices": GOOD, **extra}
        return self.post(f"quizzes/{quiz_id}/add_question/", data)

    def choice_rows(self, **filters):
        return list(Choice.objects.filter(**filters).order_by("id")
                    .values_list("id", "question_id", "text", "is_correct"))


# --------------------------------------------------------------------------- keys


class KeyAndTransportTests(AgentBase):
    def test_no_key_is_refused(self):
        response = self.client.get(API, secure=True)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["WWW-Authenticate"], "Bearer")

    def test_bad_key_is_refused(self):
        for value in ["Bearer ac_not-a-key", "Bearer ", "Basic abc", f"Token {self.raw}", self.raw]:
            response = self.client.get(API, secure=True, HTTP_AUTHORIZATION=value)
            self.assertEqual(response.status_code, 401, value[:12])

    def test_every_endpoint_needs_a_key(self):
        for path in ["", "programmes/", "programmes/genai-workshop/", "quizzes/", "questions/",
                     "partners/", "programme_partners/", "programmes/genai-workshop/hide/"]:
            self.assertEqual(self.client.get(API + path, secure=True).status_code, 401, path)
            self.assertEqual(
                self.client.post(API + path, "{}", content_type="application/json",
                                 secure=True).status_code, 401, path)
        self.workshop.refresh_from_db()
        self.assertTrue(self.workshop.is_active)

    def test_revoked_key_is_refused(self):
        self.ok(self.get())
        APIKey.objects.get().revoke()
        self.assertEqual(self.get().status_code, 401)

    def test_expired_key_is_refused(self):
        APIKey.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.get().status_code, 401)

    def test_key_of_an_inactive_account_is_refused(self):
        User.objects.filter(pk=self.bot.pk).update(is_active=False)
        self.assertEqual(self.get().status_code, 401)

    def test_a_session_login_is_not_a_key(self):
        self.login(self.make_staff())
        self.assertEqual(self.client.get(API, secure=True).status_code, 401)
        self.assertEqual(self.client.get(API + "quizzes/", secure=True).status_code, 401)

    def test_plain_http_is_refused(self):
        response = self.get(secure=False)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("resources", response.json())
        self.assertEqual(self.post("programmes/genai-workshop/hide/", secure=False).status_code, 403)
        self.workshop.refresh_from_db()
        self.assertTrue(self.workshop.is_active)

    @override_settings(AGENT_CONTENT_REQUIRE_HTTPS=False)
    def test_plain_http_is_allowed_when_the_setting_says_so(self):
        self.assertIn("resources", self.ok(self.get(secure=False)))
        # ... but still not without a key.
        self.assertEqual(self.client.get(API).status_code, 401)

    def test_the_key_is_stored_as_a_hash(self):
        key = APIKey.objects.get()
        self.assertNotIn(self.raw, [key.key_hash, key.prefix, key.label])
        self.assertTrue(self.raw.startswith(key.prefix))

    def test_body_must_be_a_json_object(self):
        for body in ["not json", "[1, 2]"]:
            response = self.client.post(API + "partners/", body, content_type="application/json",
                                        secure=True, **self.auth())
            self.assertEqual(response.status_code, 400, body)
        self.assertFalse(Partner.objects.exists())

    def test_unknown_resource_and_item(self):
        self.assertEqual(self.get("users/").status_code, 404)
        self.assertEqual(self.get("programmes/nope/").status_code, 404)
        self.assertEqual(self.post("programmes/genai-workshop/renew_secret/").status_code, 404)

    @override_settings(AGENT_CONTENT_RATE_LIMIT=3)
    def test_rate_limit(self):
        codes = [self.get().status_code for _ in range(5)]
        self.assertEqual(codes, [200, 200, 200, 429, 429])


class AgentKeyCommandTests(AgentBase):
    def test_the_account_is_staff_and_cannot_log_in(self):
        self.assertTrue(self.bot.is_staff)
        self.assertFalse(self.bot.is_superuser)
        self.assertTrue(self.bot.is_active)
        self.assertFalse(self.bot.has_usable_password())
        self.assertEqual(self.bot.email, "")
        for password in ["", "agent-bot", "admin"]:
            self.assertFalse(self.client.login(username="agent-bot", password=password))

    def test_a_second_key_reuses_the_account(self):
        second = make_key("second", "--days", "30")
        self.assertNotEqual(second, self.raw)
        self.assertEqual(User.objects.filter(username="agent-bot").count(), 1)
        self.assertEqual(APIKey.objects.filter(user=self.bot).count(), 2)
        self.assertIsNotNone(APIKey.objects.get(label="second").expires_at)
        self.assertIsNone(APIKey.objects.get(label="t").expires_at)
        self.ok(self.get())
        self.ok(self.get(raw=second))
        self.bot.refresh_from_db()
        self.assertTrue(self.bot.is_staff)
        self.assertFalse(self.bot.has_usable_password())

    def test_an_existing_non_staff_account_is_made_staff(self):
        User.objects.filter(pk=self.bot.pk).update(is_staff=False)
        make_key("again")
        self.bot.refresh_from_db()
        self.assertTrue(self.bot.is_staff)

    def test_revoke_all(self):
        second = make_key("second")
        out = io.StringIO()
        call_command("agent_key", "--revoke", "all", stdout=out)
        self.assertIn("Revoked 2 key(s).", out.getvalue())
        self.assertEqual(self.get().status_code, 401)
        self.assertEqual(self.get(raw=second).status_code, 401)
        self.assertEqual(self.post("programmes/genai-workshop/hide/").status_code, 401)
        self.workshop.refresh_from_db()
        self.assertTrue(self.workshop.is_active)

    def test_revoke_by_prefix_leaves_the_other_key(self):
        second = make_key("second")
        call_command("agent_key", "--revoke", self.raw[:10], stdout=io.StringIO())
        self.assertEqual(self.get().status_code, 401)
        self.ok(self.get(raw=second))

    def test_list_shows_prefixes_not_keys(self):
        out = io.StringIO()
        call_command("agent_key", "--list", stdout=out)
        self.assertIn(self.raw[:10], out.getvalue())
        self.assertNotIn(self.raw, out.getvalue())
        self.assertEqual(APIKey.objects.count(), 1)  # listing made no key

    def test_the_account_has_only_the_permissions_it_needs(self):
        perms = self.bot.get_all_permissions()
        self.assertIn("quiz.change_workshop", perms)
        for perm in perms:
            self.assertTrue(perm.startswith("quiz."), perm)
            self.assertFalse(perm.startswith("quiz.delete_"), perm)
            for model in ["attempt", "answer", "attendance", "quizentry", "signupsource", "choice"]:
                self.assertFalse(perm.endswith("_" + model), perm)


# --------------------------------------------------------------------------- index


class IndexTests(AgentBase):
    def test_lists_the_five_resources_and_nothing_else(self):
        data = self.ok(self.get())
        self.assertEqual(
            sorted(resource["name"] for resource in data["resources"]),
            ["partners", "programme_partners", "programmes", "questions", "quizzes"],
        )

    def test_nothing_about_students(self):
        body = self.get().content.decode().lower()
        for word in ["attempt", "attendance", "password", "email", "quizentry", "signupsource",
                     "checkin_secret", "current_code"]:
            self.assertNotIn(word, body)
        for name in ["users", "user", "attempts", "answers", "attendances", "attendance",
                     "entries", "choices", "api-keys", "apikeys"]:
            self.assertEqual(self.get(name + "/").status_code, 404, name)

    def test_what_can_be_written(self):
        by_name = {r["name"]: r for r in self.ok(self.get())["resources"]}
        programmes = by_name["programmes"]
        self.assertEqual(programmes["lookup"], "slug")
        self.assertFalse(programmes["fields"]["is_active"]["writable"])
        self.assertFalse(programmes["fields"]["is_featured"]["writable"])
        self.assertNotIn("checkin_secret", programmes["fields"])
        self.assertEqual(sorted(programmes["actions"]), ["feature", "hide", "show", "unfeature"])
        self.assertEqual(list(programmes["uploads"]), ["cover"])
        for name in ["partners", "programme_partners", "quizzes", "questions"]:
            self.assertEqual(by_name[name]["lookup"], "id", name)
        self.assertFalse(by_name["quizzes"]["fields"]["is_published"]["writable"])
        self.assertEqual(sorted(by_name["quizzes"]["actions"]), ["add_question", "publish", "unpublish"])
        self.assertEqual(list(by_name["questions"]["actions"]), ["set_choices"])
        self.assertIs(by_name["questions"]["create"], False)
        self.assertFalse(by_name["questions"]["fields"]["quiz"]["writable"])
        self.assertEqual(list(by_name["partners"]["uploads"]), ["logo"])


# --------------------------------------------------------------------------- secrets


class SecretTests(AgentBase):
    def setUp(self):
        super().setUp()
        self.event = self.make_programme("expo", checkin_mode=Workshop.CHECKIN_QR)
        self.rotating = self.make_programme("fair", checkin_mode=Workshop.CHECKIN_ROTATING)

    def test_the_helper_would_catch_a_leak(self):
        self.assertTrue(self.event.current_code())
        self.assertTrue(self.rotating.current_code())
        self.assertIn(self.event.current_code(), self.secrets_of(self.event))
        self.assertIn(self.rotating.current_code(), self.secrets_of(self.rotating))
        for leaked in [self.event.current_code(), self.rotating.current_code(),
                       self.event.checkin_secret, "checkin_secret"]:
            fake = type("R", (), {"content": json.dumps({"x": leaked}).encode(), "status_code": 200})
            with self.assertRaises(AssertionError):
                self.assert_no_secrets(fake)

    def test_no_response_carries_a_secret_or_code(self):
        # assert_no_secrets runs inside every helper call; this walks every kind of response.
        partner = Partner.objects.create(name="Acme")
        quiz = self.make_quiz("upcoming", workshop=self.event)
        question = quiz.questions.first()
        fine = [
            self.get(),
            self.get("programmes/"),
            self.get("programmes/?kind=event"),
            self.get("programmes/?q=expo"),
            self.get("programmes/expo/"),
            self.get("programmes/fair/"),
            self.patch("programmes/expo/", {"venue": "Hall A", "checkin_mode": "rotating"}),
            self.patch("programmes/expo/", {"checkin_mode": "qr", "activities_need_checkin": True}),
            self.post("programmes/expo/hide/"),
            self.post("programmes/expo/show/"),
            self.post("programmes/expo/feature/"),
            self.post("programmes/expo/unfeature/"),
            self.send_file("programmes/expo/cover/", upload()),
            self.new_programme("fresh", checkin_mode="qr"),
            self.get("programmes/fresh/"),
            self.post("programme_partners/", {"workshop": "expo", "partner": "Acme", "role": "Sponsor", "order": 0}),
            self.get("programme_partners/"),
            self.get("partners/"),
            self.get(f"partners/{partner.pk}/"),
            self.get("quizzes/"),
            self.get(f"quizzes/{quiz.pk}/"),
            self.patch(f"quizzes/{quiz.pk}/", {"title": "Renamed"}),
            self.post(f"quizzes/{quiz.pk}/unpublish/"),
            self.add_q(quiz.pk),
            self.post(f"quizzes/{quiz.pk}/publish/"),
            self.get("questions/"),
            self.get(f"questions/{question.pk}/"),
            self.post(f"questions/{question.pk}/set_choices/", {"choices": GOOD}),
        ]
        refusals = [
            self.patch("programmes/expo/", {"checkin_secret": "x"}),
            self.patch("programmes/expo/", {"slug": "other"}),
            self.get("programmes/nope/"),
            self.post("programmes/expo/nope/"),
        ]
        self.assertEqual([r.status_code for r in fine if r.status_code >= 300], [])
        self.assertEqual([r.status_code for r in refusals], [400, 400, 404, 404])
        for response in fine + refusals:
            self.assert_no_secrets(response)

    def test_the_secret_cannot_be_written(self):
        before = self.event.checkin_secret
        data = self.refused(self.patch("programmes/expo/", {"checkin_secret": "chosen-by-agent"}))
        self.assertIn("can't be written", data["error"])
        data = self.refused(self.new_programme("fresh", checkin_secret="chosen-by-agent"))
        self.assertIn("can't be written", data["error"])
        self.assertFalse(Workshop.objects.filter(slug="fresh").exists())
        self.event.refresh_from_db()
        self.assertEqual(self.event.checkin_secret, before)
        self.assertFalse(Workshop.objects.filter(checkin_secret="chosen-by-agent").exists())

    def test_editing_a_programme_keeps_its_secret(self):
        before = self.event.checkin_secret
        self.ok(self.patch("programmes/expo/", {"venue": "Hall A", "checkin_mode": "rotating"}))
        self.ok(self.post("programmes/expo/hide/"))
        self.ok(self.post("programmes/expo/show/"))
        self.ok(self.send_file("programmes/expo/cover/", upload()))
        self.event.refresh_from_db()
        self.assertEqual(self.event.checkin_secret, before)  # printed posters still work

    def test_no_action_or_filter_reaches_the_secret(self):
        for action in ["renew_checkin_secret", "current_code", "checkin_secret", "checkin", "qr"]:
            self.assertEqual(self.post(f"programmes/expo/{action}/").status_code, 404, action)
            self.assertEqual(self.get(f"programmes/expo/{action}/").status_code, 404, action)
        # An unlisted filter is ignored, not applied: it would be an oracle for the secret.
        listed = self.ok(self.get("programmes/?checkin_secret__startswith=zzzzzz"))["results"]
        self.assertEqual(len(listed), Workshop.objects.count())

    def test_a_new_programme_gets_its_own_secret(self):
        self.ok(self.new_programme("fresh", checkin_mode="qr"), 201)
        fresh = Workshop.objects.get(slug="fresh")
        self.assertTrue(fresh.checkin_secret)
        self.assertNotEqual(fresh.checkin_secret, self.event.checkin_secret)

    def test_top_ten_shows_names_never_emails(self):
        quiz = self.make_quiz("closed")
        self.scored(self.make_user("anon.kid@example.com", name=""), quiz, 8, 30_000)
        self.scored(self.make_user("named@example.org", name="Sita"), quiz, 7, 30_000)
        response = self.get(f"quizzes/{quiz.pk}/")
        rows = self.ok(response)["top_ten"]
        self.assertEqual([row["name"] for row in rows], ["anon.kid", "Sita"])
        body = response.content.decode()
        for text in ["@", "example.com", "example.org", "named"]:
            self.assertNotIn(text, body)
        for path in ["quizzes/", "", "programmes/genai-workshop/", "questions/"]:
            self.assertNotIn("@", self.get(path).content.decode(), path)


# --------------------------------------------------------------------------- programmes


class ProgrammeTests(AgentBase):
    def test_list_and_get(self):
        self.make_programme("expo", is_active=False)
        rows = self.ok(self.get("programmes/"))["results"]
        self.assertEqual({row["slug"] for row in rows}, {"genai-workshop", "expo"})
        self.assertEqual(set(rows[0]), {"slug", "name", "kind", "starts_on", "is_active", "is_featured"})
        self.assertEqual([r["slug"] for r in self.ok(self.get("programmes/?kind=event"))["results"]], ["expo"])
        self.assertEqual([r["slug"] for r in self.ok(self.get("programmes/?q=EXP"))["results"]], ["expo"])
        quiz = self.make_quiz("live")
        SignupSource.objects.create(user=self.make_user(), workshop=self.workshop)
        SignupSource.objects.create(user=self.make_staff(), workshop=self.workshop)
        data = self.ok(self.get("programmes/genai-workshop/"))
        self.assertEqual(data["url"], "/w/genai-workshop/")
        self.assertEqual(data["quizzes"], [{"id": quiz.pk, "title": quiz.title, "day": 1, "status": "live"}])
        self.assertEqual(data["students_signed_up_here"], 1)
        self.assertEqual(data["checked_in_today"], 0)
        self.assertEqual(self.ok(self.get("programmes/expo/"))["url"], "/events/expo/")

    def test_create_is_hidden(self):
        data = self.ok(self.new_programme(venue="City Hall", description="Line one\nLine two"), 201)
        self.assertIs(data["is_active"], False)
        self.assertIs(data["is_featured"], False)
        self.assertEqual(data["url"], "/events/summit/")
        programme = Workshop.objects.get(slug="summit")
        self.assertFalse(programme.is_active)
        self.assertEqual((programme.kind, programme.venue), ("event", "City Hall"))

    def test_create_cannot_ask_to_be_shown_or_featured(self):
        for field in ["is_active", "is_featured"]:
            data = self.refused(self.new_programme(**{field: True}))
            self.assertIn(field, data["error"])
        self.assertFalse(Workshop.objects.filter(slug="summit").exists())
        self.refused(self.patch("programmes/genai-workshop/", {"is_active": False}))
        self.refused(self.patch("programmes/genai-workshop/", {"is_featured": True}))
        self.workshop.refresh_from_db()
        self.assertTrue(self.workshop.is_active)
        self.assertFalse(self.workshop.is_featured)

    def test_create_refusals(self):
        today = str(timezone.localdate())
        data = self.refused(self.post(
            "programmes/", {"slug": "x", "kind": "event", "starts_on": today, "checkin_mode": "off"}))
        self.assertIn("name", data["fields"])
        self.assertIn("slug", self.refused(self.new_programme("genai-workshop"))["fields"])
        self.assertIn("slug", self.refused(self.new_programme("Not A Slug"))["fields"])
        self.assertIn("kind", self.refused(self.new_programme("fresh", kind="party"))["fields"])
        self.assertIn("ends_on", self.refused(self.new_programme("fresh", ends_on="2000-01-01"))["fields"])
        self.assertIn("website", self.refused(self.new_programme("fresh", website="nope"))["fields"])
        self.assertEqual(Workshop.objects.count(), 1)

    def test_hidden_programme_is_not_public_until_shown(self):
        self.ok(self.new_programme(), 201)
        page = reverse("event_detail", args=["summit"])
        self.assertEqual(self.client.get(page).status_code, 404)
        self.assertEqual(self.client.get(reverse("workshop_detail", args=["summit"])).status_code, 404)
        self.assertNotContains(self.client.get(reverse("events")), "Summit")
        self.assertNotContains(self.client.get(reverse("home"), follow=True), "Summit")
        data = self.ok(self.post("programmes/summit/show/"))
        self.assertIs(data["is_active"], True)
        response = self.client.get(page)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Summit")
        self.assertContains(self.client.get(reverse("events")), "Summit")
        data = self.ok(self.post("programmes/summit/hide/"))
        self.assertIs(data["is_active"], False)
        self.assertEqual(self.client.get(page).status_code, 404)

    def test_feature_and_unfeature(self):
        self.make_programme("expo")
        self.assertIs(self.ok(self.post("programmes/expo/feature/"))["is_featured"], True)
        self.assertIs(self.ok(self.post("programmes/genai-workshop/feature/"))["is_featured"], True)
        # Only one is featured: the previous one was replaced.
        self.assertEqual(
            list(Workshop.objects.filter(is_featured=True).values_list("slug", flat=True)),
            ["genai-workshop"],
        )
        self.assertIs(self.ok(self.get("programmes/expo/"))["is_featured"], False)
        self.assertIs(self.ok(self.post("programmes/genai-workshop/unfeature/"))["is_featured"], False)
        self.assertFalse(Workshop.objects.filter(is_featured=True).exists())

    def test_feature_refuses_a_hidden_programme(self):
        self.make_programme("expo", is_active=False)
        self.workshop.is_featured = True
        self.workshop.save()
        data = self.refused(self.post("programmes/expo/feature/"))
        self.assertIn("Show the programme first", data["error"])
        self.assertFalse(Workshop.objects.get(slug="expo").is_featured)
        self.assertTrue(Workshop.objects.get(slug="genai-workshop").is_featured)

    def test_hide_also_stops_featuring(self):
        self.make_programme("expo", is_featured=True)
        data = self.ok(self.post("programmes/expo/hide/"))
        self.assertEqual((data["is_active"], data["is_featured"]), (False, False))
        self.ok(self.post("programmes/expo/show/"))
        self.assertFalse(Workshop.objects.get(slug="expo").is_featured)

    def test_actions_are_post_only(self):
        self.assertEqual(self.get("programmes/genai-workshop/hide/").status_code, 405)
        self.assertEqual(self.patch("programmes/genai-workshop/hide/", {}).status_code, 405)
        self.workshop.refresh_from_db()
        self.assertTrue(self.workshop.is_active)

    def test_slug_and_kind_are_locked_once_shown(self):
        self.make_programme("expo")
        for change in [{"slug": "expo-2"}, {"kind": "workshop"}, {"name": "X", "slug": "expo-2"}]:
            data = self.refused(self.patch("programmes/expo/", change))
            self.assertIn("can't change", data["error"])
        programme = Workshop.objects.get(slug="expo")
        self.assertEqual((programme.kind, programme.name), ("event", "Expo"))
        # Everything else can still be edited, and sending the same slug is not a change.
        data = self.ok(self.patch("programmes/expo/", {"slug": "expo", "kind": "event", "name": "Expo 2026"}))
        self.assertEqual(data["name"], "Expo 2026")

    def test_slug_and_kind_can_change_while_hidden(self):
        self.ok(self.new_programme(), 201)
        data = self.ok(self.patch("programmes/summit/", {"slug": "summit-26", "kind": "workshop"}))
        self.assertEqual((data["slug"], data["kind"], data["url"]), ("summit-26", "workshop", "/w/summit-26/"))
        self.assertEqual(self.get("programmes/summit/").status_code, 404)
        self.ok(self.post("programmes/summit-26/show/"))
        self.refused(self.patch("programmes/summit-26/", {"slug": "summit"}))
        self.ok(self.post("programmes/summit-26/hide/"))
        self.ok(self.patch("programmes/summit-26/", {"slug": "summit"}))
        self.assertEqual(Workshop.objects.filter(slug="summit").count(), 1)

    def test_update_changes_only_what_is_sent(self):
        self.make_programme("expo", venue="Hall A", description="Before")
        data = self.ok(self.patch("programmes/expo/", {"description": "After"}))
        self.assertEqual((data["venue"], data["description"], data["is_active"]), ("Hall A", "After", True))

    def test_activities_need_checkin_needs_a_checkin_mode(self):
        self.make_programme("expo")
        data = self.refused(self.patch("programmes/expo/", {"activities_need_checkin": True}))
        self.assertEqual(data["fields"]["activities_need_checkin"], ["Choose a check-in mode first."])
        data = self.refused(self.patch(
            "programmes/expo/", {"activities_need_checkin": True, "checkin_mode": "off"}))
        self.assertIn("activities_need_checkin", data["fields"])
        data = self.refused(self.new_programme(activities_need_checkin=True))
        self.assertIn("activities_need_checkin", data["fields"])
        self.assertFalse(Workshop.objects.filter(activities_need_checkin=True).exists())
        self.assertFalse(Workshop.objects.filter(slug="summit").exists())
        data = self.ok(self.patch(
            "programmes/expo/", {"activities_need_checkin": True, "checkin_mode": "open"}))
        self.assertEqual((data["activities_need_checkin"], data["checkin_mode"]), (True, "open"))
        data = self.refused(self.patch("programmes/expo/", {"checkin_mode": "sometimes"}))
        self.assertIn("checkin_mode", data["fields"])

    @unittest.expectedFailure  # BUG: ValueError (a 500) instead of 400; see the report.
    def test_turning_checkin_off_while_activities_need_it_is_a_400(self):
        # Workshop.clean() reports this on `activities_need_checkin`, a field the request did not send.
        self.make_programme("expo", checkin_mode="open", activities_need_checkin=True)
        self.refused(self.patch("programmes/expo/", {"checkin_mode": "off"}))
        self.assertEqual(Workshop.objects.get(slug="expo").checkin_mode, "open")

    @unittest.expectedFailure  # BUG: ValueError (a 500) instead of 400; see the report.
    def test_moving_the_first_day_past_the_last_is_a_400(self):
        # Workshop.clean() reports this on `ends_on`, a field the request did not send.
        today = timezone.localdate()
        self.make_programme("expo", starts_on=today, ends_on=today + timedelta(days=1))
        self.refused(self.patch("programmes/expo/", {"starts_on": str(today + timedelta(days=5))}))
        self.assertEqual(Workshop.objects.get(slug="expo").starts_on, today)

    def test_cover_upload(self):
        self.make_programme("expo")
        data = self.ok(self.send_file("programmes/expo/cover/", upload()))
        self.assertTrue(data["cover"].startswith("/media/"))
        self.assertTrue(data["cover"].endswith(".png"))
        programme = Workshop.objects.get(slug="expo")
        self.assertEqual(programme.cover.read(), PNG)
        self.assertTrue(programme.cover.path.startswith(MEDIA))

    def test_cover_upload_refusals(self):
        self.make_programme("expo")
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        bad = {
            "svg": upload("cover.svg", svg, "image/svg+xml"),
            "txt": upload("cover.txt", b"hello", "text/plain"),
            "no extension": upload("cover", PNG),
            "svg named png": upload("cover.png", svg),
            "png named svg": upload("cover.svg", PNG),
            "too big": upload("cover.png", PNG + b"\x00" * 2_000_000),
        }
        for label, file in bad.items():
            response = self.send_file("programmes/expo/cover/", file)
            self.assertEqual(response.status_code, 400, label)
            self.assertIn("cover", response.json()["fields"], label)
        self.assertFalse(Workshop.objects.get(slug="expo").cover)
        # wrong part name, wrong upload name, JSON instead of a file
        self.refused(self.send_file("programmes/expo/cover/", upload(), part="picture"))
        self.assertEqual(self.send_file("programmes/expo/logo/", upload()).status_code, 404)
        self.refused(self.post("programmes/expo/cover/", {"file": "x"}))
        self.refused(self.patch("programmes/expo/", {"cover": "/media/else.png"}))
        self.assertFalse(Workshop.objects.get(slug="expo").cover)

    def test_create_with_a_cover(self):
        data = {"name": "Summit", "slug": "summit", "kind": "event", "checkin_mode": "off",
                "starts_on": str(timezone.localdate())}
        created = self.ok(self.send_file("programmes/", upload(), part="cover", data=data), 201)
        self.assertTrue(created["cover"].endswith(".png"))
        self.assertIs(created["is_active"], False)
        refused = self.refused(self.send_file(
            "programmes/", upload("x.svg", b"<svg/>", "image/svg+xml"), part="cover",
            data={**data, "slug": "other"}))
        self.assertIn("cover", refused["fields"])
        self.assertFalse(Workshop.objects.filter(slug="other").exists())


# --------------------------------------------------------------------------- partners


class PartnerTests(AgentBase):
    def test_create_update_and_logo(self):
        data = self.ok(self.post("partners/", {"name": "Acme", "url": "https://acme.example"}), 201)
        partner = Partner.objects.get()
        self.assertEqual((data["id"], data["name"], data["url"], data["logo"]),
                         (partner.pk, "Acme", "https://acme.example", None))
        self.assertNotIn("pk", data)
        data = self.ok(self.patch(f"partners/{partner.pk}/", {"description": "Cloud sponsor"}))
        self.assertEqual((data["name"], data["description"]), ("Acme", "Cloud sponsor"))
        data = self.ok(self.send_file(f"partners/{partner.pk}/logo/", upload("logo.png")))
        self.assertTrue(data["logo"].startswith("/media/"))
        partner.refresh_from_db()
        self.assertEqual(partner.logo.read(), PNG)
        self.assertEqual(self.ok(self.get("partners/?q=acm"))["results"],
                         [{"id": partner.pk, "name": "Acme", "url": "https://acme.example"}])
        self.assertEqual(self.ok(self.get("partners/?q=zzz"))["results"], [])

    def test_refusals(self):
        self.ok(self.post("partners/", {"name": "Acme"}), 201)
        self.assertIn("name", self.refused(self.post("partners/", {"name": "Acme"}))["fields"])
        self.assertIn("name", self.refused(self.post("partners/", {"url": "https://x.example"}))["fields"])
        self.assertIn("url", self.refused(self.post("partners/", {"name": "B", "url": "not a url"}))["fields"])
        self.refused(self.post("partners/", {"name": "C", "logo": "/media/x.png"}))
        partner = Partner.objects.get()
        for file in [upload("logo.svg", b"<svg/>", "image/svg+xml"), upload("logo.txt", b"x", "text/plain"),
                     upload("logo.png", PNG + b"\x00" * 2_000_000), upload("logo.png", b"not a picture")]:
            data = self.refused(self.send_file(f"partners/{partner.pk}/logo/", file))
            self.assertIn("logo", data["fields"], file.name)
        partner.refresh_from_db()
        self.assertFalse(partner.logo)
        self.assertEqual(Partner.objects.count(), 1)


class ProgrammePartnerTests(AgentBase):
    def setUp(self):
        super().setUp()
        self.event = self.make_programme("expo")
        self.partner = Partner.objects.create(name="Acme")

    def test_create_by_slug_and_name(self):
        data = self.ok(self.post(
            "programme_partners/", {"workshop": "expo", "partner": "Acme", "role": "Sponsor", "order": 2}), 201)
        link = WorkshopPartner.objects.get()
        self.assertEqual((link.workshop, link.partner, link.role, link.order),
                         (self.event, self.partner, "Sponsor", 2))
        self.assertEqual((data["id"], data["workshop"], data["partner"], data["role"]),
                         (link.pk, "expo", "Acme", "Sponsor"))
        self.assertEqual(self.ok(self.get("programmes/expo/"))["partners"],
                         [{"id": link.pk, "partner": "Acme", "role": "Sponsor", "order": 2}])
        self.assertEqual(len(self.ok(self.get("programme_partners/?workshop__slug=expo"))["results"]), 1)
        self.assertEqual(self.ok(self.get("programme_partners/?workshop__slug=genai-workshop"))["results"], [])
        data = self.ok(self.patch(f"programme_partners/{link.pk}/", {"role": "Organiser"}))
        self.assertEqual((data["role"], data["workshop"], data["partner"]), ("Organiser", "expo", "Acme"))
        self.assertContains(self.client.get(reverse("event_detail", args=["expo"])), "Acme")

    def test_duplicate_link_is_refused(self):
        body = {"workshop": "expo", "partner": "Acme", "role": "Sponsor", "order": 0}
        self.ok(self.post("programme_partners/", body), 201)
        self.refused(self.post("programme_partners/", {**body, "role": "Organiser"}))
        self.assertEqual(WorkshopPartner.objects.count(), 1)
        self.assertEqual(WorkshopPartner.objects.get().role, "Sponsor")

    def test_unknown_partner_or_programme_is_refused_and_never_created(self):
        body = {"workshop": "expo", "partner": "Nobody Ltd", "role": "Sponsor", "order": 0}
        data = self.refused(self.post("programme_partners/", body))
        self.assertIn("partner", data["fields"])
        data = self.refused(self.post("programme_partners/", {**body, "partner": "Acme", "workshop": "nope"}))
        self.assertIn("workshop", data["fields"])
        data = self.refused(self.post("programme_partners/", {**body, "partner": self.partner.pk}))
        self.assertIn("partner", data["fields"])
        self.assertEqual(WorkshopPartner.objects.count(), 0)
        self.assertEqual(list(Partner.objects.values_list("name", flat=True)), ["Acme"])
        self.assertEqual(Workshop.objects.count(), 2)


# --------------------------------------------------------------------------- quizzes


class QuizTests(AgentBase):
    def test_create_is_a_draft(self):
        data = self.ok(self.new_quiz(), 201)
        quiz = Quiz.objects.get()
        self.assertEqual(quiz.workshop, self.workshop)
        self.assertFalse(quiz.is_published)
        self.assertEqual((data["id"], data["workshop"], data["is_published"], data["status"]),
                         (quiz.pk, "genai-workshop", False, "draft"))
        self.assertNotIn("pk", data)
        self.assertEqual((data["questions"], data["top_ten"], data["students_started"]), ([], [], 0))
        # A draft is not on the student pages.
        self.assertEqual(self.client.get(reverse("quiz_detail", args=[quiz.pk])).status_code, 404)
        self.assertNotContains(self.client.get(self.workshop.get_absolute_url()), "Recap")

    def test_create_cannot_ask_to_be_published(self):
        self.refused(self.new_quiz(is_published=True))
        self.assertFalse(Quiz.objects.exists())
        quiz = self.make_quiz("draft")
        self.refused(self.patch(f"quizzes/{quiz.pk}/", {"is_published": True}))
        self.assertFalse(Quiz.objects.get().is_published)

    def test_create_refusals(self):
        self.assertIn("workshop", self.refused(self.new_quiz(workshop="nope"))["fields"])
        self.assertIn("workshop", self.refused(self.new_quiz(workshop=self.workshop.pk))["fields"])
        self.assertIn("opens_at", self.refused(self.new_quiz(opens_at="tomorrow"))["fields"])
        self.assertIn("day", self.refused(self.new_quiz(day=0))["fields"])
        self.assertIn("title", self.refused(self.new_quiz(title=""))["fields"])
        self.assertFalse(Quiz.objects.exists())

    def test_entry_rules_come_back_as_400(self):
        opens = self.now + minutes(60)
        data = self.refused(self.new_quiz(
            opens_at=opens.isoformat(), open_minutes=15, entry_opens_at=(opens + minutes(15)).isoformat()))
        self.assertIn("entry_opens_at", data["fields"])
        data = self.refused(self.new_quiz(entry_opens_at=opens.isoformat(), entry_minutes=0))
        self.assertIn("entry_minutes", data["fields"])
        self.assertFalse(Quiz.objects.exists())
        data = self.ok(self.new_quiz(entry_opens_at=(opens - minutes(30)).isoformat(), entry_minutes=10), 201)
        self.assertIsNotNone(Quiz.objects.get().entry_opens_at)
        data = self.refused(self.patch(
            f"quizzes/{data['id']}/", {"entry_opens_at": (opens + minutes(500)).isoformat()}))
        self.assertIn("entry_opens_at", data["fields"])

    @unittest.expectedFailure  # BUG: ValueError (a 500) instead of 400; see the report.
    def test_shortening_a_quiz_past_its_entry_time_is_a_400(self):
        # Quiz.clean() reports this on `entry_opens_at`, a field the request did not send.
        quiz = self.make_quiz("upcoming", open_minutes=30, entry_opens_at=self.now + minutes(80))
        self.refused(self.patch(f"quizzes/{quiz.pk}/", {"open_minutes": 5}))
        quiz.refresh_from_db()
        self.assertEqual(quiz.open_minutes, 30)

    def test_publish_needs_complete_questions(self):
        quiz_id = self.ok(self.new_quiz(), 201)["id"]
        data = self.refused(self.post(f"quizzes/{quiz_id}/publish/"))
        self.assertIn("no questions", data["error"])

        # Incomplete questions can only come from the admin; publish still checks them.
        question = Question.objects.create(quiz_id=quiz_id, text="Half done?", order=1)
        data = self.refused(self.post(f"quizzes/{quiz_id}/publish/"))
        self.assertIn("Question 1 needs at least two choices", data["error"])

        Choice.objects.create(question=question, text="only one", is_correct=True)
        data = self.refused(self.post(f"quizzes/{quiz_id}/publish/"))
        self.assertIn("Question 1 needs at least two choices", data["error"])

        Choice.objects.create(question=question, text="two", is_correct=False)
        Choice.objects.filter(question=question).update(is_correct=False)
        data = self.refused(self.post(f"quizzes/{quiz_id}/publish/"))
        self.assertIn("Question 1 has no correct choice", data["error"])
        self.assertFalse(Quiz.objects.get(pk=quiz_id).is_published)

        self.ok(self.post(f"questions/{question.pk}/set_choices/", {"choices": GOOD}))
        Question.objects.create(quiz_id=quiz_id, text="Second?", order=2)
        data = self.refused(self.post(f"quizzes/{quiz_id}/publish/"))
        self.assertIn("Question 2", data["error"])
        self.assertNotIn("Question 1", data["error"])
        Question.objects.filter(order=2).delete()
        self.ok(self.add_q(quiz_id))

        data = self.ok(self.post(f"quizzes/{quiz_id}/publish/"))
        self.assertEqual((data["is_published"], data["status"]), (True, "upcoming"))
        self.assertTrue(Quiz.objects.get(pk=quiz_id).is_published)
        self.assertEqual(self.client.get(reverse("quiz_detail", args=[quiz_id])).status_code, 200)

    def test_publish_checks_the_entry_rules_again(self):
        quiz = self.make_quiz("draft", n_questions=1)
        Quiz.objects.filter(pk=quiz.pk).update(entry_opens_at=quiz.closes_at + minutes(5))
        self.refused(self.post(f"quizzes/{quiz.pk}/publish/"))
        self.assertFalse(Quiz.objects.get(pk=quiz.pk).is_published)

    def test_unpublish(self):
        quiz = self.make_quiz("live")
        data = self.ok(self.post(f"quizzes/{quiz.pk}/unpublish/"))
        self.assertEqual((data["is_published"], data["status"]), (False, "draft"))
        self.ok(self.post(f"quizzes/{quiz.pk}/publish/"))
        # One student pressing Start is enough, submitted or not.
        self.attempt(self.make_user(), quiz)
        data = self.refused(self.post(f"quizzes/{quiz.pk}/unpublish/"))
        self.assertIn("stays published", data["error"])
        self.assertTrue(Quiz.objects.get(pk=quiz.pk).is_published)

    def test_workshop_is_locked_once_a_student_started(self):
        self.make_programme("expo")
        quiz = self.make_quiz("live")
        data = self.ok(self.patch(f"quizzes/{quiz.pk}/", {"workshop": "expo"}))
        self.assertEqual(data["workshop"], "expo")
        self.ok(self.patch(f"quizzes/{quiz.pk}/", {"workshop": "genai-workshop"}))
        self.attempt(self.make_user(), quiz)
        data = self.refused(self.patch(f"quizzes/{quiz.pk}/", {"workshop": "expo"}))
        self.assertIn("workshop", data["error"])
        self.assertEqual(Quiz.objects.get(pk=quiz.pk).workshop, self.workshop)
        # The rest of the quiz can still be corrected.
        self.assertEqual(self.ok(self.patch(f"quizzes/{quiz.pk}/", {"title": "Fixed"}))["title"], "Fixed")

    @unittest.expectedFailure  # BUG: the lock compares the slug sent with the stored id, so they never match.
    def test_sending_the_same_workshop_is_not_a_change(self):
        # An agent that sends the record back as it read it must not be refused for an unchanged value.
        quiz = self.make_quiz("live")
        self.attempt(self.make_user(), quiz)
        read = self.ok(self.get(f"quizzes/{quiz.pk}/"))
        data = self.ok(self.patch(f"quizzes/{quiz.pk}/", {"workshop": read["workshop"], "title": "Fixed"}))
        self.assertEqual(data["title"], "Fixed")

    def test_top_ten_shares_ranks_and_leaves_out_staff(self):
        quiz = self.make_quiz("closed")
        self.scored(self.make_user("a@example.com", "Asha"), quiz, 9, 61_010, self.now - minutes(3))
        self.scored(self.make_user("b@example.com", "Bina"), quiz, 9, 61_040, self.now - minutes(2))
        self.scored(self.make_user("c@example.com", "Chandra"), quiz, 9, 61_100)
        self.scored(self.make_user("d@example.com", "Dev"), quiz, 3, 1_000)
        self.scored(self.make_staff(), quiz, 10, 500)
        self.scored(self.bot, quiz, 10, 400)
        self.attempt(self.make_user("e@example.com", "Unfinished"), quiz)
        data = self.ok(self.get(f"quizzes/{quiz.pk}/"))
        self.assertEqual(
            [(row["rank"], row["name"], row["score"], row["out_of"], row["seconds"]) for row in data["top_ten"]],
            [(1, "Asha", 9, 10, 61.0), (1, "Bina", 9, 10, 61.0), (3, "Chandra", 9, 10, 61.1),
             (4, "Dev", 3, 10, 1.0)],
        )
        self.assertEqual((data["students_started"], data["students_submitted"]), (5, 4))
        # The same order and ranks as the public board.
        self.assertEqual([(a.rank, a.user.first_name) for a in ranked_attempts(quiz, fresh=True)],
                         [(row["rank"], row["name"]) for row in data["top_ten"]])

    def test_top_ten_is_ten(self):
        quiz = self.make_quiz("closed")
        for i in range(12):
            self.scored(self.make_user(f"s{i}@example.com", f"S{i}"), quiz, 12 - i, 1_000)
        rows = self.ok(self.get(f"quizzes/{quiz.pk}/"))["top_ten"]
        self.assertEqual([row["rank"] for row in rows], list(range(1, 11)))

    def test_top_ten_never_mixes_quizzes(self):
        expo = self.make_programme("expo")
        here = self.make_quiz("closed")
        there = self.make_quiz("closed", workshop=expo)
        self.scored(self.make_user("a@example.com", "Asha"), here, 9, 1_000)
        self.scored(self.make_user("b@example.com", "Bina"), there, 9, 1_000)
        self.assertEqual([r["name"] for r in self.ok(self.get(f"quizzes/{here.pk}/"))["top_ten"]], ["Asha"])
        self.assertEqual([r["name"] for r in self.ok(self.get(f"quizzes/{there.pk}/"))["top_ten"]], ["Bina"])

    def test_list_and_filters(self):
        expo = self.make_programme("expo")
        a = self.make_quiz("live", title="Alpha")
        b = self.make_quiz("draft", workshop=expo, title="Beta")
        rows = self.ok(self.get("quizzes/"))["results"]
        self.assertEqual({row["id"] for row in rows}, {a.pk, b.pk})
        self.assertEqual(set(rows[0]), {"id", "workshop", "title", "day", "opens_at", "is_published"})
        self.assertEqual([r["id"] for r in self.ok(self.get("quizzes/?workshop__slug=expo"))["results"]], [b.pk])
        self.assertEqual([r["id"] for r in self.ok(self.get("quizzes/?q=alph"))["results"]], [a.pk])
        self.assertEqual([r["id"] for r in self.ok(self.get("quizzes/?is_published=True"))["results"]], [a.pk])


class AddQuestionTests(AgentBase):
    def setUp(self):
        super().setUp()
        self.quiz = self.make_quiz("draft", n_questions=0)

    def test_adds_a_question_with_its_choices(self):
        data = self.ok(self.add_q(self.quiz.pk, explanation=" Because. ", points=3))
        question = Question.objects.get()
        # It returns the quiz.
        self.assertEqual((data["id"], data["title"]), (self.quiz.pk, self.quiz.title))
        self.assertEqual(data["questions"], [{"id": question.pk, "order": 1, "text": "Capital of France?"}])
        self.assertEqual((question.quiz, question.points, question.order, question.explanation),
                         (self.quiz, 3, 1, "Because."))
        self.assertEqual(list(question.choices.order_by("id").values("text", "is_correct")), GOOD_SAVED)
        read = self.ok(self.get(f"questions/{question.pk}/"))
        self.assertEqual((read["id"], read["quiz"], read["points"], read["choices"]),
                         (question.pk, self.quiz.pk, 3, GOOD_SAVED))

    def test_defaults_and_a_json_string(self):
        self.ok(self.add_q(self.quiz.pk, choices=json.dumps(GOOD)))
        question = Question.objects.get()
        self.assertEqual((question.points, question.explanation), (1, ""))
        self.assertEqual(list(question.choices.order_by("id").values("text", "is_correct")), GOOD_SAVED)

    def test_order_increments(self):
        for text in ["One?", "Two?", "Three?"]:
            self.ok(self.add_q(self.quiz.pk, text=text))
        self.assertEqual(list(Question.objects.order_by("order").values_list("order", "text")),
                         [(1, "One?"), (2, "Two?"), (3, "Three?")])
        # After the highest order in use, not after the count.
        Question.objects.filter(text="Three?").update(order=10)
        data = self.ok(self.add_q(self.quiz.pk, text="Four?"))
        self.assertEqual(Question.objects.get(text="Four?").order, 11)
        self.assertEqual([q["text"] for q in data["questions"]], ["One?", "Two?", "Three?", "Four?"])
        # Each quiz counts its own.
        other = self.make_quiz("draft", n_questions=0, title="Other")
        self.ok(self.add_q(other.pk))
        self.assertEqual(Question.objects.get(quiz=other).order, 1)

    def test_a_quiz_built_here_can_be_published(self):
        self.ok(self.add_q(self.quiz.pk))
        self.ok(self.add_q(self.quiz.pk, text="Second?"))
        self.assertIs(self.ok(self.post(f"quizzes/{self.quiz.pk}/publish/"))["is_published"], True)

    def test_bad_choices_create_nothing(self):
        for label, rows in bad_choices().items():
            response = self.add_q(self.quiz.pk, choices=rows)
            self.assertEqual(response.status_code, 400, label)
            self.assertTrue(response.json()["error"], label)
            self.assertEqual((Question.objects.count(), Choice.objects.count()), (0, 0), label)
        response = self.post(f"quizzes/{self.quiz.pk}/add_question/", {"text": "No choices?"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Question.objects.count(), 0)

    def test_bad_text_or_points_create_nothing(self):
        bad = {
            "no text": {"text": None}, "blank text": {"text": "   "}, "empty text": {"text": ""},
            "negative points": {"points": -1}, "points as words": {"points": "many"},
            "points as a list": {"points": [1]},
        }
        for label, extra in bad.items():
            response = self.add_q(self.quiz.pk, **extra)
            self.assertEqual(response.status_code, 400, label)
            self.assertTrue(response.json()["error"], label)
            self.assertEqual((Question.objects.count(), Choice.objects.count()), (0, 0), label)

    def test_zero_points_is_refused(self):
        # "points" must be at least 1; 0 is not the same as leaving it out.
        response = self.add_q(self.quiz.pk, points=0)
        self.assertEqual(response.status_code, 400, list(Question.objects.values_list("points", flat=True)))
        self.assertEqual(Question.objects.count(), 0)

    def test_points_must_be_a_whole_number(self):
        # 2.7 must not be stored silently as 2.
        response = self.add_q(self.quiz.pk, points=2.7)
        self.assertEqual(response.status_code, 400, list(Question.objects.values_list("points", flat=True)))
        self.assertEqual(Question.objects.count(), 0)

    def test_refused_once_a_student_started(self):
        quiz = self.make_quiz("live", n_questions=1)
        self.attempt(self.make_user(), quiz)
        before = (Question.objects.count(), Choice.objects.count())
        data = self.refused(self.add_q(quiz.pk))
        self.assertIn("already started", data["error"])
        self.assertEqual((Question.objects.count(), Choice.objects.count()), before)
        self.assertEqual(quiz.questions.count(), 1)
        # A staff preview attempt counts too.
        other = self.make_quiz("live", n_questions=1, title="Other")
        self.attempt(self.make_staff(), other)
        self.refused(self.add_q(other.pk))
        self.assertEqual(other.questions.count(), 1)

    def test_get_and_unknown_quiz(self):
        self.assertEqual(self.get(f"quizzes/{self.quiz.pk}/add_question/").status_code, 405)
        self.assertEqual(self.add_q(self.quiz.pk + 99).status_code, 404)
        self.assertEqual(Question.objects.count(), 0)


# --------------------------------------------------------------------------- questions


class QuestionTests(AgentBase):
    def setUp(self):
        super().setUp()
        self.quiz = self.make_quiz("upcoming", n_questions=0)

    def set_choices(self, question_id, rows):
        return self.post(f"questions/{question_id}/set_choices/", {"choices": rows})

    def test_questions_are_not_created_here(self):
        body = {"quiz": self.quiz.pk, "text": "Capital of France?", "points": 1, "order": 1}
        self.assertEqual(self.post("questions/", body).status_code, 405)
        self.assertEqual(self.post("questions/", {"text": "x", "points": 1, "order": 1}).status_code, 405)
        self.assertFalse(Question.objects.exists())

    def test_list_get_and_filter(self):
        other = self.make_quiz("draft", n_questions=1, title="Other")
        question = self.add_question(self.quiz, points=2, order=3)
        rows = self.ok(self.get(f"questions/?quiz={self.quiz.pk}"))["results"]
        self.assertEqual(rows, [{"id": question.pk, "quiz": self.quiz.pk, "order": 3, "text": "Question 3?"}])
        self.assertEqual(len(self.ok(self.get(f"questions/?quiz={other.pk}"))["results"]), 1)
        self.assertEqual(len(self.ok(self.get("questions/"))["results"]), 2)
        data = self.ok(self.get(f"questions/{question.pk}/"))
        self.assertEqual((data["id"], data["quiz"], data["points"], data["order"]),
                         (question.pk, self.quiz.pk, 2, 3))
        # Organiser access: the answer key is readable here, as it is in the admin.
        self.assertEqual([c["is_correct"] for c in data["choices"]], [True, False, False])

    def test_quiz_is_read_only(self):
        other = self.make_quiz("draft", n_questions=0, title="Other")
        question = self.add_question(self.quiz)
        for body in [{"quiz": other.pk}, {"quiz": self.quiz.pk}, {"text": "New?", "quiz": other.pk}]:
            data = self.refused(self.patch(f"questions/{question.pk}/", body))
            self.assertIn("quiz", data["error"])
        question.refresh_from_db()
        self.assertEqual((question.quiz, question.text), (self.quiz, "Question 1?"))

    def test_update(self):
        question = self.add_question(self.quiz)
        data = self.ok(self.patch(
            f"questions/{question.pk}/", {"text": "Fixed?", "explanation": "Why.", "points": 4, "order": 7}))
        self.assertEqual((data["text"], data["explanation"], data["points"], data["order"], data["quiz"]),
                         ("Fixed?", "Why.", 4, 7, self.quiz.pk))
        self.assertIn("text", self.refused(self.patch(f"questions/{question.pk}/", {"text": ""}))["fields"])
        self.assertIn("points", self.refused(self.patch(f"questions/{question.pk}/", {"points": -1}))["fields"])
        self.refused(self.patch(f"questions/{question.pk}/", {"choices": GOOD}))
        self.assertEqual(question.choices.count(), 3)

    def test_set_choices_with_a_list(self):
        question = Question.objects.create(quiz=self.quiz, text="Capital?", order=1)
        data = self.ok(self.set_choices(question.pk, GOOD))
        self.assertEqual(data["choices"], GOOD_SAVED)
        self.assertEqual(list(question.choices.order_by("id").values("text", "is_correct")), GOOD_SAVED)
        # Replaces, in the order given.
        data = self.ok(self.set_choices(question.pk, [{"text": " No ", "is_correct": False},
                                                      {"text": "Yes", "is_correct": True}]))
        self.assertEqual(data["choices"], [{"text": "No", "is_correct": False},
                                           {"text": "Yes", "is_correct": True}])
        self.assertEqual(question.choices.count(), 2)

    def test_set_choices_with_a_json_string(self):
        question = self.add_question(self.quiz)
        data = self.ok(self.set_choices(question.pk, json.dumps(GOOD)))
        self.assertEqual(data["choices"], GOOD_SAVED)

    def test_set_choices_touches_only_its_own_question(self):
        first, second = self.add_question(self.quiz, order=1), self.add_question(self.quiz, order=2)
        before = self.choice_rows(question=second)
        self.ok(self.set_choices(first.pk, GOOD))
        self.assertEqual(self.choice_rows(question=second), before)

    def test_set_choices_refusals_leave_the_choices_alone(self):
        question = self.add_question(self.quiz)
        before = self.choice_rows()
        for label, rows in bad_choices().items():
            response = self.set_choices(question.pk, rows)
            self.assertEqual(response.status_code, 400, label)
            self.assertTrue(response.json()["error"], label)
            self.assertEqual(self.choice_rows(), before, label)
        self.assertEqual(self.post(f"questions/{question.pk}/set_choices/", {}).status_code, 400)
        self.assertEqual(self.choice_rows(), before)

    def test_set_choices_is_refused_once_a_student_started(self):
        quiz = self.make_quiz("live", n_questions=0)
        question = self.add_question(quiz)
        attempt = self.attempt(self.make_user(), quiz, answers=[self.right(question)])
        choices = self.choice_rows()
        answers = list(Answer.objects.values_list("id", "attempt_id", "question_id", "choice_id"))
        data = self.refused(self.set_choices(question.pk, GOOD))
        self.assertIn("already started", data["error"])
        self.assertEqual(self.choice_rows(), choices)
        self.assertEqual(list(Answer.objects.values_list("id", "attempt_id", "question_id", "choice_id")), answers)
        self.assertEqual(Attempt.objects.get(pk=attempt.pk).answers.count(), 1)
        # A staff preview attempt locks it too: its answers point at the same rows.
        other = self.make_quiz("live", n_questions=0, title="Other")
        question = self.add_question(other)
        self.attempt(self.make_staff(), other, answers=[self.right(question)])
        self.refused(self.set_choices(question.pk, GOOD))
        self.assertEqual(Answer.objects.count(), 2)

    def test_points_are_locked_once_a_student_started(self):
        quiz = self.make_quiz("live", n_questions=0)
        question = self.add_question(quiz, points=1)
        # Free to change before anyone starts.
        self.assertEqual(self.ok(self.patch(f"questions/{question.pk}/", {"points": 2}))["points"], 2)
        self.attempt(self.make_user(), quiz)
        for change in [{"points": 5}, {"text": "New", "points": 5}]:
            data = self.refused(self.patch(f"questions/{question.pk}/", change))
            self.assertIn("can't change", data["error"])
        question.refresh_from_db()
        self.assertEqual((question.points, question.text), (2, "Question 1?"))
        # A typo can still be fixed, and an unchanged value is not a change.
        data = self.ok(self.patch(
            f"questions/{question.pk}/", {"text": "Fixed?", "explanation": "Why.", "order": 4, "points": 2}))
        self.assertEqual((data["text"], data["explanation"], data["order"], data["points"]),
                         ("Fixed?", "Why.", 4, 2))


# --------------------------------------------------------------------------- no deletes, log, students


class NoDeleteTests(AgentBase):
    def test_delete_is_never_allowed(self):
        expo = self.make_programme("expo")
        partner = Partner.objects.create(name="Acme")
        link = WorkshopPartner.objects.create(workshop=expo, partner=partner, role="Sponsor")
        quiz = self.make_quiz("live")
        question = quiz.questions.first()
        paths = ["programmes/expo/", f"partners/{partner.pk}/", f"programme_partners/{link.pk}/",
                 f"quizzes/{quiz.pk}/", f"questions/{question.pk}/", "programmes/", "quizzes/",
                 "questions/", "programmes/expo/hide/", "programmes/expo/cover/",
                 f"quizzes/{quiz.pk}/add_question/", f"questions/{question.pk}/set_choices/"]
        for path in paths:
            self.assertEqual(self.call("delete", path).status_code, 405, path)
            self.assertEqual(self.call("put", path, {}).status_code, 405, path)
        self.assertTrue(Workshop.objects.filter(slug="expo", is_active=True).exists())
        self.assertEqual((Partner.objects.count(), WorkshopPartner.objects.count()), (1, 1))
        self.assertEqual((Quiz.objects.count(), Question.objects.count(), Choice.objects.count()), (1, 2, 6))


class AdminLogTests(AgentBase):
    def entries(self, obj, flag):
        return LogEntry.objects.filter(user=self.bot, object_id=str(obj.pk), action_flag=flag,
                                       content_type__model=obj._meta.model_name)

    def test_changes_are_recorded_under_agent_bot(self):
        self.assertFalse(LogEntry.objects.exists())
        self.ok(self.new_programme(), 201)
        programme = Workshop.objects.get(slug="summit")
        self.assertEqual(self.entries(programme, ADDITION).count(), 1)
        self.ok(self.patch("programmes/summit/", {"venue": "City Hall"}))
        self.ok(self.post("programmes/summit/show/"))
        self.ok(self.send_file("programmes/summit/cover/", upload()))
        messages = [json.loads(entry.change_message) for entry in self.entries(programme, CHANGE).order_by("id")]
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[0], [{"changed": {"fields": ["Venue"]}}])
        self.assertEqual(messages[1], [{"changed": {"fields": ["show"]}}])

        quiz_id = self.ok(self.new_quiz(), 201)["id"]
        self.ok(self.add_q(quiz_id))
        quiz, question = Quiz.objects.get(), Question.objects.get()
        self.ok(self.post(f"questions/{question.pk}/set_choices/", {"choices": GOOD}))
        self.ok(self.post(f"quizzes/{quiz_id}/publish/"))
        self.ok(self.post("partners/", {"name": "Acme"}), 201)
        self.assertEqual(self.entries(quiz, ADDITION).count(), 1)
        self.assertEqual(
            [json.loads(e.change_message) for e in self.entries(quiz, CHANGE).order_by("id")],
            [[{"changed": {"fields": ["add_question"]}}], [{"changed": {"fields": ["publish"]}}]])
        self.assertEqual(self.entries(question, CHANGE).count(), 1)
        self.assertEqual(self.entries(Partner.objects.get(), ADDITION).count(), 1)
        self.assertEqual(LogEntry.objects.exclude(user=self.bot).count(), 0)
        self.assertEqual(LogEntry.objects.count(), 9)

    def test_refused_requests_and_reads_are_not_logged(self):
        self.make_programme("expo", is_active=False)
        self.get("programmes/")
        self.get("programmes/expo/")
        self.refused(self.post("programmes/expo/feature/"))
        self.refused(self.patch("programmes/expo/", {"checkin_secret": "x"}))
        self.refused(self.patch("programmes/expo/", {"activities_need_checkin": True}))
        self.refused(self.send_file("programmes/expo/cover/", upload("x.svg", b"<svg/>", "image/svg+xml")))
        quiz = self.make_quiz("draft", n_questions=0)
        self.refused(self.post(f"quizzes/{quiz.pk}/publish/"))
        self.refused(self.add_q(quiz.pk, choices=[]))
        self.assertFalse(LogEntry.objects.exists())


class NotAStudentTests(AgentBase):
    def test_agent_bot_never_shows_up_as_a_student(self):
        quiz = self.make_quiz("closed")
        self.scored(self.make_user("asha@example.com", "Asha"), quiz, 5, 30_000)
        self.scored(self.bot, quiz, 10, 1_000)
        self.assertEqual([a.user.first_name for a in ranked_attempts(quiz, fresh=True)], ["Asha"])
        pages = [reverse("quiz_leaderboard", args=[quiz.pk]),
                 reverse("workshop_leaderboard", args=[self.workshop.slug]),
                 reverse("overall_leaderboard")]
        for page in pages:
            response = self.client.get(page, follow=True)
            self.assertEqual(response.status_code, 200, page)
            self.assertContains(response, "Asha")
            self.assertNotContains(response, "agent-bot")
            self.assertNotContains(response, "Agent")
        self.login(self.make_user("viewer@example.com", "Viewer"))
        for page in pages:
            response = self.client.get(page, follow=True)
            self.assertContains(response, "Asha")
            self.assertNotContains(response, "agent-bot")
            self.assertNotContains(response, "Agent")
        data = self.ok(self.get(f"quizzes/{quiz.pk}/"))
        self.assertEqual([row["name"] for row in data["top_ten"]], ["Asha"])
        self.assertEqual((data["students_started"], data["students_submitted"]), (1, 1))

    def test_using_the_api_makes_no_student_records(self):
        self.ok(self.new_programme(), 201)
        self.ok(self.post("programmes/summit/show/"))
        quiz_id = self.ok(self.new_quiz("summit"), 201)["id"]
        self.ok(self.add_q(quiz_id))
        self.ok(self.post(f"quizzes/{quiz_id}/publish/"))
        self.assertEqual(Attempt.objects.count(), 0)
        self.assertEqual(SignupSource.objects.count(), 0)
        self.assertEqual(User.objects.filter(is_staff=False).count(), 0)
        data = self.ok(self.get("programmes/summit/"))
        self.assertEqual((data["students_signed_up_here"], data["checked_in_today"]), (0, 0))

    def test_public_pages_still_work(self):
        self.make_programme("expo")
        quiz = self.make_quiz("live")
        self.ok(self.patch("programmes/expo/", {"venue": "Hall A"}))
        for page in [reverse("home"), reverse("events"), reverse("workshops"), reverse("signup"),
                     reverse("login"), reverse("event_detail", args=["expo"]),
                     reverse("workshop_detail", args=[self.workshop.slug]),
                     reverse("quiz_detail", args=[quiz.pk])]:
            response = self.client.get(page, follow=True)
            self.assertEqual(response.status_code, 200, page)
            self.assertNotContains(response, "agent-bot")
        self.assertContains(self.client.get(reverse("event_detail", args=["expo"])), "Hall A")

    def test_a_student_session_opens_nothing_here(self):
        self.login(self.make_user())
        self.assertEqual(self.client.get(API + "quizzes/", secure=True).status_code, 401)
