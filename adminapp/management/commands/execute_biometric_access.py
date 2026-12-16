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
    get_biometric_access_target,
    sync_renewed_member_access,
    sync_blocked_member_access,
)

from adminapp.biometric_access_worker import (
    validate_execution_settings,
    process_biometric_access_request,
)


class Command(BaseCommand):

    help = (
        "Preview or execute one explicitly identified "
        "biometric synchronization request."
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
            required=True,
        )

        parser.add_argument(
            "--sync-id",
            type=int,
            required=True,
        )

        parser.add_argument(
            "--revision",
            type=int,
            required=True,
        )

        parser.add_argument(
            "--employee-code",
            type=str,
        )

        parser.add_argument(
            "--serial-number",
            type=str,
        )

        parser.add_argument(
            "--execute",
            action="store_true",
        )

    # =================================================
    # Main command
    # =================================================

    def handle(self, *args, **options):

        tenant_id = options["tenant_id"]

        branch_id = options["branch_id"]

        member_id = options["member_id"]

        sync_id = options["sync_id"]

        revision = options["revision"]

        employee_code = options["employee_code"]

        serial_number = options["serial_number"]

        execute = options["execute"]

        if revision < 1:

            raise CommandError(
                "Invalid synchronization revision."
            )

        # ---------------------------------------------
        # Explicit live execution validation
        # ---------------------------------------------

        if execute:

            if not employee_code or not serial_number:

                raise CommandError(
                    "Live execution requires the exact "
                    "eSSL employee code and device serial number."
                )

            try:

                validate_execution_settings()

            except RuntimeError as exc:

                raise CommandError(str(exc))

            self.stdout.write(
                self.style.WARNING(
                    "LIVE EXECUTION MODE - "
                    "Biometric device-related changes may occur."
                )
            )

        else:

            self.stdout.write(
                self.style.WARNING(
                    "PREVIEW MODE - No database or device changes."
                )
            )

        result = None

        try:

            with transaction.atomic():

                # -------------------------------------
                # Get member from specified tenant and branch
                # -------------------------------------

                members = Member.objects.filter(
                    pk=member_id,
                    tenant_id=tenant_id,
                    branch_id=branch_id,
                    is_deleted=False,
                )

                if execute:

                    members = members.select_for_update()

                member = members.get()

                # -------------------------------------
                # Get synchronization request
                # -------------------------------------

                requests = BiometricAccessSync.objects.filter(
                    pk=sync_id,
                    tenant_id=tenant_id,
                    member_id=member.pk,
                )

                if execute:

                    requests = requests.select_for_update()

                sync = requests.get()

                # -------------------------------------
                # Validate revision
                # -------------------------------------

                if sync.revision != revision:

                    raise CommandError(
                        "Synchronization revision has changed."
                    )

                # -------------------------------------
                # Validate synchronization status
                # -------------------------------------

                if sync.status not in [
                    BiometricAccessSync.SyncStatus.PENDING,
                    BiometricAccessSync.SyncStatus.FAILED,
                ]:

                    raise CommandError(
                        "Synchronization request is not pending "
                        "or retryable."
                    )

                if not member.expiry_date:

                    raise CommandError(
                        "Member expiry date is missing."
                    )

                if member.expiry_date != sync.expiry_date:

                    raise CommandError(
                        "Outdated membership expiry snapshot."
                    )

                # -------------------------------------
                # Resolve biometric employee and device
                # -------------------------------------

                target = get_biometric_access_target(
                    member=member
                )

                # -------------------------------------
                # Validate exact employee and device
                # -------------------------------------

                if (
                    employee_code is not None
                    and employee_code.strip()
                    != target["employee_code"]
                ):

                    raise CommandError(
                        "Confirmed eSSL employee code mismatch."
                    )

                if (
                    serial_number is not None
                    and serial_number.strip()
                    != target["serial_number"]
                ):

                    raise CommandError(
                        "Confirmed device serial number mismatch."
                    )

                # -------------------------------------
                # Validate desired access action
                # Preview only
                # -------------------------------------

                grace_days = get_membership_grace_days()

                if sync.action == BiometricAccessSync.Action.RESTORE:

                    preview = sync_renewed_member_access(
                        member,
                        grace_days=grace_days,
                        allow_outstanding_dues=False,
                        execute=False,
                    )

                elif sync.action == BiometricAccessSync.Action.BLOCK:

                    preview = sync_blocked_member_access(
                        member,
                        grace_days=grace_days,
                        execute=False,
                    )

                else:

                    raise CommandError(
                        "Invalid synchronization action."
                    )

                # -------------------------------------
                # Display targeted member and device
                # -------------------------------------

                self.stdout.write(
                    f"Tenant ID: {tenant_id}"
                )

                self.stdout.write(
                    f"Branch ID: {branch_id}"
                )

                self.stdout.write(
                    f"Member: {member.name}"
                )

                self.stdout.write(
                    f"Member ID: {member.pk}"
                )

                self.stdout.write(
                    f"Membership status: {member.status}"
                )

                self.stdout.write(
                    f"Membership expiry: {member.expiry_date}"
                )

                self.stdout.write(
                    f"Outstanding fees: {member.due_amount}"
                )

                self.stdout.write(
                    f"Synchronization ID: {sync.pk}"
                )

                self.stdout.write(
                    f"Action: {sync.action}"
                )

                self.stdout.write(
                    f"Revision: {sync.revision}"
                )

                self.stdout.write(
                    f"eSSL ID: {target['employee_code']}"
                )

                self.stdout.write(
                    f"Device: {target['device_name']}"
                )

                self.stdout.write(
                    f"Serial number: {target['serial_number']}"
                )

                # -------------------------------------
                # Show proposed biometric expiry
                # -------------------------------------

                if "biometric_expiry" in preview:

                    self.stdout.write(
                        "Proposed biometric expiry: "
                        f"{preview['biometric_expiry']}"
                    )

                # -------------------------------------
                # Execute one synchronization request
                # LIVE DEVICE COMMANDS WHEN ENABLED
                # -------------------------------------

                # -------------------------------------
                # Execute using confirmed biometric target
                # -------------------------------------

                if execute:

                    result = process_biometric_access_request(
                        sync_id=sync.pk,
                        tenant_id=tenant_id,
                        expected_revision=revision,
                        execute=True,

                        # Preserve administrator-confirmed target
                        expected_target=target.copy(),
                    )

        except Member.DoesNotExist:

            raise CommandError(
                "Member not found in the specified "
                "tenant and branch."
            )

        except BiometricAccessSync.DoesNotExist:

            raise CommandError(
                "Biometric synchronization request not found."
            )

        except (ValueError, RuntimeError) as exc:

            raise CommandError(str(exc))

        # ---------------------------------------------
        # Final result
        # ---------------------------------------------

        if not execute:

            self.stdout.write(
                self.style.SUCCESS(
                    "Preview completed. "
                    "No database or device changes made."
                )
            )

            return

        self.stdout.write(
            f"Synchronization result: {result['status']}"
        )

        if result["success"]:

            self.stdout.write(
                self.style.SUCCESS(
                    "Biometric synchronization reported "
                    "successful by the server."
                )
            )

            self.stdout.write(
                self.style.WARNING(
                    "Physical device access has not been verified."
                )
            )

        else:

            self.stdout.write(
                self.style.WARNING(
                    "Synchronization was not completed. "
                    "Review the request status and retry schedule."
                )
            )