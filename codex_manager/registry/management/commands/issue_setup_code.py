from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from ...first_run import issue_code


class Command(BaseCommand):
    help = "Issue a 30-minute code for the HTTPS first-run page."

    def handle(self, *args, **options):
        try:
            self.stdout.write(issue_code())
        except ValidationError as error:
            raise CommandError(error.messages[0]) from error
