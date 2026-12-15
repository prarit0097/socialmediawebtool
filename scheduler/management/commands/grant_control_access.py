from getpass import getpass

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from scheduler.control_auth import CONTROL_GROUP, allowed_control_emails


class Command(BaseCommand):
    help = "Grant or revoke Workspace Control using an approved email."

    def add_arguments(self, parser):
        parser.add_argument("email")
        action = parser.add_mutually_exclusive_group()
        action.add_argument("--create-user", metavar="USERNAME")
        action.add_argument("--revoke", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        email = options["email"].strip().casefold()
        if not options["revoke"] and email not in allowed_control_emails():
            raise CommandError("Add this email to CONTROL_CENTER_ALLOWED_EMAILS first.")
        users = get_user_model().objects
        accounts = list(users.filter(email__iexact=email)[:2])
        if len(accounts) > 1:
            raise CommandError("This email must belong to exactly one account.")
        username = options["create_user"]
        if accounts:
            if username:
                raise CommandError("An account with this email already exists. Omit --create-user to grant access.")
            account = accounts[0]
        elif username:
            if users.filter(username=username).exists():
                raise CommandError("This username already exists.")
            account = get_user_model()(username=username, email=email)
            password = getpass("Social Poster password: ")
            if password != getpass("Confirm password: "):
                raise CommandError("Passwords do not match.")
            try:
                account.full_clean(exclude=["password"])
                validate_password(password, account)
            except ValidationError as exc:
                raise CommandError(" ".join(exc.messages)) from exc
            account.set_password(password)
            account.save()
        else:
            raise CommandError("No account uses this email. Use --create-user USERNAME to create one.")
        if options["revoke"]:
            account.groups.remove(*account.groups.filter(name=CONTROL_GROUP))
            self.stdout.write(self.style.SUCCESS("Workspace Control access revoked."))
        else:
            if not account.is_active or not account.has_usable_password():
                raise CommandError("The account needs an active Social Poster login.")
            group, _ = Group.objects.get_or_create(name=CONTROL_GROUP)
            account.groups.add(group)
            self.stdout.write(self.style.SUCCESS("Workspace Control access granted."))
