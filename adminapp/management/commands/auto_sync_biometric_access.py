from collections import Counter
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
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

from adminapp.biometric_access_queue import (
    queue_member_access,
)

from adminapp.biometric_access_service import (
    get_biometric_access_target,
)

from adminapp.biometric_access_worker import (
    MAX_SYNC_ATTEMPTS,
    validate_execution_settings,
    process_biometric_access_request,
)


class Command(BaseCommand):

    help = (
        "Automatically synchronize membership status, "
        "prepare biometric blocking requests and process "
        "pending biometric access synchronization."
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
            required=True,
        )

        parser.add_argument(
            "--member-id",
            type=str,
        )

        parser.add_argument(
            "--limit",
            type=int,
            default=20,
        )

        parser.add_argument(
            "--device-serial",
            type=str,
        )

        parser.add_argument(
            "--apply",
            action="store_true",
        )

        parser.add_argument(
            "--execute",
            action="store_true",
        )

        parser.add_argument(
            "--allow-branch-wide",
            action="store_true",
        )

        parser.add_argument(
            "--restore-only",
            action="store_true",
        )

    # =================================================
    # Main command
    # =================================================

    def handle(self, *args, **options):

        tenant_id = options["tenant_id"]
        branch_id = options["branch_id"]
        member_id = options["member_id"]
        limit = options["limit"]
        device_serial = options["device_serial"]
        apply = options["apply"]
        execute = options["execute"]
        restore_only = options["restore_only"]

        counters = Counter()

        # ---------------------------------------------
        # Validate scope
        # ---------------------------------------------

        if not Tenant.objects.filter(
            pk=tenant_id
        ).exists():

            raise CommandError("Invalid tenant.")

        if not Branch.objects.filter(
            pk=branch_id,
            tenant_id=tenant_id,
            is_active=True,
        ).exists():

            raise CommandError(
                "Invalid or inactive branch."
            )

        if not 1 <= limit <= 100:

            raise CommandError(
                "Limit must be between 1 and 100."
            )

        # ---------------------------------------------
        # Prevent accidental branch-wide changes
        # ---------------------------------------------

        if (
            apply
            and not member_id
            and not options["allow_branch_wide"]
        ):

            raise CommandError(
                "Apply mode requires --member-id "
                "or --allow-branch-wide."
            )

        if execute and not apply:

            raise CommandError(
                "--execute requires --apply."
            )

        # ---------------------------------------------
        # Validate queue settings
        # ---------------------------------------------

        if apply and not getattr(
            settings,
            "BIOMETRIC_ACCESS_QUEUE_ENABLED",
            False,
        ):

            raise CommandError(
                "Biometric access queue is disabled."
            )

        # ---------------------------------------------
        # Validate live execution settings
        # ---------------------------------------------

        if execute:

            if not device_serial:

                raise CommandError(
                    "Execution requires --device-serial."
                )

            try:

                validate_execution_settings()

            except RuntimeError as exc:

                raise CommandError(str(exc))

        # ---------------------------------------------
        # Calculate membership date
        # ---------------------------------------------

        today = timezone.localdate(
            timezone=ZoneInfo("Asia/Kolkata")
        )

        grace_days = get_membership_grace_days()

        mode = (
            "LIVE EXECUTION"
            if execute
            else "DATABASE APPLY"
            if apply
            else "PREVIEW"
        )

        self.stdout.write(
            self.style.WARNING(f"MODE: {mode}")
        )

        self.stdout.write(
            f"Tenant: {tenant_id}"
        )

        self.stdout.write(
            f"Branch: {branch_id}"
        )

        self.stdout.write(
            f"Current date: {today}"
        )

        self.stdout.write(
            f"Grace period: {grace_days} days"
        )

        # =============================================
        # STEP 1: Membership status and blocking queue
        # =============================================

        members = Member.objects.filter(
            tenant_id=tenant_id,
            branch_id=branch_id,
            is_deleted=False,
        ).order_by("pk")

        if member_id:

            members = members.filter(pk=member_id)

            if not members.exists():

                raise CommandError(
                    "Member not found in this branch."
                )

        # Freeze the list of member IDs for this run

        member_ids = [] if restore_only else list(
            members.values_list("pk", flat=True)
        )

        for pk in member_ids:

            try:

                if apply:

                    with transaction.atomic():

                        member = (
                            Member.objects
                            .select_for_update()
                            .get(
                                pk=pk,
                                tenant_id=tenant_id,
                                branch_id=branch_id,
                                is_deleted=False,
                            )
                        )

                        self.prepare_member(
                            member=member,
                            today=today,
                            grace_days=grace_days,
                            apply=True,
                            limit=limit,
                            device_serial=device_serial,
                            counters=counters,
                        )

                else:

                    member = members.get(pk=pk)

                    self.prepare_member(
                        member=member,
                        today=today,
                        grace_days=grace_days,
                        apply=False,
                        limit=limit,
                        device_serial=device_serial,
                        counters=counters,
                    )

            except (
                Member.DoesNotExist,
                ValueError,
                RuntimeError,
            ) as exc:

                counters["member_skipped"] += 1

                self.stdout.write(
                    self.style.WARNING(
                        f"SKIPPED MEMBER {pk}: {exc}"
                    )
                )

        # =============================================
        # STEP 2: Pending biometric access requests
        # =============================================

        requests = BiometricAccessSync.objects.filter(
            tenant_id=tenant_id,
            member__tenant_id=tenant_id,
            member__branch_id=branch_id,
            member__is_deleted=False,
            status__in=[
                BiometricAccessSync.SyncStatus.PENDING,
                BiometricAccessSync.SyncStatus.FAILED,
            ],
            next_attempt_at__lte=timezone.now(),
            attempt_count__lt=MAX_SYNC_ATTEMPTS,
        ).select_related(
            "member"
        ).order_by(
            "next_attempt_at",
            "pk",
        )

        if member_id:

            requests = requests.filter(
                member_id=member_id
            )

        if restore_only:

            requests = requests.filter(
                action=BiometricAccessSync.Action.RESTORE
            )

        counters["pending_requests"] = requests.count()

        request_ids = list(
            requests.values_list(
                "pk",
                "member_id",
            )[:limit]
        )

        for sync_id, target_member_id in request_ids:

            try:

                if not execute:

                    self.stdout.write(
                        f"PENDING REQUEST: {sync_id} | "
                        f"Member: {target_member_id}"
                    )

                    continue

                # -------------------------------------
                # Lock member first, then queue request
                # -------------------------------------

                with transaction.atomic():

                    member = (
                        Member.objects
                        .select_for_update()
                        .get(
                            pk=target_member_id,
                            tenant_id=tenant_id,
                            branch_id=branch_id,
                            is_deleted=False,
                        )
                    )

                    sync = (
                        BiometricAccessSync.objects
                        .select_for_update()
                        .get(
                            pk=sync_id,
                            tenant_id=tenant_id,
                            member_id=member.pk,
                        )
                    )

                    # ---------------------------------
                    # Resolve exact biometric target
                    # ---------------------------------

                    target = get_biometric_access_target(
                        member=member
                    )

                    if (
                        str(target["serial_number"]).strip()
                        != str(device_serial).strip()
                    ):

                        raise ValueError(
                            "Device serial number mismatch."
                        )

                    # ---------------------------------
                    # Reuse existing tested worker
                    # ---------------------------------

                    result = (
                        process_biometric_access_request(
                            sync_id=sync.pk,
                            tenant_id=tenant_id,
                            expected_revision=sync.revision,
                            execute=True,
                            expected_target=target.copy(),
                        )
                    )

                    if result.get("success"):

                        counters["server_confirmed"] += 1

                        self.stdout.write(
                            self.style.SUCCESS(
                                f"SERVER CONFIRMED: "
                                f"{member.name} | "
                                f"eSSL ID: "
                                f"{target['employee_code']}"
                            )
                        )

                    else:

                        counters["not_completed"] += 1

                        self.stdout.write(
                            f"NOT COMPLETED: "
                            f"{member.name} | "
                            f"{result.get('status')}"
                        )

            except (
                Member.DoesNotExist,
                BiometricAccessSync.DoesNotExist,
                ValueError,
                RuntimeError,
            ) as exc:

                counters["execution_skipped"] += 1

                self.stdout.write(
                    self.style.WARNING(
                        f"SKIPPED REQUEST {sync_id}: {exc}"
                    )
                )

        # =============================================
        # Summary
        # =============================================

        self.stdout.write(
            "\n--- AUTO BIOMETRIC SYNC SUMMARY ---"
        )

        summary_fields = [
            "members_checked",
            "status_changes_needed",
            "statuses_updated",
            "invalid_expiry",
            "pending_resume",
            "blocking_candidates",
            "existing_requests",
            "blocking_queued",
            "deferred_by_limit",
            "member_skipped",
            "pending_requests",
            "server_confirmed",
            "not_completed",
            "execution_skipped",
        ]

        for key in summary_fields:

            self.stdout.write(
                f"{key}: {counters[key]}"
            )

        if not apply:

            self.stdout.write(
                self.style.SUCCESS(
                    "Preview completed. "
                    "No database or device changes made."
                )
            )

        elif not execute:

            self.stdout.write(
                self.style.SUCCESS(
                    "Database processing completed. "
                    "No direct device commands executed."
                )
            )

        else:

            self.stdout.write(
                self.style.WARNING(
                    "Execution completed. Physical device "
                    "access must be verified separately."
                )
            )

    # =================================================
    # Prepare membership status and blocking requests
    # =================================================

    def prepare_member(
        self,
        *,
        member,
        today,
        grace_days,
        apply,
        limit,
        device_serial,
        counters,
    ):

        counters["members_checked"] += 1

        # ---------------------------------------------
        # Invalid expiry protection
        # ---------------------------------------------

        if (
            not member.expiry_date
            or member.expiry_date.year < 1901
        ):

            counters["invalid_expiry"] += 1
            return

        # ---------------------------------------------
        # Preserve existing pause/resume policy
        # ---------------------------------------------

        if (
            member.is_paused
            and member.pause_expiry_date
            and member.pause_expiry_date <= today
        ):

            counters["pending_resume"] += 1
            return

        # ---------------------------------------------
        # Calculate expected membership status
        # ---------------------------------------------

        expected_status = calculate_member_status(
            member,
            today,
            grace_days=grace_days,
        )

        if member.status != expected_status:

            counters["status_changes_needed"] += 1

            self.stdout.write(
                f"STATUS: {member.name} | "
                f"{member.status} -> {expected_status}"
            )

            if apply:

                member.status = expected_status

                member.save(
                    update_fields=["status"]
                )

                counters["statuses_updated"] += 1

        # ---------------------------------------------
        # Only blocked members need new blocking queue
        # ---------------------------------------------

        if expected_status != "Blocked":

            return

        # ---------------------------------------------
        # Check existing synchronization request
        # ---------------------------------------------

        existing = BiometricAccessSync.objects.filter(
            member_id=member.pk
        )

        if apply:

            existing = existing.select_for_update()

        existing_records = list(existing[:2])

        if len(existing_records) > 1:

            raise ValueError(
                "Multiple synchronization records found."
            )

        sync = (
            existing_records[0]
            if existing_records
            else None
        )

        if sync:

            if sync.tenant_id != member.tenant_id:

                raise ValueError(
                    "Synchronization tenant mismatch."
                )

            is_same_operation = (
                sync.action == BiometricAccessSync.Action.BLOCK
                and sync.expiry_date == member.expiry_date
            )

            if is_same_operation:

                # Preserve existing requests, including
                # terminal failures and skipped requests.
                # Recovery must be separately authorized.

                counters["existing_requests"] += 1

                return

        # ---------------------------------------------
        # Validate employee mapping and branch device
        # ---------------------------------------------

        try:

            target = get_biometric_access_target(
                member=member
            )

            if (
                device_serial
                and str(target["serial_number"]).strip()
                != str(device_serial).strip()
            ):

                raise ValueError(
                    "Device serial number mismatch."
                )

        except (ValueError, RuntimeError) as exc:

            counters["member_skipped"] += 1

            self.stdout.write(
                self.style.WARNING(
                    f"NO BLOCKING REQUEST: "
                    f"{member.name} | {exc}"
                )
            )

            return

        counters["blocking_candidates"] += 1

        # ---------------------------------------------
        # Preview only
        # ---------------------------------------------

        if not apply:

            self.stdout.write(
                f"WOULD QUEUE BLOCK: {member.name} | "
                f"eSSL ID: {target['employee_code']} | "
                f"Device: {target['device_name']}"
            )

            return

        # ---------------------------------------------
        # Limit new queue creations per run
        # ---------------------------------------------

        if counters["blocking_queued"] >= limit:

            counters["deferred_by_limit"] += 1

            return

        # ---------------------------------------------
        # Create blocking queue using existing service
        # ---------------------------------------------

        sync = queue_member_access(
            member,
            action=BiometricAccessSync.Action.BLOCK,
        )

        counters["blocking_queued"] += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"QUEUED BLOCK: {member.name} | "
                f"eSSL ID: {target['employee_code']} | "
                f"Sync ID: {sync.pk}"
            )
        )