import logging

from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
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

from adminapp.biometric_access_service import (
    sync_renewed_member_access,
    sync_blocked_member_access,
)


logger = logging.getLogger(__name__)


# =====================================================
# RETRY CONFIGURATION
# =====================================================

MAX_SYNC_ATTEMPTS = 5

RETRY_DELAYS = {
    1: 60,
    2: 300,
    3: 900,
    4: 1800,
}


# =====================================================
# VALIDATE EXECUTION SETTINGS
# =====================================================

def validate_execution_settings():

    required_settings = [
        "BIOMETRIC_ACCESS_QUEUE_ENABLED",
        "BIOMETRIC_ACCESS_SYNC_ENABLED",
        "BIOMETRIC_DEVICE_WRITES_ENABLED",
    ]

    for setting_name in required_settings:

        if not getattr(
            settings,
            setting_name,
            False
        ):

            raise RuntimeError(
                f"{setting_name} is disabled."
            )


# =====================================================
# MARK SYNCHRONIZATION AS SKIPPED
# =====================================================

def mark_sync_skipped(sync, reason):

    sync.status = (
        BiometricAccessSync.SyncStatus.SKIPPED
    )

    sync.last_error = reason

    sync.next_attempt_at = None

    sync.save(update_fields=[
        "status",
        "last_error",
        "next_attempt_at",
        "updated_at",
    ])

    return {
        "success": False,
        "status": sync.status,
        "sync_id": sync.pk,
        "revision": sync.revision,
        "message": reason,
    }


# =====================================================
# MARK SYNCHRONIZATION AS FAILED
# =====================================================

def mark_sync_failed(sync, reason):

    sync.status = (
        BiometricAccessSync.SyncStatus.FAILED
    )

    sync.last_error = reason

    sync.server_confirmed_at = None

    sync.physical_verified_at = None

    # -------------------------------------------------
    # Schedule next retry
    # -------------------------------------------------

    if sync.attempt_count < MAX_SYNC_ATTEMPTS:

        delay_seconds = RETRY_DELAYS.get(
            sync.attempt_count,
            1800,
        )

        sync.next_attempt_at = (
            timezone.now()
            + timedelta(seconds=delay_seconds)
        )

    else:

        # Maximum retry attempts reached
        sync.next_attempt_at = None

    sync.save(update_fields=[
        "status",
        "attempt_count",
        "last_error",
        "last_attempt_at",
        "next_attempt_at",
        "server_confirmed_at",
        "physical_verified_at",
        "updated_at",
    ])

    return {
        "success": False,
        "status": sync.status,
        "sync_id": sync.pk,
        "revision": sync.revision,
        "attempt_count": sync.attempt_count,

        "next_attempt_at": (
            sync.next_attempt_at.isoformat()
            if sync.next_attempt_at
            else None
        ),

        "message": reason,
    }


# =====================================================
# PROCESS ONE BIOMETRIC SYNCHRONIZATION REQUEST
# =====================================================

def process_biometric_access_request(
    *,
    sync_id,
    tenant_id,
    expected_revision,
    execute=False,
    expected_target=None
):

    # -------------------------------------------------
    # Prevent accidental execution
    # -------------------------------------------------

    if execute is not True:

        raise RuntimeError(
            "Explicit biometric execution is required."
        )

    validate_execution_settings()

    # -------------------------------------------------
    # Read initial synchronization target
    # -------------------------------------------------

    snapshot = (
        BiometricAccessSync.objects.filter(
            pk=sync_id,
            tenant_id=tenant_id,
        )
        .values("member_id")
        .first()
    )

    if snapshot is None:

        raise ValueError(
            "Synchronization request not found."
        )

    # -------------------------------------------------
    # Lock member first, then synchronization request
    # Keep the same lock order as queue creation
    # -------------------------------------------------

    with transaction.atomic():

        member = Member.objects.select_for_update().get(
            pk=snapshot["member_id"],
            tenant_id=tenant_id,
        )

        sync = (
            BiometricAccessSync.objects.select_for_update()
            .get(
                pk=sync_id,
                tenant_id=tenant_id,
                member_id=member.pk,
            )
        )

        # -------------------------------------------------
        # Prevent outdated worker execution
        # -------------------------------------------------

        if sync.revision != expected_revision:

            return {
                "success": False,
                "status": "outdated_revision",
                "sync_id": sync.pk,
                "message": (
                    "Synchronization request has changed."
                ),
            }

        # -------------------------------------------------
        # Validate synchronization status
        # -------------------------------------------------

        valid_statuses = [
            BiometricAccessSync.SyncStatus.PENDING,
            BiometricAccessSync.SyncStatus.FAILED,
        ]

        if sync.status not in valid_statuses:

            return {
                "success": False,
                "status": "not_pending",
                "sync_id": sync.pk,
                "message": (
                    "Synchronization request is not pending."
                ),
            }

        now = timezone.now()

        # -------------------------------------------------
        # Validate retry schedule
        # -------------------------------------------------

        if (
            sync.next_attempt_at is None
            or sync.next_attempt_at > now
        ):

            return {
                "success": False,
                "status": "not_due",
                "sync_id": sync.pk,
                "message": (
                    "Synchronization request is not due."
                ),
            }

        if sync.attempt_count >= MAX_SYNC_ATTEMPTS:

            return {
                "success": False,
                "status": "retry_limit_reached",
                "sync_id": sync.pk,
                "message": (
                    "Maximum synchronization attempts reached."
                ),
            }

        # -------------------------------------------------
        # Validate current member
        # -------------------------------------------------

        if member.is_deleted:

            return mark_sync_skipped(
                sync,
                "Member has been deleted."
            )

        if member.is_paused:

            return mark_sync_skipped(
                sync,
                "Member is currently paused."
            )

        if not member.expiry_date:

            return mark_sync_skipped(
                sync,
                "Member expiry date is missing."
            )

        # -------------------------------------------------
        # Reject outdated expiry snapshots
        # -------------------------------------------------

        if member.expiry_date != sync.expiry_date:

            return mark_sync_skipped(
                sync,
                "Outdated membership expiry snapshot."
            )

        today = timezone.localdate(
            timezone=ZoneInfo("Asia/Kolkata")
        )

        grace_days = get_membership_grace_days()

        current_status = calculate_member_status(
            member,
            today,
            grace_days=grace_days,
        )

        # -------------------------------------------------
        # Validate desired action against current status
        # -------------------------------------------------

        if sync.action == BiometricAccessSync.Action.RESTORE:

            if current_status != "Active":

                return mark_sync_skipped(
                    sync,
                    "Member is no longer eligible "
                    "for access restoration."
                )

        elif sync.action == BiometricAccessSync.Action.BLOCK:

            if current_status != "Blocked":

                return mark_sync_skipped(
                    sync,
                    "Member is no longer eligible "
                    "for biometric blocking."
                )

        else:

            return mark_sync_skipped(
                sync,
                "Invalid biometric access action."
            )

        # -------------------------------------------------
        # Start synchronization attempt
        # -------------------------------------------------

        sync.status = (
            BiometricAccessSync.SyncStatus.PROCESSING
        )

        sync.attempt_count += 1

        sync.last_attempt_at = now

        sync.last_error = ""

        sync.save(update_fields=[
            "status",
            "attempt_count",
            "last_attempt_at",
            "last_error",
            "updated_at",
        ])

        # -------------------------------------------------
        # Process synchronization
        # LIVE DEVICE COMMANDS WHEN ENABLED
        # -------------------------------------------------

        try:

            validate_execution_settings()

            if member.status != current_status:

                return mark_sync_failed(
                    sync,
                    "Membership status synchronization required."
                )

            # ---------------------------------------------
            # Prepare confirmed biometric target
            # ---------------------------------------------

            target_options = {}

            if expected_target is not None:

                target_options["expected_target"] = (
                    expected_target
                )

            # ---------------------------------------------
            # Restore or block using verified target
            # ---------------------------------------------

            if sync.action == BiometricAccessSync.Action.RESTORE:

                result = sync_renewed_member_access(
                    member,
                    grace_days=grace_days,
                    allow_outstanding_dues=False,
                    execute=True,
                    **target_options,
                )

            else:

                result = sync_blocked_member_access(
                    member,
                    grace_days=grace_days,
                    execute=True,
                    **target_options,
                )
            # -------------------------------------------------
            # Validate synchronization response
            # -------------------------------------------------

            if (
                not isinstance(result, dict)
                or result.get("success") is not True
                or result.get("mode") != "executed"
            ):

                return mark_sync_failed(
                    sync,
                    "Invalid biometric execution result."
                )

            # -------------------------------------------------
            # Record server-confirmed success
            # -------------------------------------------------

            sync.status = (
                BiometricAccessSync.SyncStatus.SERVER_CONFIRMED
            )

            sync.last_error = ""

            sync.next_attempt_at = None

            sync.server_confirmed_at = timezone.now()

            sync.physical_verified_at = None

            sync.save(update_fields=[
                "status",
                "last_error",
                "next_attempt_at",
                "server_confirmed_at",
                "physical_verified_at",
                "updated_at",
            ])

            return {
                "success": True,
                "status": sync.status,
                "sync_id": sync.pk,
                "revision": sync.revision,
                "attempt_count": sync.attempt_count,
                "physical_access_verified": False,
                "details": result,
            }

        except ValueError as exc:

            return mark_sync_failed(
                sync,
                str(exc),
            )

        except Exception as exc:

            logger.warning(
                "Biometric synchronization failed. "
                "Sync ID: %s | Error type: %s",
                sync.pk,
                type(exc).__name__,
            )

            return mark_sync_failed(
                sync,
                "Biometric synchronization failed."
            )