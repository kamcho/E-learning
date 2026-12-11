"""Preview or remove curriculum records created after yesterday at 10 PM server time."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from subjects.models import Strand, StrandObjective, SubStrand, SubStrandObjective


class Command(BaseCommand):
    help = (
        "Preview or delete strands, sub-strands, and objectives created "
        "after 10 PM yesterday in the configured Django timezone."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--execute",
            action="store_true",
            help="Perform the deletion. Without this flag, only preview matches.",
        )
        parser.add_argument(
            "--since",
            help="Override cutoff with an ISO datetime including UTC offset, e.g. 2026-12-10T22:00:00+03:30.",
        )

    def handle(self, *args, **options):
        cutoff = self.get_cutoff(options["since"])
        strands = Strand.objects.filter(created_at__gt=cutoff)
        sub_strands = SubStrand.objects.filter(created_at__gt=cutoff)
        strand_objectives = StrandObjective.objects.filter(created_at__gt=cutoff)
        sub_strand_objectives = SubStrandObjective.objects.filter(created_at__gt=cutoff)

        self.stdout.write(f"Cutoff (exclusive): {cutoff.isoformat()}")
        self.stdout.write(f"Strands: {strands.count()}")
        self.stdout.write(f"Sub-strands: {sub_strands.count()}")
        self.stdout.write(f"Strand objectives: {strand_objectives.count()}")
        self.stdout.write(f"Sub-strand objectives: {sub_strand_objectives.count()}")

        if not options["execute"]:
            self.stdout.write(self.style.WARNING("Preview only. Add --execute to delete these records."))
            return

        # Remove the explicitly selected child records first. Deleting a strand
        # also cascades to all of its related records, including quizzes/questions.
        with transaction.atomic():
            sub_strand_objectives.delete()
            strand_objectives.delete()
            sub_strands.delete()
            deleted, details = strands.delete()

        self.stdout.write(self.style.SUCCESS(f"Deleted {deleted} database records."))
        for model, count in sorted(details.items()):
            self.stdout.write(f"  {model}: {count}")

    @staticmethod
    def get_cutoff(value):
        if value:
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError as exc:
                raise CommandError("--since must be an ISO datetime with an explicit UTC offset.") from exc
            if timezone.is_naive(parsed):
                raise CommandError("--since must include a UTC offset, such as +03:30.")
            return parsed

        server_zone = timezone.get_current_timezone()
        server_now = timezone.now().astimezone(server_zone)
        yesterday = server_now.date() - timedelta(days=1)
        return datetime.combine(yesterday, time(22, 0), tzinfo=server_zone)
