from collections import Counter
from zoneinfo import ZoneInfo

from django.core.management.base import (
    BaseCommand,
    CommandError,
)

from django.utils import timezone

from adminapp.models import (
    Tenant,
    BiometricAccessSync,
)

from adminapp.membership_service import (
    calculate_member_status,
    get_membership_grace_days,
)

from adminapp.biometric_access_service import (
    sync_renewed_member_access,
    sync_blocked_member_access,
)


class Command(BaseCommand):

    help = (
        "Preview pending biometric access synchronization "
        "requests. No database or device changes."
    )

    def add_arguments(self, parser):

        parser.add_argument(
            "--tenant-id",
            type=int,
            required=True,
        )

        parser.add_argument(
            "--member-id",
            type=str,
            required=False,
        )

        parser.add_argument(
            "--limit",
            type=int,
            default=100,
        )

    def handle(self, *args, **options):

        tenant_id = options["tenant_id"]

        member_id = options["member_id"]

        limit = options["limit"]

        # -------------------------------------------------
        # Validate tenant
        # -------------------------------------------------

        if not Tenant.objects.filter(
            pk=tenant_id
        ).exists():

            raise CommandError(
                "Invalid tenant ID."
            )

        # -------------------------------------------------
        # Validate processing limit
        # -------------------------------------------------

        if not 1 <= limit <= 1000:

            raise CommandError(
                "Limit must be between 1 and 1000."
            )

        # -------------------------------------------------
        # Calculate membership date
        # -------------------------------------------------

        today = timezone.localdate(
            timezone=ZoneInfo("Asia/Kolkata")
        )

        now = timezone.now()

        grace_days = get_membership_grace_days()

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

        self.stdout.write(
            f"Processing limit: {limit}"
        )

        # -------------------------------------------------
        # Find pending or retryable requests
        # -------------------------------------------------

        requests = (
            BiometricAccessSync.objects.filter(
                tenant_id=tenant_id,

                status__in=[
                    BiometricAccessSync.SyncStatus.PENDING,
                    BiometricAccessSync.SyncStatus.FAILED,
                ],

                next_attempt_at__lte=now,
            )
            .select_related(
                "member",
                "member__branch",
            )
            .order_by(
                "next_attempt_at",
                "pk",
            )
        )

        if member_id:

            requests = requests.filter(
                member_id=member_id
            )

        requests = requests[:limit]

        # -------------------------------------------------
        # Processing counters
        # -------------------------------------------------

        total = 0

        restore_ready = 0

        block_ready = 0

        skipped = 0

        skip_reasons = Counter()

        # -------------------------------------------------
        # Preview synchronization requests
        # -------------------------------------------------

        for sync in requests:

            total += 1

            member = sync.member

            try:

                # -----------------------------------------
                # Validate tenant isolation
                # -----------------------------------------

                if member.tenant_id != sync.tenant_id:

                    raise ValueError(
                        "Member and synchronization tenant mismatch."
                    )

                # -----------------------------------------
                # Validate member
                # -----------------------------------------

                if member.is_deleted:

                    raise ValueError(
                        "Member has been deleted."
                    )

                if member.is_paused:

                    raise ValueError(
                        "Member is currently paused."
                    )

                if not member.expiry_date:

                    raise ValueError(
                        "Member expiry date is missing."
                    )

                # -----------------------------------------
                # Detect outdated requests
                # -----------------------------------------

                if sync.expiry_date != member.expiry_date:

                    raise ValueError(
                        "Outdated synchronization request."
                    )

                # -----------------------------------------
                # Recalculate current membership status
                # -----------------------------------------

                current_status = calculate_member_status(
                    member,
                    today,
                    grace_days=grace_days,
                )

                if current_status != member.status:

                    raise ValueError(
                        "Membership status synchronization required."
                    )

                # -----------------------------------------
                # Preview access restoration
                # -----------------------------------------

                if sync.action == BiometricAccessSync.Action.RESTORE:

                    if current_status != "Active":

                        raise ValueError(
                            "Member is no longer eligible "
                            "for access restoration."
                        )

                    preview = sync_renewed_member_access(
                        member,
                        grace_days=grace_days,

                        # Conservative preview policy
                        allow_outstanding_dues=False,

                        # No live device commands
                        execute=False,
                    )

                    restore_ready += 1

                    self.stdout.write(
                        f"WOULD RESTORE: "
                        f"{member.name} | "
                        f"Member ID: {member.pk} | "
                        f"eSSL ID: {preview['employee_code']} | "
                        f"Device: {preview['device_name']} | "
                        f"Access expiry: "
                        f"{preview['biometric_expiry']} | "
                        f"Revision: {sync.revision}"
                    )

                # -----------------------------------------
                # Preview biometric blocking
                # -----------------------------------------

                elif sync.action == BiometricAccessSync.Action.BLOCK:

                    if current_status != "Blocked":

                        raise ValueError(
                            "Member is no longer eligible "
                            "for biometric blocking."
                        )

                    preview = sync_blocked_member_access(
                        member,
                        grace_days=grace_days,

                        # No live device commands
                        execute=False,
                    )

                    block_ready += 1

                    self.stdout.write(
                        f"WOULD BLOCK: "
                        f"{member.name} | "
                        f"Member ID: {member.pk} | "
                        f"eSSL ID: {preview['employee_code']} | "
                        f"Device: {preview['device_name']} | "
                        f"Revision: {sync.revision}"
                    )

                else:

                    raise ValueError(
                        "Invalid biometric access action."
                    )

            except (ValueError, RuntimeError) as exc:

                skipped += 1

                skip_reasons[str(exc)] += 1

                self.stdout.write(
                    self.style.WARNING(
                        f"SKIPPED: "
                        f"{member.name} | "
                        f"Member ID: {member.pk} | "
                        f"Reason: {exc}"
                    )
                )

        # -------------------------------------------------
        # Preview summary
        # -------------------------------------------------

        self.stdout.write(
            "\n--- BIOMETRIC QUEUE SUMMARY ---"
        )

        self.stdout.write(
            f"Requests checked: {total}"
        )

        self.stdout.write(
            f"Access restoration ready: {restore_ready}"
        )

        self.stdout.write(
            f"Biometric blocking ready: {block_ready}"
        )

        self.stdout.write(
            f"Skipped requests: {skipped}"
        )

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