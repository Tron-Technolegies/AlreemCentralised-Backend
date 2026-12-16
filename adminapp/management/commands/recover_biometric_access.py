from django.conf import settings

from django.core.management.base import (
    BaseCommand,
    CommandError,
)

from django.db import transaction

from adminapp.models import (
    Member,
    BiometricAccessSync,
)

from adminapp.membership_service import (
    get_membership_grace_days,
)

from adminapp.biometric_access_service import (
    sync_renewed_member_access,
    sync_blocked_member_access,
)

from adminapp.biometric_access_queue import (
    queue_member_access,
)


class Command(BaseCommand):

    help = (
        "Preview or recover a terminal biometric "
        "synchronization request. "
        "No live device commands."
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
            required=True,
        )

        parser.add_argument(
            "--revision",
            type=int,
            required=True,
        )

        parser.add_argument(
            "--apply",
            action="store_true",
        )

    # =================================================
    # Validate recovery request
    # =================================================

    def validate_recovery(
        self,
        member,
        sync,
        expected_revision
    ):

        if member.tenant_id != sync.tenant_id:

            raise ValueError(
                "Synchronization tenant mismatch."
            )

        if sync.revision != expected_revision:

            raise ValueError(
                "Synchronization revision has changed."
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

        if sync.expiry_date != member.expiry_date:

            raise ValueError(
                "Outdated synchronization expiry snapshot."
            )

        terminal_failure = (
            sync.status == BiometricAccessSync.SyncStatus.FAILED
            and sync.next_attempt_at is None
        )

        previously_skipped = (
            sync.status == BiometricAccessSync.SyncStatus.SKIPPED
        )

        if not (
            terminal_failure or previously_skipped
        ):

            raise ValueError(
                "Only terminal failed or skipped "
                "requests can be recovered."
            )

        grace_days = get_membership_grace_days()

        # ---------------------------------------------
        # Validate current biometric eligibility
        # PREVIEW ONLY - No live device commands
        # ---------------------------------------------

        if sync.action == BiometricAccessSync.Action.RESTORE:

            return sync_renewed_member_access(
                member,
                grace_days=grace_days,
                allow_outstanding_dues=False,
                execute=False,
            )

        if sync.action == BiometricAccessSync.Action.BLOCK:

            return sync_blocked_member_access(
                member,
                grace_days=grace_days,
                execute=False,
            )

        raise ValueError(
            "Invalid synchronization action."
        )

    # =================================================
    # Main command
    # =================================================

    def handle(self, *args, **options):

        tenant_id = options["tenant_id"]

        member_id = options["member_id"]

        expected_revision = options["revision"]

        apply = options["apply"]

        # ---------------------------------------------
        # Validate revision
        # ---------------------------------------------

        if expected_revision < 1:

            raise CommandError(
                "Invalid revision number."
            )

        # ---------------------------------------------
        # Validate controlled recovery settings
        # ---------------------------------------------

        if apply:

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
                    "Disable live synchronization and device "
                    "writes before performing controlled recovery."
                )

        # ---------------------------------------------
        # Display mode
        # ---------------------------------------------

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

        try:

            with transaction.atomic():

                # -------------------------------------
                # Get member
                # Lock member first when applying
                # -------------------------------------

                members = Member.objects.filter(
                    tenant_id=tenant_id,
                    pk=member_id,
                    is_deleted=False,
                )

                if apply:

                    members = members.select_for_update()

                member = members.get()

                # -------------------------------------
                # Get synchronization request
                # -------------------------------------

                requests = (
                    BiometricAccessSync.objects.filter(
                        tenant_id=tenant_id,
                        member_id=member.pk,
                    )
                )

                if apply:

                    requests = requests.select_for_update()

                sync = requests.get()

                # -------------------------------------
                # Validate recovery
                # -------------------------------------

                preview = self.validate_recovery(
                    member,
                    sync,
                    expected_revision,
                )

                self.stdout.write(
                    f"Member: {member.name}"
                )

                self.stdout.write(
                    f"Member ID: {member.pk}"
                )

                self.stdout.write(
                    f"Action: {sync.action}"
                )

                self.stdout.write(
                    f"Current status: {sync.status}"
                )

                self.stdout.write(
                    f"Current revision: {sync.revision}"
                )

                self.stdout.write(
                    f"Previous attempts: {sync.attempt_count}"
                )

                self.stdout.write(
                    f"eSSL ID: {preview['employee_code']}"
                )

                self.stdout.write(
                    f"Device: {preview['device_name']}"
                )

                # -------------------------------------
                # Recover synchronization request
                # DATABASE ONLY
                # -------------------------------------

                if apply:

                    recovered = queue_member_access(
                        member,
                        action=sync.action,
                    )

                    self.stdout.write(
                        f"New status: {recovered.status}"
                    )

                    self.stdout.write(
                        f"New revision: {recovered.revision}"
                    )

                    self.stdout.write(
                        f"Attempts: {recovered.attempt_count}"
                    )

                else:

                    self.stdout.write(
                        "Recovery eligibility: READY"
                    )

                    self.stdout.write(
                        f"Proposed revision: {sync.revision + 1}"
                    )

            if apply:

                self.stdout.write(
                    self.style.SUCCESS(
                        "Recovery completed. "
                        "No live device commands executed."
                    )
                )

            else:

                self.stdout.write(
                    self.style.SUCCESS(
                        "Preview completed. "
                        "No database or device changes made."
                    )
                )

        except Member.DoesNotExist:

            raise CommandError(
                "Member not found or access denied."
            )

        except BiometricAccessSync.DoesNotExist:

            raise CommandError(
                "No biometric synchronization request found."
            )

        except (ValueError, RuntimeError) as exc:

            raise CommandError(str(exc))