from zoneinfo import ZoneInfo

from django.core.management.base import (
    BaseCommand,
    CommandError,
)

from django.utils import timezone

from adminapp.models import Member, Tenant

from adminapp.membership_service import (
    calculate_member_status,
    update_member_status,
    get_membership_grace_days,
)


class Command(BaseCommand):

    help = (
        "Preview or synchronize local membership statuses. "
        "Does not communicate with biometric devices."
    )

    def add_arguments(self, parser):

        parser.add_argument(
            "--tenant-id",
            type=int,
            required=True,
        )

        parser.add_argument(
            "--apply",
            action="store_true",
            help="Apply membership status changes to the database.",
        )


    def handle(self, *args, **options):

        tenant_id = options["tenant_id"]

        apply_changes = options["apply"]

        # -------------------------------------------------
        # Validate tenant
        # -------------------------------------------------

        if not Tenant.objects.filter(
            pk=tenant_id
        ).exists():

            raise CommandError("Invalid tenant ID.")

        # -------------------------------------------------
        # Get membership policy and current date
        # -------------------------------------------------

        grace_days = get_membership_grace_days()

        today = timezone.localdate(
            timezone=ZoneInfo("Asia/Kolkata")
        )

        mode = "APPLY" if apply_changes else "PREVIEW"

        self.stdout.write(
            self.style.WARNING(f"{mode} MODE")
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
        # Get existing members
        # -------------------------------------------------

        members = Member.objects.filter(
            tenant_id=tenant_id,
            is_deleted=False,
        ).order_by("pk")

        total = 0
        unchanged = 0
        changes_needed = 0
        updated = 0
        skipped_resume = 0
        skipped_expiry = 0

        # -------------------------------------------------
        # Calculate membership statuses
        # -------------------------------------------------

        for member in members.iterator():

            total += 1

            # -------------------------------------------------
            # Missing or invalid expiry
            # -------------------------------------------------

            if (
                member.expiry_date is None
                or member.expiry_date.year < 1901
            ):

                skipped_expiry += 1

                self.stdout.write(
                    f"REVIEW {member.pk}: "
                    "Missing or invalid expiry date."
                )

                continue

            # -------------------------------------------------
            # Automatic resume requires separate processing
            # -------------------------------------------------

            if (
                member.is_paused
                and member.pause_expiry_date
                and member.pause_expiry_date <= today
            ):

                skipped_resume += 1

                continue

            # -------------------------------------------------
            # Calculate expected status
            # -------------------------------------------------

            previous_status = member.status

            expected_status = calculate_member_status(
                member,
                today,
                grace_days=grace_days,
            )

            if previous_status == expected_status:

                unchanged += 1

                continue

            changes_needed += 1

            # -------------------------------------------------
            # Apply only when explicitly requested
            # -------------------------------------------------

            if apply_changes:

                current_status = update_member_status(
                    member,
                    today,
                    grace_days=grace_days,
                )

                if previous_status != current_status:

                    updated += 1

                self.stdout.write(
                    f"PROCESSED: {member.pk} | "
                    f"{member.name} | "
                    f"{previous_status} -> {current_status}"
                )

            else:

                self.stdout.write(
                    f"WOULD UPDATE: {member.pk} | "
                    f"{member.name} | "
                    f"{previous_status} -> {expected_status}"
                )

        # -------------------------------------------------
        # Summary
        # -------------------------------------------------

        self.stdout.write(
            "\n--- MEMBERSHIP STATUS SUMMARY ---"
        )

        self.stdout.write(
            f"Members checked: {total}"
        )

        self.stdout.write(
            f"Unchanged members: {unchanged}"
        )

        self.stdout.write(
            f"Status changes identified: {changes_needed}"
        )

        self.stdout.write(
            f"Members updated: {updated}"
        )

        self.stdout.write(
            f"Pending automatic resume: {skipped_resume}"
        )

        self.stdout.write(
            f"Invalid expiry records skipped: {skipped_expiry}"
        )

        if not apply_changes:

            self.stdout.write(
                self.style.SUCCESS(
                    "Preview completed. No database changes made."
                )
            )

        else:

            self.stdout.write(
                self.style.SUCCESS(
                    "Membership status processing completed."
                )
            )

        self.stdout.write(
            "No biometric device commands executed."
        )