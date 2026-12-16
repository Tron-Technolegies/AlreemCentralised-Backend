from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from adminapp.models import (
    Member,
    BiometricAccessSync,
)

from adminapp.membership_service import (
    calculate_member_status,
    get_membership_grace_days,
)


def queue_member_access(
    member,
    *,
    action
):

    # -------------------------------------------------
    # Validate desired access action
    # -------------------------------------------------

    valid_actions = [
        BiometricAccessSync.Action.BLOCK,
        BiometricAccessSync.Action.RESTORE,
    ]

    if action not in valid_actions:

        raise ValueError(
            "Invalid biometric access action."
        )

    if not member.tenant_id:

        raise ValueError(
            "Member is not assigned to a tenant."
        )

    # -------------------------------------------------
    # Create or update pending synchronization
    # -------------------------------------------------

    with transaction.atomic():

        locked_member = (
            Member.objects.select_for_update().get(
                pk=member.pk,
                tenant_id=member.tenant_id,
                is_deleted=False,
            )
        )

        if locked_member.is_paused:

            raise ValueError(
                "Paused members require a separate access policy."
            )

        if locked_member.expiry_date is None:

            raise ValueError(
                "Member expiry date is missing."
            )

        today = timezone.localdate(
            timezone=ZoneInfo("Asia/Kolkata")
        )

        current_status = calculate_member_status(
            locked_member,
            today,
            grace_days=get_membership_grace_days(),
        )

        # -------------------------------------------------
        # Validate restoration eligibility
        # -------------------------------------------------

        if action == BiometricAccessSync.Action.RESTORE:

            if current_status != "Active":

                raise ValueError(
                    "Only active members can be queued "
                    "for access restoration."
                )

            # ---------------------------------------------
            # Full payment required
            # ---------------------------------------------

            try:

                due_amount = Decimal(
                    str(locked_member.due_amount)
                )

                if (
                    not due_amount.is_finite()
                    or due_amount < 0
                ):

                    raise ValueError(
                        "Invalid outstanding amount."
                    )

            except (InvalidOperation, ValueError, TypeError):

                raise ValueError(
                    "Invalid outstanding amount."
                )

            if due_amount > 0:

                raise ValueError(
                    "Complete the full membership payment "
                    "before queuing access restoration."
                )

        # -------------------------------------------------
        # Validate blocking eligibility
        # -------------------------------------------------

        if action == BiometricAccessSync.Action.BLOCK:

            if current_status != "Blocked":

                raise ValueError(
                    "Only blocked members can be queued "
                    "for biometric blocking."
                )

        # -------------------------------------------------
        # Find existing synchronization record
        # -------------------------------------------------

        sync = (
            BiometricAccessSync.objects.select_for_update()
            .filter(
                member_id=locked_member.pk
            )
            .first()
        )

        # -------------------------------------------------
        # Create first synchronization request
        # -------------------------------------------------

        if sync is None:

            return BiometricAccessSync.objects.create(
                tenant_id=locked_member.tenant_id,
                member=locked_member,
                action=action,
                expiry_date=locked_member.expiry_date,
                status=BiometricAccessSync.SyncStatus.PENDING,
                revision=1,
                attempt_count=0,
                last_error="",
                next_attempt_at=timezone.now(),
            )

        # -------------------------------------------------
        # Validate existing record tenant
        # -------------------------------------------------

        if sync.tenant_id != locked_member.tenant_id:

            raise RuntimeError(
                "Biometric synchronization tenant mismatch."
            )

        # -------------------------------------------------
        # Identify duplicate operation
        # -------------------------------------------------

        same_operation = (
            sync.action == action
            and sync.expiry_date == locked_member.expiry_date
        )

        # -------------------------------------------------
        # Identify terminal synchronization requests
        # -------------------------------------------------

        terminal_failure = (
            sync.status == BiometricAccessSync.SyncStatus.FAILED
            and sync.next_attempt_at is None
        )

        previously_skipped = (
            sync.status == BiometricAccessSync.SyncStatus.SKIPPED
        )

        needs_recovery = (
            terminal_failure or previously_skipped
        )

        # -------------------------------------------------
        # Preserve pending, processing, scheduled retries
        # and server-confirmed requests
        # -------------------------------------------------

        if same_operation and not needs_recovery:

            return sync

        # -------------------------------------------------
        # Replace outdated requests or recover terminal ones
        # -------------------------------------------------

        sync.action = action

        sync.expiry_date = locked_member.expiry_date

        sync.status = BiometricAccessSync.SyncStatus.PENDING

        sync.revision += 1

        sync.attempt_count = 0

        sync.last_error = ""

        sync.last_attempt_at = None

        sync.next_attempt_at = timezone.now()

        sync.server_confirmed_at = None

        sync.physical_verified_at = None

        sync.save(update_fields=[
            "action",
            "expiry_date",
            "status",
            "revision",
            "attempt_count",
            "last_error",
            "last_attempt_at",
            "next_attempt_at",
            "server_confirmed_at",
            "physical_verified_at",
            "updated_at",
        ])

        return sync