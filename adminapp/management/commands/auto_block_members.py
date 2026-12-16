from collections import Counter
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.core.management.base import (
    BaseCommand,
    CommandError,
)

from django.utils import timezone

from adminapp.models import Member, Tenant

from adminapp.membership_service import (
    get_membership_grace_days,
)

from adminapp.biometric_access_service import (
    sync_blocked_member_access,
)


class Command(BaseCommand):

    help = (
        "Preview expired members eligible for automatic "
        "biometric blocking. No database or device changes."
    )

    def add_arguments(self, parser):

        parser.add_argument(
            "--tenant-id",
            type=int,
            required=True,
        )

        parser.add_argument(
            "--grace-days",
            type=int,
            default=None,
            help=(
                "Optional preview grace period. "
                "Defaults to the configured membership grace period."
            ),
        )

    def handle(self, *args, **options):

        tenant_id = options["tenant_id"]

        grace_days = options["grace_days"]

        # -------------------------------------------------
        # Get configured grace period when not supplied
        # -------------------------------------------------

        if grace_days is None:

            try:

                grace_days = get_membership_grace_days()

            except ValueError as exc:

                raise CommandError(str(exc)) from exc

        # -------------------------------------------------
        # Validate tenant
        # -------------------------------------------------

        if not Tenant.objects.filter(
            pk=tenant_id
        ).exists():

            raise CommandError("Invalid tenant ID.")

        # -------------------------------------------------
        # Validate grace period
        # -------------------------------------------------

        if grace_days < 0:

            raise CommandError(
                "Grace days cannot be negative."
            )

        # -------------------------------------------------
        # Calculate current date and blocking threshold
        # -------------------------------------------------

        today = timezone.localdate(
            timezone=ZoneInfo("Asia/Kolkata")
        )

        threshold = today - timedelta(
            days=grace_days
        )

        self.stdout.write(
            self.style.WARNING(
                "PREVIEW MODE - No database or device changes."
            )
        )

        self.stdout.write(
            f"Tenant ID: {tenant_id}"
        )

        self.stdout.write(
            f"Current date: {today}"
        )

        self.stdout.write(
            f"Grace period: {grace_days} days"
        )

        # -------------------------------------------------
        # Find members beyond the grace period
        # -------------------------------------------------

        members = (
            Member.objects.filter(
                tenant_id=tenant_id,
                is_deleted=False,
                is_paused=False,
                expiry_date__lt=threshold,
            )
            .select_related("branch")
            .order_by("pk")
        )

        total = 0
        already_blocked = 0
        status_updates_needed = 0
        device_ready = 0
        skipped = 0

        skip_reasons = Counter()

        # -------------------------------------------------
        # Review eligible members
        # -------------------------------------------------

        for member in members.iterator():

            total += 1

            # -------------------------------------------------
            # Check existing membership status
            # -------------------------------------------------

            if member.status == "Blocked":

                already_blocked += 1

            else:

                status_updates_needed += 1

                skipped += 1

                skip_reasons[
                    "Membership status update required."
                ] += 1

                continue

            # -------------------------------------------------
            # Prepare biometric blocking
            # PREVIEW ONLY - No live device commands
            # -------------------------------------------------

            try:

                preview = sync_blocked_member_access(
                    member,
                    grace_days=grace_days,
                    execute=False,
                )

                device_ready += 1

                self.stdout.write(
                    f"WOULD BLOCK: "
                    f"{member.name} | "
                    f"Member ID: {member.pk} | "
                    f"eSSL ID: {preview['employee_code']} | "
                    f"Device: {preview['device_name']} | "
                    f"Expired days: {preview['days_expired']}"
                )

            except ValueError as exc:

                skipped += 1

                skip_reasons[str(exc)] += 1

        # -------------------------------------------------
        # Preview summary
        # -------------------------------------------------

        self.stdout.write(
            "\n--- PREVIEW SUMMARY ---"
        )

        self.stdout.write(
            f"Members beyond grace period: {total}"
        )

        self.stdout.write(
            f"Already marked Blocked: {already_blocked}"
        )

        self.stdout.write(
            f"Database status updates needed: "
            f"{status_updates_needed}"
        )

        self.stdout.write(
            f"Biometric targets ready: {device_ready}"
        )

        self.stdout.write(
            f"Skipped biometric targets: {skipped}"
        )

        # -------------------------------------------------
        # Display skip reasons
        # -------------------------------------------------

        if skip_reasons:

            self.stdout.write(
                "\n--- SKIP REASONS ---"
            )

            for reason, count in skip_reasons.items():

                self.stdout.write(
                    f"{reason}: {count}"
                )

        self.stdout.write(
            self.style.SUCCESS(
                "\nPreview completed. "
                "No database or device changes made."
            )
        )
        