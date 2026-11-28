from getpass import getpass

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


class Command(BaseCommand):
    help = "Create a registry owner without access to Django Admin."

    def add_arguments(self, parser):
        parser.add_argument("username")

    def handle(self, *args, **options):
        model = get_user_model()
        user = model(username=options["username"])
        try:
            user.full_clean(exclude=["password"])
            password = getpass("Password: ")
            if password != getpass("Password (again): "):
                raise CommandError("The passwords do not match.")
            validate_password(password, user)
        except ValidationError as error:
            raise CommandError(" ".join(error.messages)) from error
        user.set_password(password)
        with transaction.atomic():
            user.save()
            user.user_permissions.add(
                Permission.objects.get(content_type__app_label="registry", codename="manage_projects"),
            )
        self.stdout.write(self.style.SUCCESS(f"Created registry owner {user.username}."))
