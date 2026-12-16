from collections import Counter
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.management.base import (
    BaseCommand,
    CommandError,
)

from django.db import transaction
from django.utils import timezone

from adminapp.models import (
    Tenant,
    Branch,
    Member,
    BiometricAccessSync,
)

from adminapp.membership_service import (
    calculate_member_status,
    get_membership_grace_days,
)

from adminapp.biometric_access_service import (
    sync_blocked_member_access,
)

from adminapp.biometric_access_queue import (
    queue_member_access,
)


class Command(BaseCommand):

    help = (
        "Preview biometric blocking requests for expired members. "
        "Allows controlled single-member queue creation."
    )

    def add_arguments(self, parser):

        parser.add_argument(
            "--tenant-id",
            type=int,
            required=True,
        )

        parser.add_argument(
            "--branch-id",
            type=int,
        )

        parser.add_argument(
            "--member-id",
            type=str,
        )

        parser.add_argument(
            "--apply",
            action="store_true",
        )

    # =================================================
    # Validate member before queue creation
    # =================================================

    def validate_member(self, member, grace_days):

        today = timezone.localdate(
            timezone=ZoneInfo("Asia/Kolkata")
        )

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

        current_status = calculate_member_status(
            member,
            today,
            grace_days=grace_days,
        )

        if current_status != "Blocked":

            raise ValueError(
                "Member has not exceeded the grace period."
            )

        if member.status != "Blocked":

            raise ValueError(
                "Membership status synchronization required."
            )

        # ---------------------------------------------
        # Validate biometric employee and device
        # Preview only - No live device commands
        # ---------------------------------------------

        return sync_blocked_member_access(
            member,
            grace_days=grace_days,
            execute=False,
        )

    # =================================================
    # Check existing synchronization request
    # =================================================

    def check_existing_request(self, member, lock=False):

        queryset = BiometricAccessSync.objects.filter(
            member_id=member.pk
        )

        if lock:

            queryset = queryset.select_for_update()

        sync = queryset.first()

        if sync is None:

            return False

        if sync.tenant_id != member.tenant_id:

            raise ValueError(
                "Biometric synchronization tenant mismatch."
            )

        # ---------------------------------------------
        # Prevent duplicate automatic blocking requests
        # including terminal failed requests
        # ---------------------------------------------

        return (
            sync.action == BiometricAccessSync.Action.BLOCK
            and sync.expiry_date == member.expiry_date
        )

    # =================================================
    # Create a single blocking request
    # =================================================

    def queue_single_member(
        self,
        *,
        member_id,
        tenant_id,
        branch_id,
        grace_days
    ):

        with transaction.atomic():

            member = Member.objects.select_for_update().get(
                pk=member_id,
                tenant_id=tenant_id,
                branch_id=branch_id,
                is_deleted=False,
            )

            # -----------------------------------------
            # Revalidate current member eligibility
            # -----------------------------------------

            preview = self.validate_member(
                member,
                grace_days,
            )

            # -----------------------------------------
            # Prevent duplicate queue creation
            # -----------------------------------------

            if self.check_existing_request(
                member,
                lock=True
            ):

                return {
                    "created": False,
                    "preview": preview,
                }

            # -----------------------------------------
            # Create blocking synchronization request
            # DATABASE ONLY - No live device commands
            # -----------------------------------------

            sync = queue_member_access(
                member,
                action=BiometricAccessSync.Action.BLOCK,
            )

            return {
                "created": True,
                "sync_id": sync.pk,
                "revision": sync.revision,
                "preview": preview,
            }

    # =================================================
    # Main command
    # =================================================

    def handle(self, *args, **options):

        tenant_id = options["tenant_id"]

        branch_id = options["branch_id"]

        member_id = options["member_id"]

        apply = options["apply"]

        # ---------------------------------------------
        # Validate tenant
        # ---------------------------------------------

        if not Tenant.objects.filter(
            pk=tenant_id
        ).exists():

            raise CommandError(
                "Invalid tenant ID."
            )

        # ---------------------------------------------
        # Validate branch
        # ---------------------------------------------

        if branch_id is not None:

            if not Branch.objects.filter(
                pk=branch_id,
                tenant_id=tenant_id,
                is_active=True,
            ).exists():

                raise CommandError(
                    "Invalid or inactive branch."
                )

        # ---------------------------------------------
        # Controlled application safety
        # ---------------------------------------------

        if apply:

            if branch_id is None or not member_id:

                raise CommandError(
                    "--apply requires both --branch-id "
                    "and --member-id."
                )

            if not getattr(
                settings,
                "BIOMETRIC_ACCESS_QUEUE_ENABLED",
                False
            ):

                raise CommandError(
                    "Biometric access queue is disabled."
                )

            if (
                getattr(
                    settings,
                    "BIOMETRIC_ACCESS_SYNC_ENABLED",
                    False
                )
                or getattr(
                    settings,
                    "BIOMETRIC_DEVICE_WRITES_ENABLED",
                    False
                )
            ):

                raise CommandError(
                    "Disable live biometric synchronization "
                    "and device writes before applying this "
                    "controlled queue preparation command."
                )

        # ---------------------------------------------
        # Calculate blocking threshold
        # ---------------------------------------------

        today = timezone.localdate(
            timezone=ZoneInfo("Asia/Kolkata")
        )

        grace_days = get_membership_grace_days()

        threshold = (
            today - timedelta(days=grace_days)
        )

        if apply:

            self.stdout.write(
                self.style.WARNING(
                    "APPLY MODE - Database queue changes only."
                )
            )

        else:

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

        # ---------------------------------------------
        # Find eligible blocked members
        # ---------------------------------------------

        members = (
            Member.objects.filter(
                tenant_id=tenant_id,
                is_deleted=False,
                is_paused=False,
                status="Blocked",
                expiry_date__lt=threshold,
            )
            .select_related("branch")
            .order_by("pk")
        )

        if branch_id is not None:

            members = members.filter(
                branch_id=branch_id
            )

        if member_id:

            members = members.filter(
                pk=member_id
            )

        # ---------------------------------------------
        # Summary counters
        # ---------------------------------------------

        total = 0

        ready = 0

        already_queued = 0

        queued = 0

        skipped = 0

        skip_reasons = Counter()

        # ---------------------------------------------
        # Process eligible members
        # ---------------------------------------------

        for member in members.iterator():

            total += 1

            try:

                if apply:

                    result = self.queue_single_member(
                        member_id=member.pk,
                        tenant_id=tenant_id,
                        branch_id=branch_id,
                        grace_days=grace_days,
                    )

                    if result["created"]:

                        queued += 1

                        self.stdout.write(
                            f"QUEUED: {member.name} | "
                            f"Sync ID: {result['sync_id']} | "
                            f"Revision: {result['revision']}"
                        )

                    else:

                        already_queued += 1

                else:

                    preview = self.validate_member(
                        member,
                        grace_days,
                    )

                    if self.check_existing_request(member):

                        already_queued += 1

                        continue

                    ready += 1

                    self.stdout.write(
                        f"WOULD QUEUE BLOCK: "
                        f"{member.name} | "
                        f"Member ID: {member.pk} | "
                        f"eSSL ID: {preview['employee_code']} | "
                        f"Device: {preview['device_name']}"
                    )

            except Member.DoesNotExist:

                skipped += 1

                skip_reasons[
                    "Member changed or no longer exists."
                ] += 1

            except (ValueError, RuntimeError) as exc:

                skipped += 1

                skip_reasons[str(exc)] += 1

        # ---------------------------------------------
        # Summary
        # ---------------------------------------------

        self.stdout.write(
            "\n--- BLOCKING QUEUE SUMMARY ---"
        )

        self.stdout.write(
            f"Blocked members checked: {total}"
        )

        self.stdout.write(
            f"New blocking requests ready: {ready}"
        )

        self.stdout.write(
            f"Existing blocking requests: {already_queued}"
        )

        self.stdout.write(
            f"Blocking requests queued: {queued}"
        )

        self.stdout.write(
            f"Skipped members: {skipped}"
        )

        if skip_reasons:

            self.stdout.write(
                "\n--- SKIP REASONS ---"
            )

            for reason, count in skip_reasons.items():

                self.stdout.write(
                    f"{reason}: {count}"
                )

        if apply:

            self.stdout.write(
                self.style.SUCCESS(
                    "\nQueue preparation completed. "
                    "No live biometric device commands executed."
                )
            )

        else:

            self.stdout.write(
                self.style.SUCCESS(
                    "\nPreview completed. "
                    "No database or device changes made."
                )
            )