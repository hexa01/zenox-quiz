"""Create an API key for the agent API (/api/agent/), or list and revoke keys.

A thin wrapper around django-agent-content's `agent_content_key`. The only thing
it adds: the account the key acts as is a staff account with no password. Staff
never appear on leaderboards or in student counts, and without a password nobody
can log in as it, so the helper account stays out of every student list.

    manage.py agent_key --label "Claude Code, laptop"
    manage.py agent_key --label "Trial" --days 30
    manage.py agent_key --list
    manage.py agent_key --revoke ac_Ab12cd
"""

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand

USERNAME = "agent-bot"


class Command(BaseCommand):
    help = "Create an API key for the agent API (shown once), or list / revoke keys."

    def add_arguments(self, parser):
        parser.add_argument("--label", default="Agent", help='Where the key is used, e.g. "Claude Code, laptop".')
        parser.add_argument("--days", type=int, help="Expire after this many days (default: never).")
        parser.add_argument("--list", action="store_true", help="List keys instead of creating one.")
        parser.add_argument("--revoke", metavar="PREFIX", help='Revoke the key starting with PREFIX, or "all".')

    def handle(self, *args, **options):
        if options["list"]:
            return call_command("agent_content_key", "--list", stdout=self.stdout)
        if options["revoke"]:
            return call_command(
                "agent_content_key", "--revoke", options["revoke"], "--user", USERNAME,
                stdout=self.stdout,
            )
        user, created = get_user_model().objects.get_or_create(
            username=USERNAME, defaults={"first_name": "Agent", "is_staff": True}
        )
        if created:
            user.set_unusable_password()
            user.save()
        elif not user.is_staff:
            user.is_staff = True
            user.save(update_fields=["is_staff"])
        extra = ["--days", str(options["days"])] if options["days"] else []
        call_command(
            "agent_content_key", "--user", USERNAME, "--label", options["label"], *extra,
            stdout=self.stdout,
        )
