"""
NEW FILE: apps/accounts/management/commands/schedule_account_deletion.py
(also create empty apps/accounts/management/__init__.py and
 apps/accounts/management/commands/__init__.py if they do not exist)

  python manage.py schedule_account_deletion person@example.com          # preview
  python manage.py schedule_account_deletion person@example.com --yes    # do it
  python manage.py schedule_account_deletion person@example.com --cancel # undo
"""
from apps.accounts.deletion import (
    DeletionBlocked,
    RestoreNotPossible,
    build_deletion_preview,
    request_account_deletion,
    restore_account_by_support,
)
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

User = get_user_model()


class Command(BaseCommand):
    help = (
        "Start the 30-day account deletion for a user who asked support, "
        "exactly like the app does. Shows a preview unless --yes is given."
    )

    def add_arguments(self, parser):
        parser.add_argument("email", help="Email address of the account.")
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Actually start the deletion. Without it only a preview is shown.",
        )
        parser.add_argument(
            "--cancel",
            action="store_true",
            help="Restore an account that is in its 30-day grace period.",
        )

    def handle(self, *args, **options):
        user = User.objects.filter(email__iexact=options["email"].strip()).first()
        if user is None:
            raise CommandError("No account with that email.")
        if user.is_staff:
            raise CommandError("Admin accounts cannot be deleted here.")

        if options["cancel"]:
            try:
                restore_account_by_support(user)
            except RestoreNotPossible:
                raise CommandError(
                    "Cannot restore: the account is not scheduled for deletion, "
                    "the grace period is over, or it was already deleted."
                )
            self.stdout.write(self.style.SUCCESS(f"Restored {user.email}."))
            return

        if not user.is_active:
            when = user.deletion_scheduled_for
            raise CommandError(
                "The account is already inactive"
                + (f"; deletion is scheduled for {when:%d %b %Y, %H:%M} UTC." if when else ".")
            )

        preview = build_deletion_preview(user)
        wallet = preview["wallet"]
        self.stdout.write(f"Account:            {user.email} ({user.get_full_name()}, {user.role})")
        self.stdout.write(f"Wallet:             {wallet['available_points']:,} available, {wallet['locked_points']:,} locked")
        self.stdout.write(f"Points forfeited:   {wallet['forfeited_points']:,}")
        self.stdout.write(f"Jobs to cancel:     {preview['jobs_to_cancel']}")
        self.stdout.write(f"Offers to withdraw: {preview['offers_to_withdraw']}")
        self.stdout.write(f"Payments pending:   {preview['pending_purchases']}")
        self.stdout.write(f"Final deletion:     {preview['scheduled_for']:%d %b %Y, %H:%M} UTC if started now")
        for warning in preview["warnings"]:
            self.stdout.write(f"  - {warning}")

        if preview["blockers"]:
            for blocker in preview["blockers"]:
                self.stdout.write(self.style.ERROR(f"BLOCKED: {blocker['message']}"))
            raise CommandError("The account cannot be deleted yet.")

        if not options["yes"]:
            self.stdout.write(
                self.style.WARNING(
                    "Preview only. Run again with --yes to start the deletion."
                )
            )
            return

        try:
            scheduled_for = request_account_deletion(user)
        except DeletionBlocked as exc:
            raise CommandError(
                "Blocked: " + " ".join(b["message"] for b in exc.blockers)
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"Deletion scheduled for {scheduled_for:%d %b %Y, %H:%M} UTC. "
                f"{user.email} has been emailed."
            )
        )
