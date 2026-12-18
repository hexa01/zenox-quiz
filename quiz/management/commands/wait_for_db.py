"""Block until the database accepts connections (used by the Docker entrypoint)."""
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.utils import OperationalError


class Command(BaseCommand):
    help = "Wait until the default database is reachable."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=int, default=60, help="Seconds to wait.")

    def handle(self, *args, timeout, **options):
        deadline = time.monotonic() + timeout
        while True:
            try:
                connection.ensure_connection()
            except OperationalError as exc:
                if time.monotonic() > deadline:
                    raise CommandError(f"Database not reachable after {timeout}s: {exc}")
                self.stdout.write("Waiting for the database...")
                time.sleep(1)
            else:
                connection.close()
                self.stdout.write("Database is ready.")
                return
