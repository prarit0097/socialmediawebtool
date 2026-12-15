from getpass import getpass
from time import sleep

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, transaction

from scheduler.control_auth import CONTROL_GROUP, allowed_control_emails


class Command(BaseCommand):
    help = "Grant or revoke Workspace Control using an approved email."

    def add_arguments(self, parser):
        parser.add_argument("email")
        action = parser.add_mutually_exclusive_group()
        action.add_argument("--create-user", metavar="USERNAME")
        action.add_argument("--revoke", action="store_true")

    def handle(self, *args, **options):
        email = options["email"].strip().casefold()
        if not options["revoke"] and email not in allowed_control_emails():
            raise CommandError("Add this email to CONTROL_CENTER_ALLOWED_EMAILS first.")
        username = options["create_user"]
        password_hash = self.prepare_password(email, username) if username else None
        for attempt in range(4):
            try:
                self.update_access(email, username, password_hash, options["revoke"])
                break
            except OperationalError as exc:
                if "database is locked" not in str(exc).lower():
                    raise
                if attempt == 3:
                    raise CommandError("The database is busy. Please retry account setup.") from exc
                sleep(0.2 * (attempt + 1))
        message = "Workspace Control access revoked." if options["revoke"] else "Workspace Control access granted."
        self.stdout.write(self.style.SUCCESS(message))

    def prepare_password(self, email, username):
        users = get_user_model().objects
        if users.filter(email__iexact=email).exists():
            raise CommandError("An account with this email already exists. Omit --create-user to grant access.")
        account = get_user_model()(username=username, email=email)
        password = getpass(f"Social Poster password for {email}: ")
        if password != getpass("Confirm password: "):
            raise CommandError("Passwords do not match.")
        try:
            account.full_clean(exclude=["password"])
            validate_password(password, account)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc
        account.set_password(password)
        return account.password

    @transaction.atomic
    def update_access(self, email, username, password_hash, revoke):
        users = get_user_model().objects
        accounts = list(users.filter(email__iexact=email)[:2])
        if len(accounts) > 1:
            raise CommandError("This email must belong to exactly one account.")
        if accounts:
            if username:
                raise CommandError("An account with this email already exists. Omit --create-user to grant access.")
            account = accounts[0]
        elif username:
            if users.filter(username=username).exists():
                raise CommandError("This username already exists.")
            account = users.create(username=username, email=email, password=password_hash)
        else:
            raise CommandError("No account uses this email. Use --create-user USERNAME to create one.")
        if revoke:
            account.groups.remove(*account.groups.filter(name=CONTROL_GROUP))
        else:
            if not account.is_active or not account.has_usable_password():
                raise CommandError("The account needs an active Social Poster login.")
            group, _ = Group.objects.get_or_create(name=CONTROL_GROUP)
            account.groups.add(group)
