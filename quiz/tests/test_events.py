"""Events: a Workshop with kind="event", its partners, the hub and the uploads."""

import shutil
import tempfile
from datetime import date, timedelta
from io import StringIO
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db.models import ProtectedError
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from ..admin import duplicate_workshop
from ..admin_site import today as dashboard_today
from ..models import (
    IMAGE_MAX_BYTES, Attempt, Partner, Quiz, QuizEntry, Workshop, WorkshopPartner,
)
from .base import KEY_MARKS, SECRET, Base, minutes, next_phone

# Uploads made by these tests go here, never into the project's media folder.
MEDIA = tempfile.mkdtemp(prefix="zenox-test-media-")
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def tearDownModule():
    shutil.rmtree(MEDIA, ignore_errors=True)


def png(name="logo.png", content=PNG):
    return SimpleUploadedFile(name, content, content_type="image/png")


@override_settings(MEDIA_ROOT=MEDIA)
class EventBase(Base):
    def make_event(self, slug="expo", days_from_now=0, **kw):
        kw.setdefault("name", slug.replace("-", " ").title())
        kw.setdefault("starts_on", timezone.localdate() + timedelta(days=days_from_now))
        return Workshop.objects.create(slug=slug, kind=Workshop.EVENT, **kw)

    def add_partner(self, event, name="Acme", role="Sponsor", order=0, **kw):
        partner = Partner.objects.create(name=name, **kw)
        WorkshopPartner.objects.create(workshop=event, partner=partner, role=role, order=order)
        return partner


# --------------------------------------------------------------------------- model


class EventModelTests(EventBase):
    def test_a_workshop_from_before_the_migration_is_a_plain_workshop(self):
        # Created by migration 0003, three migrations before the event fields existed.
        self.assertEqual(self.workshop.kind, "workshop")
        self.assertFalse(self.workshop.is_event)
        self.assertFalse(self.workshop.is_featured)
        self.assertIsNone(self.workshop.ends_on)
        self.assertEqual(
            (self.workshop.venue, self.workshop.website, self.workshop.partnership), ("", "", "")
        )
        self.assertFalse(self.workshop.cover)
        self.assertEqual(Workshop.objects.create(name="New", slug="new").kind, "workshop")

    def test_models_and_migrations_agree(self):
        out = StringIO()
        call_command("makemigrations", "--check", "--dry-run", stdout=out)  # raises if not

    def test_only_one_is_featured(self):
        a = self.make_event("a", is_featured=True)
        b = self.make_event("b")
        b.is_featured = True
        b.save()
        self.workshop.refresh_from_db()
        a.refresh_from_db()
        self.assertFalse(a.is_featured)
        self.assertTrue(Workshop.objects.get(pk=b.pk).is_featured)
        self.workshop.is_featured = True
        self.workshop.save()
        self.assertEqual(
            list(Workshop.objects.filter(is_featured=True).values_list("slug", flat=True)),
            ["genai-workshop"],
        )
        # Saving one that is not featured leaves the featured one alone.
        a.name = "Renamed"
        a.save()
        self.assertTrue(Workshop.objects.get(pk=self.workshop.pk).is_featured)

    def test_last_day_cannot_be_before_the_first(self):
        event = self.make_event("x", starts_on=date(2026, 12, 26), ends_on=date(2026, 12, 25))
        with self.assertRaises(ValidationError) as caught:
            event.full_clean()
        self.assertIn("ends_on", caught.exception.message_dict)
        event.ends_on = date(2026, 12, 26)
        event.full_clean()

    def test_date_label_and_multi_day(self):
        cases = [
            (date(2026, 12, 26), None, "Sat 26 Dec 2026", False),
            (date(2026, 12, 26), date(2026, 12, 26), "Sat 26 Dec 2026", False),
            (date(2026, 12, 26), date(2026, 12, 28), "26 to 28 Dec 2026", True),
            (date(2026, 11, 30), date(2026, 12, 2), "30 Nov to 2 Dec 2026", True),
            (date(2026, 12, 31), date(2027, 1, 1), "31 Dec 2026 to 1 Jan 2027", True),
        ]
        for first, last, label, multi in cases:
            event = Workshop(kind="event", starts_on=first, ends_on=last)
            self.assertEqual(event.date_label, label)
            self.assertEqual(event.is_multi_day, multi)
        self.assertEqual(Workshop(starts_on=date(2026, 12, 26)).day_date(3), date(2026, 12, 28))

    def test_phase_follows_the_calendar(self):
        today = timezone.localdate()
        day = timedelta(days=1)
        self.assertEqual(Workshop(starts_on=today + day).phase, "upcoming")
        self.assertEqual(Workshop(starts_on=today).phase, "today")
        self.assertEqual(Workshop(starts_on=today - day).phase, "finished")
        self.assertEqual(Workshop(starts_on=today - 2 * day, ends_on=today).phase, "today")
        self.assertEqual(Workshop(starts_on=today - 2 * day, ends_on=today - day).phase, "finished")

    def test_absolute_url_follows_the_kind(self):
        self.assertEqual(self.workshop.get_absolute_url(), "/w/genai-workshop/")
        self.assertEqual(self.make_event("expo").get_absolute_url(), "/events/expo/")

    def test_partner_links_are_unique_ordered_and_protect_the_partner(self):
        event = self.make_event()
        late = self.add_partner(event, "Late", order=5)
        self.add_partner(event, "Early", order=1)
        self.assertEqual([str(link.partner) for link in event.partner_links.all()], ["Early", "Late"])
        with self.assertRaises(ValidationError):
            WorkshopPartner(workshop=event, partner=late).full_clean()
        with self.assertRaises(ProtectedError):
            late.delete()
        event.delete()  # the event takes its links with it, the partners stay
        self.assertEqual(Partner.objects.count(), 2)
        late.delete()


# --------------------------------------------------------------------------- uploads


class UploadTests(EventBase):
    def errors(self, upload):
        partner = Partner(name="P", logo=upload)
        try:
            partner.full_clean()
        except ValidationError as error:
            return error.message_dict.get("logo", [])
        return []

    def test_good_pictures_pass(self):
        for name, content in [
            ("a.png", PNG),
            ("a.JPG", b"\xff\xd8\xff\xe0" + b"\x00" * 20),
            ("a.jpeg", b"\xff\xd8\xff\xe1" + b"\x00" * 20),
            ("a.webp", b"RIFF\x24\x00\x00\x00WEBPVP8 "),
        ]:
            self.assertEqual(self.errors(png(name, content)), [], name)

    def test_bad_extension_is_refused(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        for name, content in [("logo.svg", svg), ("logo.html", PNG), ("logo.gif", b"GIF89a"), ("logo", PNG)]:
            self.assertTrue(self.errors(png(name, content)), name)

    def test_a_file_that_is_not_a_picture_is_refused_whatever_its_name(self):
        self.assertIn("not a PNG", self.errors(png("page.png", b"<html><script>x</script></html>"))[0])

    def test_too_large_is_refused(self):
        self.assertEqual(self.errors(png(content=PNG + b"\x00" * (IMAGE_MAX_BYTES - len(PNG)))), [])
        errors = self.errors(png(content=PNG + b"\x00" * IMAGE_MAX_BYTES))
        self.assertIn("2 MB", errors[0])

    def test_a_stored_picture_is_not_checked_again(self):
        partner = Partner.objects.create(name="P", logo=png())
        Path(partner.logo.path).unlink()  # e.g. the media volume was lost
        partner = Partner.objects.get(pk=partner.pk)
        partner.description = "Edited"
        partner.full_clean()
        partner.save()

    def test_cover_uses_the_same_checks(self):
        event = self.make_event(cover=png("cover.svg", b"<svg/>"))
        with self.assertRaises(ValidationError) as caught:
            event.full_clean()
        self.assertIn("cover", caught.exception.message_dict)


class MediaServingTests(EventBase):
    def test_an_uploaded_picture_is_served(self):
        partner = Partner.objects.create(name="P", logo=png())
        self.assertTrue(partner.logo.url.startswith("/media/partners/"))
        self.assertTrue(partner.logo.path.startswith(MEDIA))
        resp = self.client.get(partner.logo.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "image/png")
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(b"".join(resp.streaming_content), PNG)

    def test_missing_files_folders_and_traversal_are_404(self):
        outside = Path(MEDIA).parent / "zenox-test-secret.env"
        outside.write_text("SECRET=1")
        self.addCleanup(outside.unlink)
        Path(MEDIA, "partners").mkdir(exist_ok=True)
        for path in [
            "/media/",
            "/media/partners/",
            "/media/nope.png",
            "/media/../zenox-test-secret.env",
            "/media/../.env",
            "/media/partners/../../zenox-test-secret.env",
            "/media/%2e%2e/zenox-test-secret.env",
            "/media/..%2fzenox-test-secret.env",
            "/media/..\\zenox-test-secret.env",
            "/media//etc/passwd",
            "/media/%00",
        ]:
            with self.assertLogs("django.request", "WARNING"):
                resp = self.client.get(path)
            self.assertEqual(resp.status_code, 404, path)


# --------------------------------------------------------------------------- pages


class EventPageTests(EventBase):
    def test_kinds_redirect_to_their_own_address(self):
        event = self.make_event("expo")
        self.assertRedirects(
            self.client.get("/w/expo/"), "/events/expo/", fetch_redirect_response=False
        )
        self.assertRedirects(
            self.client.get("/events/genai-workshop/"), "/w/genai-workshop/",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.client.get("/events/expo/").status_code, 200)
        self.assertEqual(self.client.get("/w/genai-workshop/").status_code, 200)
        self.assertEqual(self.client.get("/events/nope/").status_code, 404)
        # The leaderboard address is the same for both kinds.
        self.assertEqual(
            self.client.get(reverse("workshop_leaderboard", args=[event.slug])).status_code, 200
        )

    def test_inactive_event_is_hidden_from_students(self):
        self.make_event("expo", is_active=False)
        for user in [None, self.make_user()]:
            if user:
                self.login(user)
            with self.assertLogs("django.request", "WARNING"):
                self.assertEqual(self.client.get("/events/expo/").status_code, 404)
                self.assertEqual(self.client.get("/w/expo/").status_code, 404)
        self.login(self.make_staff())
        self.assertEqual(self.client.get("/events/expo/").status_code, 200)

    def test_event_page_shows_its_details_and_partners(self):
        event = self.make_event(
            "expo",
            name="Student Expo",
            starts_on=date(2026, 12, 26),
            venue="Safal Banquet, Pokhara",
            website="https://expo.example.org/",
            partnership="We are a learning sponsor.\n\nSecond <b>paragraph</b>.",
            cover=png("cover.png"),
        )
        self.add_partner(
            event, "Acme Cloud", "Organiser", 1, url="https://acme.example.org/",
            description="Runs the day.\n<script>alert(1)</script>", logo=png(),
        )
        self.add_partner(event, "No Logo Org", "Community partner", 2)
        other = self.make_event("other")
        self.add_partner(other, "Elsewhere", "Sponsor")
        # event, its quizzes, the active list, partners (one query), current workshop (two)
        with self.assertNumQueries(7):
            resp = self.client.get("/events/expo/")
        self.assertTemplateUsed(resp, "quiz/home.html")
        self.assertEqual(
            [(link.partner.name, link.role) for link in resp.context["partners"]],
            [("Acme Cloud", "Organiser"), ("No Logo Org", "Community partner")],
        )
        html = resp.content.decode()
        for text in [
            "Student Expo", "Sat 26 Dec 2026", "Safal Banquet, Pokhara", "Official event site",
            "Partners", "Acme Cloud", "Organiser", "Runs the day.", "No Logo Org",
            "Community partner", "About our partnership", "We are a learning sponsor.",
            'href="https://acme.example.org/"',
        ]:
            self.assertIn(text, html)
        self.assertIn(
            '<a class="accent inline-link" href="https://expo.example.org/" target="_blank" '
            'rel="noopener">',
            html,
        )
        self.assertIn(f'src="{event.cover.url}"', html)
        self.assertIn('alt="Acme Cloud"', html)
        # Plain text only: markup typed into the admin is shown, never run.
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("Second &lt;b&gt;paragraph&lt;/b&gt;.", html)
        self.assertNotIn("Elsewhere", html)
        self.assertNotIn("@example.com", html)

    def test_workshop_page_has_no_event_sections(self):
        self.add_partner(self.workshop, "Acme")
        self.workshop.partnership = "Hidden text"
        self.workshop.venue = "Hidden venue"
        self.workshop.save()
        self.make_quiz("upcoming")
        resp = self.client.get("/w/genai-workshop/")
        self.assertEqual(resp.context["partners"], [])
        self.assertContains(resp, "Schedule")
        for text in ["About our partnership", "Hidden text", "Hidden venue", "Acme", "Activities"]:
            self.assertNotContains(resp, text)

    def test_single_day_event_has_activities_without_a_day_heading(self):
        event = self.make_event("expo")
        self.make_quiz("upcoming", workshop=event, title="Stall quiz")
        resp = self.client.get("/events/expo/")
        self.assertContains(resp, "Activities")
        self.assertNotContains(resp, ">Schedule<")
        self.assertContains(resp, "Stall quiz")
        self.assertEqual([d["show_label"] for d in resp.context["days"]], [False])
        self.assertNotContains(resp, '<div class="day">Day 1')
        self.assertContains(resp, f'Today, {timezone.localdate():%a} {timezone.localdate().day}')

    def test_multi_day_event_shows_each_days_date(self):
        event = self.make_event(
            "summit", starts_on=date(2031, 3, 30), ends_on=date(2031, 4, 1)
        )
        opens = self.now + timedelta(days=2000)
        self.make_quiz("upcoming", workshop=event, day=1, title="One", opens_at=opens)
        self.make_quiz("upcoming", workshop=event, day=3, title="Three", opens_at=opens)
        resp = self.client.get("/events/summit/")
        self.assertEqual(
            [(d["label"], d["date"], d["show_label"]) for d in resp.context["days"]],
            [("Day 1", date(2031, 3, 30), True), ("Day 3", date(2031, 4, 1), True)],
        )
        html = " ".join(resp.content.decode().split())
        self.assertIn('<div class="day">Day 1<small>Sun 30 Mar</small></div>', html)
        self.assertIn('<div class="day">Day 3<small>Tue 1 Apr</small></div>', html)
        self.assertIn("30 Mar to 1 Apr 2031", html)

    def test_workshop_days_keep_the_date_of_their_first_quiz(self):
        self.make_quiz("upcoming", day=2, opens_at=self.now + timedelta(days=3))
        resp = self.client.get("/w/genai-workshop/")
        (day,) = resp.context["days"]
        self.assertEqual((day["label"], day["date"], day["show_label"]), ("Day 2", None, True))
        when = timezone.localtime(self.now + timedelta(days=3))
        self.assertContains(resp, f'<div class="day">Day 2<small>{when:%a} {when.day} {when:%b}</small></div>')

    def test_quiz_in_an_event_keeps_the_entry_and_answer_key_rules(self):
        event = self.make_event("expo")
        quiz = self.make_quiz(
            "live", workshop=event, entry_opens_at=self.now - minutes(60), entry_minutes=10
        )
        question = quiz.questions.first()
        late, entered = self.make_user("late@example.com", "Late"), self.make_user("in@example.com", "Inside")
        QuizEntry.objects.create(user=entered, quiz=quiz)

        # Rule 8: entry is over, so the student who did not enter cannot start.
        self.login(late)
        self.assertContains(self.client.get("/events/expo/"), "Entry over")
        self.client.post(self.url("quiz_start", quiz))
        self.assertFalse(Attempt.objects.filter(user=late).exists())

        # The student who entered takes it; rule 1: no answer key while it is live.
        self.login(entered)
        self.assertRedirects(
            self.client.post(self.url("quiz_start", quiz)), self.url("quiz_take", quiz)
        )
        take = self.client.get(self.url("quiz_take", quiz))
        saved = self.save(quiz, question.pk, self.right(question).pk)
        self.assertEqual(saved.json(), {"ok": True})
        self.submit(quiz)
        pages = [
            take,
            self.client.get(self.url("quiz_review", quiz)),
            self.client.get(self.url("quiz_leaderboard", quiz)),
            self.client.get(self.url("quiz_detail", quiz)),
            self.client.get("/events/expo/"),
            self.client.get(reverse("workshop_leaderboard", args=["expo"])),
        ]
        for page in pages:
            self.assertEqual(page.status_code, 200)
            for mark in [SECRET, *KEY_MARKS, "@example.com"]:
                self.assertNotContains(page, mark)
        self.assertContains(pages[1], "1")  # their own score is there
        # Rule 6: the standings are the event's own.
        self.scored(self.make_user("w@example.com", "Workshopper"), self.make_quiz("live"), 9, 1000)
        board = self.client.get(reverse("workshop_leaderboard", args=["expo"]))
        self.assertEqual([row["name"] for row in board.context["rows"]], ["Inside"])
        self.assertContains(board, "Event leaderboard")
        # The quiz pages link back to the event's own address.
        self.assertContains(pages[3], 'href="/events/expo/"')


class EventsListTests(EventBase):
    def test_empty_state_links_to_the_workshops(self):
        resp = self.client.get(reverse("events"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "quiz/events.html")
        self.assertEqual(resp.context["events"], [])
        self.assertContains(resp, "No events are listed yet")
        self.assertContains(resp, f'href="{reverse("workshops")}"')

    def test_order_is_today_then_upcoming_then_finished(self):
        self.make_event("far", 30)
        self.make_event("long-ago", -30)
        self.make_event("soon", 2)
        self.make_event("today", 0)
        self.make_event("yesterday", -1)
        self.make_event("running", -1, ends_on=timezone.localdate() + timedelta(days=1))
        self.make_event("hidden", 1, is_active=False)
        Workshop.objects.create(name="A workshop", slug="a-workshop")
        resp = self.client.get(reverse("events"))
        self.assertEqual(
            [c["workshop"].slug for c in resp.context["events"]],
            ["running", "today", "soon", "far", "yesterday", "long-ago"],
        )
        self.assertEqual(
            set(resp.context["events"][0]), {"workshop", "status", "n_quizzes", "next_quiz"}
        )
        self.assertNotContains(resp, "A workshop")
        self.assertNotContains(resp, "Hidden")
        self.assertContains(resp, 'href="/events/today/"')

    def test_cards_carry_the_quiz_status_and_cover(self):
        event = self.make_event("expo", venue="Main hall", cover=png("c.png"))
        plain = self.make_event("plain", 3)
        live = self.make_quiz("live", workshop=event, title="Stall quiz")
        self.make_quiz("upcoming", workshop=event)
        cards = {c["workshop"].slug: c for c in self.client.get(reverse("events")).context["events"]}
        self.assertEqual(
            (cards["expo"]["status"], cards["expo"]["n_quizzes"], cards["expo"]["next_quiz"]),
            ("live", 2, live),
        )
        self.assertEqual((cards["plain"]["status"], cards["plain"]["next_quiz"]), ("empty", None))
        resp = self.client.get(reverse("events"))
        self.assertContains(resp, f'src="{event.cover.url}"')
        self.assertContains(resp, "Main hall")
        self.assertContains(resp, "Live now")
        self.assertContains(resp, plain.date_label)
        self.assertContains(resp, "zenox-mark.webp")  # the placeholder of the one without a cover

    def test_a_fixed_number_of_queries(self):
        for i in range(6):
            self.make_quiz("upcoming", workshop=self.make_event(f"e{i}", i))
        with self.assertNumQueries(3):  # active list, quizzes, current workshop
            self.client.get(reverse("events"))

    def test_workshops_list_has_workshops_only(self):
        self.make_event("expo", name="The Expo")
        Workshop.objects.create(name="Second", slug="second")
        Workshop.objects.create(name="Hidden one", slug="hidden", is_active=False)
        resp = self.client.get(reverse("workshops"))
        self.assertTemplateUsed(resp, "quiz/workshop_list.html")
        self.assertEqual(
            sorted(c["workshop"].slug for c in resp.context["workshops"]),
            ["genai-workshop", "second"],
        )
        self.assertContains(resp, 'href="/w/second/"')
        self.assertNotContains(resp, "The Expo")
        self.assertNotContains(resp, "Hidden one")
        Workshop.objects.filter(kind="workshop").update(is_active=False)
        resp = self.client.get(reverse("workshops"))
        self.assertContains(resp, "No workshops are open yet")
        self.assertContains(resp, f'href="{reverse("events")}"')


class HubTests(EventBase):
    def test_one_active_workshop_keeps_its_page_as_home(self):
        self.make_event("hidden-event", is_active=False, is_featured=True)
        quiz = self.make_quiz("live")
        resp = self.client.get(reverse("home"))
        self.assertTemplateUsed(resp, "quiz/home.html")
        self.assertTemplateNotUsed(resp, "quiz/workshops.html")
        self.assertEqual(resp.context["workshop"], self.workshop)
        self.assertEqual(resp.context["featured"], quiz)
        self.assertFalse(resp.context["multiple_workshops"])
        self.assertEqual(resp.context["partners"], [])
        self.assertNotContains(resp, "All workshops")

    def test_no_active_programme_keeps_the_empty_page(self):
        Workshop.objects.update(is_active=False)
        resp = self.client.get(reverse("home"))
        self.assertTemplateUsed(resp, "quiz/home.html")
        self.assertIsNone(resp.context["workshop"])

    def test_one_active_event_alone_gets_the_hub(self):
        Workshop.objects.update(is_active=False)
        self.make_event("expo", name="The Expo")
        resp = self.client.get(reverse("home"))
        self.assertTemplateUsed(resp, "quiz/workshops.html")
        self.assertEqual([c["workshop"].slug for c in resp.context["events"]], ["expo"])
        self.assertEqual(resp.context["workshops"], [])
        self.assertIsNone(resp.context["featured_programme"])
        self.assertContains(resp, 'href="/events/expo/"')
        self.assertNotContains(resp, "No workshops are open yet")

    def test_hub_separates_events_from_workshops_and_shows_the_featured_one(self):
        event = self.make_event(
            "expo", 2, name="The Expo", venue="Main hall", is_featured=True, cover=png("c.png")
        )
        self.make_event("fair", 5, name="Job Fair")
        second = Workshop.objects.create(name="Second", slug="second")
        soon = self.make_quiz("upcoming", workshop=event, title="Stall quiz")
        live = self.make_quiz("live", workshop=second, title="Live in second")
        resp = self.client.get(reverse("home"))
        self.assertTemplateUsed(resp, "quiz/workshops.html")
        ctx = resp.context
        self.assertEqual([c["workshop"].slug for c in ctx["events"]], ["expo", "fair"])
        self.assertEqual([c["workshop"].slug for c in ctx["workshops"]], ["second", "genai-workshop"])
        self.assertEqual(
            ctx["featured_programme"], {"workshop": event, "status": "upcoming", "next_quiz": soon}
        )
        self.assertEqual([i["quiz"] for i in ctx["live_quizzes"]], [live])
        html = resp.content.decode()
        self.assertIn("Featured event", html)
        self.assertIn(f"{event.date_label}, Main hall", html)
        self.assertIn(f'src="{event.cover.url}"', html)
        self.assertIn("Stall quiz", html)
        self.assertIn("See the event", html)
        # Live quizzes first (the one thing to act on), then the featured panel,
        # then the other events, then workshops.
        marks = ["feature-title-", "featured-programme-title", "events-title", "workshops-title"]
        positions = [html.index(mark) for mark in marks]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("@example.com", html)
        # The featured event has its own panel, so it is not repeated as a card.
        self.assertIn('href="/events/fair/"', html)
        self.assertEqual(html.count('href="/events/expo/"'), 1)
        # A quiet card: the navy cut-corner panel is kept for quizzes.
        self.assertIn('<section class="featured-programme has-cover"', html)

    def test_an_event_without_quizzes_says_so_quietly(self):
        self.make_event("expo")
        resp = self.client.get("/events/expo/")
        # The navy panel is kept for a quiz to act on; an empty event gets one quiet line.
        self.assertNotContains(resp, 'class="feature"')
        self.assertContains(resp, "No activities are published yet")
        self.assertNotContains(resp, "Event leaderboard</a>")

    def test_a_featured_workshop_is_shown_without_a_venue(self):
        self.make_event("expo")
        self.workshop.is_featured = True
        self.workshop.venue = "Not shown for a workshop"
        self.workshop.save()
        resp = self.client.get(reverse("home"))
        self.assertEqual(resp.context["featured_programme"]["workshop"], self.workshop)
        self.assertEqual(resp.context["featured_programme"]["status"], "empty")
        self.assertContains(resp, "Featured workshop")
        self.assertContains(resp, 'href="/w/genai-workshop/"')
        self.assertNotContains(resp, "Not shown for a workshop")

    def test_an_inactive_featured_programme_is_not_shown(self):
        self.make_event("expo")
        self.make_event("hidden", is_active=False, is_featured=True, name="Secret Summit")
        resp = self.client.get(reverse("home"))
        self.assertIsNone(resp.context["featured_programme"])
        self.assertNotContains(resp, "Secret Summit")

    def test_hub_queries_do_not_grow_with_the_number_of_events(self):
        self.make_quiz("upcoming", workshop=self.make_event("first"))
        with self.assertNumQueries(3):  # active list, quizzes, current workshop
            self.client.get(reverse("home"))
        for i in range(5):
            self.make_quiz("upcoming", workshop=self.make_event(f"e{i}", i))
        with self.assertNumQueries(3):
            self.client.get(reverse("home"))

    def test_navbar_links_and_the_current_page(self):
        event = self.make_event("expo")
        quiz = self.make_quiz("live", workshop=event)
        current = {
            reverse("home"): "Home",
            reverse("events"): "Events",
            "/events/expo/": "Events",
            reverse("workshops"): "Workshops",
            "/w/genai-workshop/": "Workshops",
            reverse("overall_leaderboard"): "Leaderboard",
            reverse("quiz_detail", args=[quiz.pk]): None,
        }
        for path, label in current.items():
            html = self.client.get(path).content.decode()
            nav = html[html.index('<ul class="links">'):html.index("</ul>", html.index('<ul class="links">'))]
            for name, href in [("Home", "/"), ("Events", "/events/"), ("Workshops", "/workshops/")]:
                marked = f'<a href="{href}" aria-current="page">{name}</a>'
                plain = f'<a href="{href}">{name}</a>'
                self.assertIn(marked if name == label else plain, nav, path)
            self.assertEqual(nav.count('aria-current="page"'), 1 if label else 0, path)
            self.assertIn(">Leaderboard</a>", nav)
            self.assertNotIn(">Admin</a>", nav)
        # On an event's pages the leaderboard link is the event's own board.
        html = self.client.get("/events/expo/").content.decode()
        self.assertIn(f'<a href="{reverse("workshop_leaderboard", args=["expo"])}">Leaderboard</a>', html)
        self.login(self.make_staff())
        self.assertContains(self.client.get(reverse("events")), ">Admin</a>")


# --------------------------------------------------------------------------- admin


class EventAdminTests(EventBase):
    def setUp(self):
        super().setUp()
        self.staff = self.make_staff()
        self.login(self.staff)

    def form(self, **fields):
        data = {
            "name": "Student Expo",
            "slug": "student-expo",
            "kind": "event",
            "description": "",
            "starts_on": "2026-12-26",
            "is_active": "on",
            "ends_on": "",
            "venue": "Main hall",
            "website": "https://expo.example.org/",
            "partnership": "We sponsor it.",
            "partner_links-TOTAL_FORMS": "0",
            "partner_links-INITIAL_FORMS": "0",
            "partner_links-MIN_NUM_FORMS": "0",
            "partner_links-MAX_NUM_FORMS": "1000",
            "quizzes-TOTAL_FORMS": "0",
            "quizzes-INITIAL_FORMS": "0",
            "quizzes-MIN_NUM_FORMS": "0",
            "quizzes-MAX_NUM_FORMS": "1000",
        }
        data.update(fields)
        return data

    def test_pages_load_for_a_superuser(self):
        event = self.make_event("expo", is_featured=True, cover=png("c.png"))
        partner = self.add_partner(event, "Acme", logo=png())
        Partner.objects.create(name="Unattached")
        pages = [
            reverse("admin:quiz_workshop_add"),
            reverse("admin:quiz_workshop_change", args=[event.pk]),
            reverse("admin:quiz_workshop_change", args=[self.workshop.pk]),
            reverse("admin:quiz_workshop_changelist"),
            reverse("admin:quiz_workshop_changelist") + "?kind__exact=event",
            reverse("admin:quiz_workshop_changelist") + "?kind__exact=workshop",
            reverse("admin:quiz_partner_changelist"),
            reverse("admin:quiz_partner_changelist") + "?q=acm",
            reverse("admin:quiz_partner_add"),
            reverse("admin:quiz_partner_change", args=[partner.pk]),
            reverse("admin:quiz_workshop_feature_detail", args=[self.workshop.pk]),
            reverse("admin:index"),
        ]
        for page in pages:
            self.assertEqual(self.client.get(page).status_code, 200, page)
        change = self.client.get(reverse("admin:quiz_workshop_change", args=[event.pk]))
        for text in ["Event details", "partner_links-TOTAL_FORMS", "About our partnership",
                     "Featured on the home page", "Feature on home page"]:
            self.assertContains(change, text)
        partners = self.client.get(reverse("admin:quiz_partner_changelist"))
        self.assertContains(partners, partner.logo.url)
        self.assertContains(partners, "Expo")
        self.assertContains(partners, "Not attached to an event yet")
        events_only = self.client.get(reverse("admin:quiz_workshop_changelist") + "?kind__exact=event")
        self.assertEqual([w.slug for w in events_only.context["cl"].result_list], ["expo"])
        self.assertContains(events_only, "Featured")

    def test_partner_autocomplete_finds_partners(self):
        Partner.objects.create(name="Acme Cloud")
        Partner.objects.create(name="Other")
        resp = self.client.get(
            reverse("admin:autocomplete"),
            {"app_label": "quiz", "model_name": "workshoppartner", "field_name": "partner", "term": "acm"},
        )
        self.assertEqual([r["text"] for r in resp.json()["results"]], ["Acme Cloud"])

    def test_sidebar_and_dashboard_tell_events_from_workshops(self):
        event = self.make_event("expo", name="The Expo", venue="Main hall")
        resp = self.client.get(reverse("admin:index"))
        html = resp.content.decode()
        base = reverse("admin:quiz_workshop_changelist")
        self.assertIn(f"{base}?kind__exact=event", html)
        self.assertIn(f"{base}?kind__exact=workshop", html)
        self.assertIn(reverse("admin:quiz_partner_changelist"), html)
        rows = {w.slug: w.is_event for w in dashboard_today()["workshops"]}
        self.assertEqual(rows, {"expo": True, "genai-workshop": False})
        self.assertContains(resp, "Edit event")
        self.assertContains(resp, "Edit workshop")
        self.assertContains(resp, f"{event.date_label} · Main hall")

        def active(path):
            groups = self.client.get(path).context["sidebar_navigation"]
            return {i["title"]: i["active"] for g in groups for i in g["items"] if i["title"] in ("Events", "Workshops")}

        self.assertEqual(active(f"{base}?kind__exact=event"), {"Events": True, "Workshops": False})
        self.assertEqual(active(base), {"Events": False, "Workshops": True})
        self.assertEqual(
            active(reverse("admin:quiz_workshop_change", args=[event.pk])),
            {"Events": True, "Workshops": False},
        )
        self.assertEqual(
            active(reverse("admin:quiz_workshop_change", args=[self.workshop.pk])),
            {"Events": False, "Workshops": True},
        )
        self.assertEqual(active(reverse("admin:index")), {"Events": False, "Workshops": False})

    def test_add_an_event_with_a_cover_and_a_partner(self):
        partner = Partner.objects.create(name="Acme")
        resp = self.client.post(
            reverse("admin:quiz_workshop_add"),
            self.form(
                cover=png("cover.png"),
                is_featured="on",
                **{
                    "partner_links-TOTAL_FORMS": "1",
                    "partner_links-0-partner": str(partner.pk),
                    "partner_links-0-role": "Organiser",
                    "partner_links-0-order": "1",
                },
            ),
        )
        self.assertEqual(resp.status_code, 302, getattr(resp, "context", None) and resp.context["errors"])
        event = Workshop.objects.get(slug="student-expo")
        self.assertTrue(event.is_event)
        self.assertTrue(event.is_featured)
        self.assertTrue(event.cover.name.startswith("covers/"))
        self.assertTrue(Path(event.cover.path).is_file())
        self.assertTrue(event.cover.path.startswith(MEDIA))
        self.assertEqual(
            list(event.partner_links.values_list("partner__name", "role", "order")),
            [("Acme", "Organiser", 1)],
        )
        # Changing it: same partner twice is a form error, not a crash.
        link = event.partner_links.get()
        resp = self.client.post(
            reverse("admin:quiz_workshop_change", args=[event.pk]),
            self.form(
                **{
                    "partner_links-TOTAL_FORMS": "2",
                    "partner_links-INITIAL_FORMS": "1",
                    "partner_links-0-id": str(link.pk),
                    "partner_links-0-workshop": str(event.pk),
                    "partner_links-0-partner": str(partner.pk),
                    "partner_links-0-role": "Organiser",
                    "partner_links-0-order": "1",
                    "partner_links-1-workshop": str(event.pk),
                    "partner_links-1-partner": str(partner.pk),
                    "partner_links-1-role": "Sponsor",
                    "partner_links-1-order": "2",
                },
            ),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(event.partner_links.count(), 1)

    def test_bad_uploads_are_form_errors_not_crashes(self):
        cases = [
            ("cover.svg", b"<svg/>", "Upload a PNG, JPG or WebP picture."),
            ("cover.png", PNG + b"\x00" * IMAGE_MAX_BYTES, "The limit is 2 MB."),
            ("cover.png", b"not a picture at all", "not a PNG, JPG or WebP picture"),
        ]
        stored = sorted(Path(MEDIA).rglob("*"))
        for name, content, message in cases:
            resp = self.client.post(
                reverse("admin:quiz_workshop_add"), self.form(cover=png(name, content))
            )
            self.assertEqual(resp.status_code, 200, name)
            self.assertContains(resp, message)
            self.assertIn("cover", resp.context["adminform"].form.errors)
            resp = self.client.post(
                reverse("admin:quiz_partner_add"),
                {"name": "Acme", "url": "", "description": "", "logo": png(name, content)},
            )
            self.assertEqual(resp.status_code, 200, name)
            self.assertContains(resp, message)
        self.assertFalse(Workshop.objects.filter(slug="student-expo").exists())
        self.assertFalse(Partner.objects.exists())
        self.assertEqual(sorted(Path(MEDIA).rglob("*")), stored)  # nothing was kept

    def test_last_day_before_first_day_is_a_form_error(self):
        resp = self.client.post(reverse("admin:quiz_workshop_add"), self.form(ends_on="2026-12-20"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "The last day cannot be before the first day.")

    def test_partner_can_be_added_with_a_logo_and_not_deleted_while_in_use(self):
        resp = self.client.post(
            reverse("admin:quiz_partner_add"),
            {"name": "Acme", "url": "https://acme.example.org/", "description": "Cloud.", "logo": png()},
        )
        self.assertEqual(resp.status_code, 302)
        partner = Partner.objects.get()
        self.assertTrue(partner.logo.name.startswith("partners/"))
        WorkshopPartner.objects.create(workshop=self.make_event(), partner=partner)
        resp = self.client.post(
            reverse("admin:quiz_partner_delete", args=[partner.pk]), {"post": "yes"}
        )
        self.assertEqual(resp.status_code, 200)  # the "cannot delete" page, not a crash
        self.assertTrue(Partner.objects.exists())

    def test_feature_link_asks_first_and_only_the_post_features(self):
        old = self.make_event("old", name="Old Featured", is_featured=True)
        event = self.make_event("expo")
        url = reverse("admin:quiz_workshop_feature_detail", args=[event.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Old Featured")
        self.assertEqual(
            list(Workshop.objects.filter(is_featured=True).values_list("slug", flat=True)), ["old"]
        )
        resp = self.client.post(url)
        self.assertRedirects(
            resp, reverse("admin:quiz_workshop_change", args=[event.pk]), fetch_redirect_response=False
        )
        self.assertEqual(
            list(Workshop.objects.filter(is_featured=True).values_list("slug", flat=True)), ["expo"]
        )
        old.refresh_from_db()
        self.assertFalse(old.is_featured)

    def test_feature_list_action_features_exactly_one(self):
        event = self.make_event("expo")
        self.workshop.is_featured = True
        self.workshop.save()
        url = reverse("admin:quiz_workshop_changelist")
        self.client.post(url, {"action": "feature", "_selected_action": [event.pk, self.workshop.pk]})
        self.assertEqual(
            list(Workshop.objects.filter(is_featured=True).values_list("slug", flat=True)),
            ["genai-workshop"],
        )
        self.client.post(url, {"action": "feature", "_selected_action": [event.pk]})
        self.assertEqual(
            list(Workshop.objects.filter(is_featured=True).values_list("slug", flat=True)), ["expo"]
        )

    def test_students_and_anonymous_are_refused(self):
        event = self.make_event("expo")
        partner = self.add_partner(event)
        urls = [
            reverse("admin:quiz_workshop_add"),
            reverse("admin:quiz_workshop_change", args=[event.pk]),
            reverse("admin:quiz_workshop_feature_detail", args=[event.pk]),
            reverse("admin:quiz_partner_changelist"),
            reverse("admin:quiz_partner_add"),
            reverse("admin:quiz_partner_change", args=[partner.pk]),
        ]
        self.client.logout()
        for user in [None, self.make_user()]:
            if user:
                self.login(user)
            for url in urls:
                for resp in [self.client.get(url), self.client.post(url, {"name": "Hacked"})]:
                    self.assertEqual(resp.status_code, 302, url)
                    self.assertIn("/admin/login/", resp["Location"])
        event.refresh_from_db()
        self.assertFalse(event.is_featured)
        self.assertEqual(Partner.objects.get().name, "Acme")

    def test_staff_without_change_permission_cannot_feature(self):
        event = self.make_event("expo")
        viewer = self.make_user("viewer@example.com", "Viewer", is_staff=True)
        self.login(viewer)
        url = reverse("admin:quiz_workshop_feature_detail", args=[event.pk])
        self.assertEqual(self.client.post(url).status_code, 403)
        event.refresh_from_db()
        self.assertFalse(event.is_featured)

    def test_student_page_button_goes_to_the_events_own_address(self):
        event = self.make_event("expo")
        resp = self.client.get(reverse("admin:quiz_workshop_student_page_detail", args=[event.pk]))
        self.assertRedirects(resp, "/events/expo/", fetch_redirect_response=False)

    def test_duplicate_copies_event_fields_and_partners_but_is_never_featured(self):
        event = self.make_event(
            "expo", starts_on=date(2026, 12, 26), ends_on=date(2026, 12, 28), venue="Main hall",
            website="https://expo.example.org/", partnership="We sponsor it.",
            description="About.", is_featured=True, cover=png("c.png"),
        )
        self.add_partner(event, "Acme", "Organiser", 2)
        self.add_partner(event, "Beta", "Sponsor", 1)
        self.make_quiz("closed", workshop=event)
        copy = duplicate_workshop(event)
        self.assertEqual(
            (copy.kind, copy.venue, copy.website, copy.partnership, copy.description),
            ("event", "Main hall", "https://expo.example.org/", "We sponsor it.", "About."),
        )
        self.assertFalse(copy.is_featured)
        self.assertFalse(copy.is_active)
        self.assertEqual(copy.starts_on, timezone.localdate())
        self.assertEqual(copy.ends_on - copy.starts_on, timedelta(days=2))
        self.assertEqual(
            list(copy.partner_links.values_list("partner__name", "role", "order")),
            [("Beta", "Sponsor", 1), ("Acme", "Organiser", 2)],
        )
        self.assertEqual(copy.quizzes.count(), 1)
        event.refresh_from_db()
        self.assertTrue(event.is_featured)  # and the original stays featured
        self.assertEqual(event.partner_links.count(), 2)
        # Same stored picture; deleting the copy leaves the original's file in place.
        self.assertEqual(copy.cover.name, event.cover.name)
        copy.delete()
        self.assertTrue(Path(event.cover.path).is_file())
        # A plain workshop still duplicates as a workshop with no end date.
        plain = duplicate_workshop(self.workshop)
        self.assertEqual((plain.kind, plain.ends_on, bool(plain.cover)), ("workshop", None, False))

    def test_moving_the_dates_keeps_the_length_of_the_event(self):
        from ..staff_views import shift_quiz_dates

        event = self.make_event("expo", starts_on=date(2026, 12, 26), ends_on=date(2026, 12, 28))
        self.make_quiz("upcoming", workshop=event)
        shift_quiz_dates(event, date(2027, 2, 1))
        event.refresh_from_db()
        self.assertEqual((event.starts_on, event.ends_on), (date(2027, 2, 1), date(2027, 2, 3)))


# --------------------------------------------------------------------------- seed commands


class SeedEventTests(EventBase):
    def run_seed(self):
        out = StringIO()
        call_command("seed_event_aws", stdout=out)
        return out.getvalue()

    def snapshot(self):
        return (
            list(Workshop.objects.order_by("pk").values()),
            list(Partner.objects.order_by("pk").values()),
            list(WorkshopPartner.objects.order_by("pk").values()),
            sorted(str(p.relative_to(MEDIA)) for p in Path(MEDIA).rglob("*") if p.is_file()),
        )

    def test_creates_the_event_its_partners_and_features_it(self):
        self.workshop.is_featured = True
        self.workshop.save()
        out = self.run_seed()
        self.assertIn("/events/aws-scd-pokhara-2026/", out)
        event = Workshop.objects.get(slug="aws-scd-pokhara-2026")
        self.assertEqual(event.name, "AWS Student Community Day Pokhara 2026")
        self.assertTrue(event.is_event and event.is_active and event.is_featured)
        self.assertEqual(event.starts_on, date(2026, 12, 26))
        self.assertEqual(event.date_label, "Sat 26 Dec 2026")
        self.assertIsNone(event.ends_on)
        self.assertEqual(event.venue, "Safal Banquet, Amarsingh-12, Pokhara")
        self.assertEqual(event.website, "https://www.awsscdpokhara.com/")
        self.assertIn("stall", event.description)
        self.assertIn("Media and learning sponsor", event.partnership)
        self.assertEqual(event.quizzes.count(), 0)
        self.assertEqual(
            list(event.partner_links.values_list("partner__name", "role")),
            [("AWS Student Community Day Pokhara", "Event"), ("Zenox Academy", "Sponsor, stall")],
        )
        zenox = Partner.objects.get(name="Zenox Academy")
        aws = Partner.objects.get(name="AWS Student Community Day Pokhara")
        self.assertEqual(zenox.url, "https://zenoxacademy.com/")
        self.assertTrue(zenox.logo.path.startswith(MEDIA))
        self.assertTrue(Path(zenox.logo.path).read_bytes().startswith(b"\x89PNG"))
        self.assertFalse(aws.logo)  # no file and no permission: the organiser uploads it
        self.assertEqual(aws.url, "https://www.awsscdpokhara.com/")
        for campus in ["IOE Pashchimanchal Campus", "Prithvi Narayan Campus",
                       "Pokhara Engineering College", "Gandaki College of Engineering and Science"]:
            self.assertIn(campus, aws.description)
        event.full_clean()
        zenox.full_clean()
        aws.full_clean()
        # Featuring it took the workshop off the home page panel.
        self.assertFalse(Workshop.objects.get(pk=self.workshop.pk).is_featured)
        # And the pages render.
        page = self.client.get("/events/aws-scd-pokhara-2026/")
        self.assertContains(page, "Safal Banquet, Amarsingh-12, Pokhara")
        self.assertContains(page, zenox.logo.url)
        home = self.client.get("/")
        self.assertEqual(home.context["featured_programme"]["workshop"], event)
        self.assertContains(home, "AWS Student Community Day Pokhara 2026")
        self.assertEqual(self.client.get(zenox.logo.url).status_code, 200)

    def test_running_it_twice_changes_nothing(self):
        self.run_seed()
        before = self.snapshot()
        out = self.run_seed()
        self.assertIn("left unchanged", out)
        self.assertEqual(self.snapshot(), before)

    def test_edits_made_in_the_admin_are_kept(self):
        self.run_seed()
        event = Workshop.objects.get(slug="aws-scd-pokhara-2026")
        Workshop.objects.filter(pk=event.pk).update(
            name="Renamed", venue="New hall", is_featured=False, is_active=False
        )
        Partner.objects.filter(name="Zenox Academy").update(description="Our own words", logo="")
        event.partner_links.filter(partner__name="Zenox Academy").delete()
        self.workshop.is_featured = True
        self.workshop.save()
        before = self.snapshot()
        self.run_seed()
        self.assertEqual(self.snapshot(), before)

    def test_an_existing_partner_is_reused_untouched(self):
        Partner.objects.create(name="Zenox Academy", description="Typed in the admin")
        self.run_seed()
        zenox = Partner.objects.get(name="Zenox Academy")
        self.assertEqual(zenox.description, "Typed in the admin")
        self.assertFalse(zenox.logo)
        self.assertEqual(zenox.links.count(), 1)

    def test_start_up_does_not_run_it(self):
        entrypoint = Path(__file__).resolve().parent.parent.parent / "docker" / "entrypoint.sh"
        self.assertNotIn("seed_event_aws", entrypoint.read_text())


class OtherSeedsWithEventsTests(EventBase):
    def seed_final(self, **kw):
        out = StringIO()
        call_command("seed_final", stdout=out, **kw)
        return out.getvalue()

    def test_seed_final_only_hides_other_workshops_but_not_events(self):
        event = self.make_event("expo", is_featured=True)
        other = Workshop.objects.create(name="Other", slug="other")
        self.seed_final(date="2026-12-18", start="15:00", only=True)
        other.refresh_from_db()
        event.refresh_from_db()
        self.assertFalse(other.is_active)
        self.assertTrue(event.is_active)
        self.assertTrue(event.is_featured)
        self.assertEqual(Workshop.objects.get(slug="genai-workshop").kind, "workshop")
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_seed_final_if_empty_leaves_a_site_with_an_event_alone(self):
        # What start-up runs on every restart. The event has no quiz yet.
        event = self.make_event("expo")
        Workshop.objects.filter(slug="genai-workshop").update(is_active=False, name="Edited name")
        out = self.seed_final(if_empty=True, only=True, demo=True, start="15:00")
        self.assertIn("left unchanged", out)
        event.refresh_from_db()
        self.assertTrue(event.is_active)
        self.assertEqual(Quiz.objects.count(), 0)
        self.assertEqual(Workshop.objects.get(slug="genai-workshop").name, "Edited name")
        self.assertFalse(Workshop.objects.filter(slug__startswith="demo-").exists())

    def test_seed_final_if_empty_with_a_quiz_in_an_event_is_left_alone_too(self):
        event = self.make_event("expo")
        self.make_quiz("upcoming", workshop=event)
        self.assertIn("left unchanged", self.seed_final(if_empty=True, only=True, start="15:00"))
        self.assertEqual(Quiz.objects.count(), 1)

    def test_seed_demo_and_its_clear_leave_events_alone(self):
        event = self.make_event("expo", is_featured=True, venue="Main hall")
        self.add_partner(event)
        call_command("seed_demo", stdout=StringIO())
        demo = Workshop.objects.filter(slug__startswith="demo-")
        self.assertTrue(demo.exists())
        self.assertEqual(set(demo.values_list("kind", "is_featured")), {("workshop", False)})
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get(reverse("events")).status_code, 200)
        self.assertEqual(self.client.get(reverse("workshops")).status_code, 200)
        call_command("seed_demo", clear=True, stdout=StringIO())
        event.refresh_from_db()
        self.assertTrue(event.is_featured and event.is_active)
        self.assertEqual(event.partner_links.count(), 1)
        self.assertFalse(Workshop.objects.filter(slug__startswith="demo-").exists())


class SignupSourceTests(TestCase):
    """Which event or workshop a student signed up from is recorded once, at signup."""

    def setUp(self):
        self.event = Workshop.objects.create(
            name="Stall day", slug="stall-day", kind="event", starts_on=timezone.localdate()
        )
        self.quiz = Quiz.objects.create(
            workshop=self.event, title="Stall quiz", day=1, is_published=True,
            opens_at=timezone.now() + timedelta(hours=1), open_minutes=10, time_limit_minutes=5,
        )

    def post(self, email, **extra):
        data = {"full_name": "A Student", "email": email, "phone": next_phone(),
                "password": "secret123", **extra}
        return self.client.post("/signup/", data)

    def source_of(self, email):
        return get_user_model().objects.get(username=email).signup_source.workshop

    def test_the_event_page_links_carry_the_event(self):
        html = self.client.get(self.event.get_absolute_url()).content.decode()
        self.assertIn("/signup/?from=stall-day", html)
        form = self.client.get("/signup/?from=stall-day").content.decode()
        self.assertIn('name="from" value="stall-day"', form)

    def test_signup_from_the_event_link_records_the_event(self):
        self.post("a@example.com", **{"from": "stall-day"})
        self.assertEqual(self.source_of("a@example.com"), self.event)

    def test_signup_headed_to_a_quiz_records_that_quizs_event(self):
        self.post("b@example.com", next=f"/quiz/{self.quiz.pk}/")
        self.assertEqual(self.source_of("b@example.com"), self.event)

    def test_signup_headed_to_the_event_page_records_it(self):
        self.post("c@example.com", next="/events/stall-day/")
        self.assertEqual(self.source_of("c@example.com"), self.event)

    def test_signup_from_nowhere_is_recorded_without_an_event(self):
        self.post("d@example.com")
        self.assertIsNone(self.source_of("d@example.com"))
        self.client.post("/logout/")
        resp = self.post("e@example.com", **{"from": "no-such-event", "next": "NotAPath"})
        self.assertEqual(resp.status_code, 302)
        self.assertIsNone(self.source_of("e@example.com"))

    def test_the_students_admin_shows_and_filters_by_source(self):
        self.post("f@example.com", **{"from": "stall-day"})
        self.client.post("/logout/")
        self.post("g@example.com")
        self.client.post("/logout/")
        get_user_model().objects.create_superuser("boss", "boss@example.com", "secret123")
        self.client.login(username="boss", password="secret123")
        page = self.client.get("/admin/auth/user/")
        self.assertContains(page, "Signed up from")
        self.assertContains(page, "Stall day")
        only = self.client.get(f"/admin/auth/user/?from={self.event.pk}")
        self.assertContains(only, "f@example.com")
        self.assertNotContains(only, "g@example.com")
        none = self.client.get("/admin/auth/user/?from=none")
        self.assertContains(none, "g@example.com")
        self.assertNotContains(none, "f@example.com")


class OtherProgrammesTests(TestCase):
    def test_a_finished_workshop_is_not_listed_under_an_event(self):
        today = timezone.localdate()
        event = Workshop.objects.create(name="Stall day", slug="stall-day", kind="event", starts_on=today)
        Workshop.objects.create(name="Old course", slug="old-course", starts_on=today - timedelta(days=6))
        Workshop.objects.create(name="Next course", slug="next-course", starts_on=today + timedelta(days=3))
        running = Workshop.objects.create(name="Running course", slug="running", starts_on=today - timedelta(days=2))
        Quiz.objects.create(
            workshop=running, title="Day 3", day=3, is_published=True,
            opens_at=timezone.now() + timedelta(hours=2), open_minutes=10, time_limit_minutes=5,
        )
        html = self.client.get(event.get_absolute_url()).content.decode()
        self.assertNotIn("Old course", html)
        self.assertIn("Next course", html)
        self.assertIn("Running course", html)
