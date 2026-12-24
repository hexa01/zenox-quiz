"""Set up the first event: AWS Student Community Day Pokhara 2026.

    python manage.py seed_event_aws

Creates the event page (no quizzes: add those in /admin/) and its two partners,
and features the event on the home page. Safe to run again: anything that
already exists is left exactly as it is, so edits made in the admin are kept
and a second run changes nothing.

The AWS Student Community Day partner is created without a logo. Upload one in
the admin (Partners) once the organisers have given a file and permission.
"""
from datetime import date
from pathlib import Path

from django.core.files import File
from django.core.management.base import BaseCommand
from django.db import transaction

from quiz.models import Partner, Workshop, WorkshopPartner

SLUG = "aws-scd-pokhara-2026"
NAME = "AWS Student Community Day Pokhara 2026"
EVENT_SITE = "https://www.awsscdpokhara.com/"
ZENOX_LOGO = Path(__file__).resolve().parents[2] / "static" / "quiz" / "zenox-mark.png"

ZENOX = {
    "name": "Zenox Academy",
    "url": "https://zenoxacademy.com/",
    "description": "Zenox Academy runs practical tech workshops and training for students.",
}
AWS_SCD = {
    "name": "AWS Student Community Day Pokhara",
    "url": EVENT_SITE,
    "description": (
        "A free community day for students in Pokhara, organised by the AWS Student "
        "Builder Groups of IOE Pashchimanchal Campus, Prithvi Narayan Campus, Pokhara "
        "Engineering College and Gandaki College of Engineering and Science."
    ),
}
EVENT = {
    "name": NAME,
    "kind": Workshop.EVENT,
    "starts_on": date(2026, 12, 26),
    "venue": "Safal Banquet, Amarsingh-12, Pokhara",
    "website": EVENT_SITE,
    "description": (
        "Zenox Academy has a stall at this event. Come and visit us, play the quizzes "
        "on this page and win prizes."
    ),
    "partnership": "Zenox Academy is a Media and learning sponsor of the event.",
    "is_active": True,
    "is_featured": True,
}


class Command(BaseCommand):
    help = "Create the AWS Student Community Day Pokhara 2026 event and its partners."

    @transaction.atomic
    def handle(self, *args, **options):
        made = []

        zenox, created = Partner.objects.get_or_create(
            name=ZENOX["name"],
            defaults={"url": ZENOX["url"], "description": ZENOX["description"]},
        )
        if created:
            made.append(f"partner “{zenox.name}”")
            with ZENOX_LOGO.open("rb") as source:
                zenox.logo.save("zenox-academy.png", File(source), save=True)

        aws, created = Partner.objects.get_or_create(
            name=AWS_SCD["name"],
            defaults={"url": AWS_SCD["url"], "description": AWS_SCD["description"]},
        )
        if created:
            made.append(f"partner “{aws.name}” (no logo: upload it in the admin)")

        defaults = {key: value for key, value in EVENT.items()}
        event, created = Workshop.objects.get_or_create(slug=SLUG, defaults=defaults)
        if created:
            made.append(f"event “{event.name}”, featured on the home page")
            # Only with a new event: a partner taken off in the admin stays off.
            WorkshopPartner.objects.create(workshop=event, partner=aws, role="Event", order=1)
            WorkshopPartner.objects.create(
                workshop=event, partner=zenox, role="Sponsor, stall", order=2
            )

        if not made:
            self.stdout.write("The event and its partners already exist: left unchanged.")
            return
        for line in made:
            self.stdout.write(f"Created {line}.")
        self.stdout.write(self.style.SUCCESS(f"{NAME} is at /events/{SLUG}/"))
