"""Delete the fake students created by scripts/loadtest.py.

Their emails look like load-<run>-<number>@example.com. Deleting the accounts
also deletes their attempts, so they vanish from every leaderboard.

    python manage.py cleanup_loadtest            # delete them
    python manage.py cleanup_loadtest --dry-run  # just count them
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from quiz.models import Quiz, clear_leaderboard_cache


class Command(BaseCommand):
    help = "Delete load-test users (load-...@example.com) and their attempts."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Only count, delete nothing.")

    def handle(self, *args, dry_run, **options):
        users = get_user_model().objects.filter(
            username__startswith="load-", username__endswith="@example.com", is_staff=False
        )
        count = users.count()
        if dry_run:
            self.stdout.write(f"{count} load-test users would be deleted.")
            return
        quizzes = list(Quiz.objects.filter(attempts__user__in=users).distinct())
        users.delete()
        for quiz in quizzes:
            clear_leaderboard_cache(quiz)
        self.stdout.write(f"Deleted {count} load-test users and their attempts.")
