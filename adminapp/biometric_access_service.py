from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from adminapp.models import (
    Member,
    Branch,
    BiometricDevice,
    BiometricEmployeeMapping,
)

from devices.models import (
    DeviceRegistration,
    BiometricConnection,
)

from adminapp.essl_service import (
    get_soap_registration,
    update_essl_employee_expiry,
    unblock_essl_user,
    block_essl_user,
)


# =====================================================
# GET BIOMETRIC ACCESS TARGET
# =====================================================

def get_biometric_access_target(*, member=None, staff=None):

    # -------------------------------------------------
    # Validate person type
    # -------------------------------------------------

    if (member is None) == (staff is None):

        raise ValueError(
            "Provide either a member or staff."
        )

    person = member if member is not None else staff

    # -------------------------------------------------
    # Validate tenant and branch
    # -------------------------------------------------

    if not person.tenant_id:

        raise ValueError(
            "Person is not assigned to a tenant."
        )

    if not person.branch_id:

        raise ValueError(
            "Person is not assigned to a branch."
        )

    if person.branch.tenant_id != person.tenant_id:

        raise ValueError(
            "Person branch does not belong to the tenant."
        )

    if not person.branch.is_active:

        raise ValueError(
            "The assigned branch is inactive."
        )

    if member is not None and member.is_deleted:

        raise ValueError(
            "Deleted members cannot use this access service."
        )

    # -------------------------------------------------
    # Find biometric mapping
    # -------------------------------------------------

    mappings = BiometricEmployeeMapping.objects.filter(
        tenant_id=person.tenant_id,
        is_active=True,
    )

    if member is not None:

        mappings = mappings.filter(
            member_id=member.pk,
            staff__isnull=True,
        )

    else:

        mappings = mappings.filter(
            staff_id=staff.pk,
            member__isnull=True,
        )

    matches = list(
        mappings.order_by("pk")[:2]
    )

    if not matches:

        raise ValueError(
            "No active biometric mapping found."
        )

    if len(matches) > 1:

        raise ValueError(
            "Multiple biometric mappings found."
        )

    mapping = matches[0]

    employee_code = str(
        mapping.essl_employee_code or ""
    ).strip()

    if not employee_code:

        raise ValueError(
            "Biometric employee code is missing."
        )

    # -------------------------------------------------
    # Find branch biometric device
    # -------------------------------------------------

    registration = get_soap_registration(
        tenant_id=person.tenant_id,
        branch_id=person.branch_id,
    )

    device = registration.device

    serial_number = str(
        device.serial_number or ""
    ).strip()

    if not serial_number:

        raise ValueError(
            "Biometric device serial number is missing."
        )

    # -------------------------------------------------
    # Return verified access target
    # -------------------------------------------------

    return {
        "person_type": (
            "member" if member is not None else "staff"
        ),
        "person_id": person.pk,
        "person_name": person.name,
        "tenant_id": person.tenant_id,
        "branch_id": person.branch_id,
        "mapping_id": mapping.pk,
        "employee_code": employee_code,
        "employee_name": mapping.essl_employee_name,
        "device_id": device.pk,
        "device_name": device.name,
        "serial_number": serial_number,
        "registration_id": registration.pk,
        "connection_id": registration.connection_id,
    }


# =====================================================
# LOCK BIOMETRIC ACCESS TARGET
# =====================================================

@contextmanager
def locked_member_access_target(
    member,
    *,
    expected_target=None
):

    with transaction.atomic():

        # -------------------------------------------------
        # Lock current member
        # -------------------------------------------------

        locked_member = Member.objects.select_for_update().get(
            pk=member.pk,
            tenant_id=member.tenant_id,
            is_deleted=False,
        )

        # -------------------------------------------------
        # Detect outdated member information
        # -------------------------------------------------

        protected_fields = [
            "tenant_id",
            "branch_id",
            "status",
            "expiry_date",
            "is_deleted",
            "is_paused",
            "due_amount",
        ]

        for field in protected_fields:

            if (
                getattr(locked_member, field)
                != getattr(member, field)
            ):

                raise RuntimeError(
                    "Member information changed before "
                    "biometric execution."
                )

        if not locked_member.branch_id:

            raise ValueError(
                "Person is not assigned to a branch."
            )

        # -------------------------------------------------
        # Lock active branch
        # -------------------------------------------------

        Branch.objects.select_for_update().get(
            pk=locked_member.branch_id,
            tenant_id=locked_member.tenant_id,
            is_active=True,
        )

        # -------------------------------------------------
        # Resolve current target
        # -------------------------------------------------

        target = get_biometric_access_target(
            member=locked_member
        )

        # -------------------------------------------------
        # Lock mapping
        # -------------------------------------------------

        BiometricEmployeeMapping.objects.select_for_update().get(
            pk=target["mapping_id"],
            tenant_id=target["tenant_id"],
            member_id=locked_member.pk,
            staff__isnull=True,
            is_active=True,
            essl_employee_code=target["employee_code"],
        )

        # -------------------------------------------------
        # Lock device registration
        # -------------------------------------------------

        registration = (
            DeviceRegistration.objects
            .select_for_update()
            .get(
                pk=target["registration_id"],
                device_id=target["device_id"],
                branch_id=target["branch_id"],
                connection_id=target["connection_id"],
                connection_type=(
                    DeviceRegistration.ConnectionType.ESSL_SOAP
                ),
            )
        )

        # -------------------------------------------------
        # Lock biometric device
        # -------------------------------------------------

        BiometricDevice.objects.select_for_update().get(
            pk=target["device_id"],
            tenant_id=target["tenant_id"],
            serial_number=target["serial_number"],
            is_active=True,
        )

        # -------------------------------------------------
        # Lock SOAP connection
        # -------------------------------------------------

        BiometricConnection.objects.select_for_update().get(
            pk=target["connection_id"],
            tenant_id=target["tenant_id"],
            connection_type=(
                BiometricConnection.ConnectionType.SOAP
            ),
            is_active=True,
        )

        # -------------------------------------------------
        # Resolve target again after acquiring locks
        # -------------------------------------------------

        verified_target = get_biometric_access_target(
            member=locked_member
        )

        if verified_target != target:

            raise RuntimeError(
                "Biometric target changed before execution."
            )

        # -------------------------------------------------
        # Validate previously confirmed target
        # -------------------------------------------------

        if expected_target is not None:

            identity_fields = [
                "tenant_id",
                "branch_id",
                "mapping_id",
                "employee_code",
                "employee_name",
                "device_id",
                "serial_number",
                "registration_id",
                "connection_id",
            ]

            for field in identity_fields:

                if (
                    field not in expected_target
                    or expected_target[field]
                    != verified_target[field]
                ):

                    raise RuntimeError(
                        "Confirmed biometric target has changed."
                    )

        # -------------------------------------------------
        # Resolve the locked registration
        # -------------------------------------------------

        verified_registration = get_soap_registration(
            tenant_id=target["tenant_id"],
            branch_id=target["branch_id"],
            device_id=target["device_id"],
        )

        if (
            verified_registration.pk != registration.pk
            or verified_registration.connection_id
            != target["connection_id"]
        ):

            raise RuntimeError(
                "Device registration changed before execution."
            )

        # -------------------------------------------------
        # Keep locks until execution completes
        # -------------------------------------------------

        yield verified_target, verified_registration


# =====================================================
# RESTORE RENEWED MEMBER ACCESS
# =====================================================


def sync_renewed_member_access(
    member,
    *,
    grace_days,
    allow_outstanding_dues,
    execute=False,
    expected_target=None
):

    # -------------------------------------------------
    # Validate membership status
    # -------------------------------------------------

    today = timezone.localdate(
        timezone=ZoneInfo("Asia/Kolkata")
    )

    if member.is_deleted:

        raise ValueError(
            "Deleted members cannot receive access."
        )

    if member.is_paused:

        raise ValueError(
            "Paused members cannot receive renewed access."
        )

    if member.status != "Active":

        raise ValueError(
            "Member must have an Active membership."
        )

    if not member.expiry_date or member.expiry_date < today:

        raise ValueError(
            "Member has no valid active membership."
        )

    # -------------------------------------------------
    # Validate access policy
    # -------------------------------------------------

    if type(grace_days) is not int or grace_days < 0:

        raise ValueError(
            "Invalid biometric access grace period."
        )

    if type(allow_outstanding_dues) is not bool:

        raise ValueError(
            "Payment access policy must be specified."
        )

    if type(execute) is not bool:

        raise ValueError(
            "Invalid biometric execution mode."
        )

    # -------------------------------------------------
    # Validate outstanding amount
    # -------------------------------------------------

    try:

        due_amount = Decimal(
            str(member.due_amount)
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

    # -------------------------------------------------
    # Full payment required for live restoration
    # -------------------------------------------------

    if due_amount > 0 and (
        execute or not allow_outstanding_dues
    ):

        raise ValueError(
            "Complete the full membership payment "
            "before restoring biometric access."
        )

    # -------------------------------------------------
    # Prevent accidental live execution
    # -------------------------------------------------

    if execute and not getattr(
        settings,
        "BIOMETRIC_ACCESS_SYNC_ENABLED",
        False
    ):

        raise RuntimeError(
            "Live biometric access synchronization "
            "is currently disabled."
        )

    if execute and not getattr(
        settings,
        "BIOMETRIC_DEVICE_WRITES_ENABLED",
        False
    ):

        raise RuntimeError(
            "Live biometric device writes are disabled."
        )

    # -------------------------------------------------
    # Calculate biometric expiry
    # -------------------------------------------------

    access_expiry_date = (
        member.expiry_date
        + timedelta(days=grace_days)
    )

    # -------------------------------------------------
    # Preview mode
    # No database writes or live device commands
    # -------------------------------------------------

    if not execute:

        target = get_biometric_access_target(
            member=member
        )

        return {
            "success": True,

            "mode": "preview",

            "member_id": member.pk,

            "member_name": member.name,

            "employee_code": target["employee_code"],

            "device_name": target["device_name"],

            "membership_expiry": (
                member.expiry_date.isoformat()
            ),

            "biometric_expiry": (
                access_expiry_date.isoformat()
            ),

            "payment_completed": (
                due_amount == Decimal("0.00")
            ),
        }

    # -------------------------------------------------
    # Lock biometric target for entire execution
    # LIVE DEVICE CHANGES WHEN ENABLED
    # -------------------------------------------------

    with locked_member_access_target(
        member,
        expected_target=expected_target,
    ) as (target, registration):

        # ---------------------------------------------
        # Validate verified biometric employee name
        # ---------------------------------------------

        expected_employee_name = str(
            target.get("employee_name") or ""
        ).strip()

        if not expected_employee_name:

            raise ValueError(
                "Verified biometric employee name is missing."
            )

        # ---------------------------------------------
        # Update employee expiry using verified identity
        # ---------------------------------------------

        expiry_result = update_essl_employee_expiry(
            employee_code=target["employee_code"],
            expiry_date=access_expiry_date,
            registration=registration,
            expected_employee_name=expected_employee_name,
        )

        # ---------------------------------------------
        # Restore access using SAME verified registration
        # Verify remote employee identity again
        # ---------------------------------------------

        unblock_result = unblock_essl_user(
            employee_code=target["employee_code"],
            serial_number=target["serial_number"],
            tenant_id=target["tenant_id"],
            registration=registration,
            expected_employee_name=expected_employee_name,
        )

        # ---------------------------------------------
        # Return synchronization result
        # ---------------------------------------------

        return {
            "success": True,

            "mode": "executed",

            "member_id": member.pk,

            "employee_code": target["employee_code"],

            "device_name": target["device_name"],

            "expiry_result": expiry_result,

            "unblock_result": unblock_result,

            "physical_access_verified": False,
        }


# =====================================================
# BLOCK EXPIRED MEMBER ACCESS
# =====================================================
def sync_blocked_member_access(
    member,
    *,
    grace_days,
    execute=False,
    expected_target=None
):

    # -------------------------------------------------
    # Validate member
    # -------------------------------------------------

    if member.is_deleted:

        raise ValueError(
            "Deleted members cannot use this blocking service."
        )

    if member.is_paused:

        raise ValueError(
            "Paused member requires separate access policy."
        )

    if member.status != "Blocked":

        raise ValueError(
            "Member status must be Blocked."
        )

    if not member.expiry_date:

        raise ValueError(
            "Member expiry date is missing."
        )

    # -------------------------------------------------
    # Validate grace period
    # -------------------------------------------------

    if type(grace_days) is not int or grace_days < 0:

        raise ValueError(
            "Invalid biometric access grace period."
        )

    if type(execute) is not bool:

        raise ValueError(
            "Invalid biometric execution mode."
        )

    today = timezone.localdate(
        timezone=ZoneInfo("Asia/Kolkata")
    )

    days_expired = (
        today - member.expiry_date
    ).days

    if days_expired <= grace_days:

        raise ValueError(
            "Member is still within the allowed "
            "membership grace period."
        )

    # -------------------------------------------------
    # Prevent accidental live execution
    # -------------------------------------------------

    if execute and not getattr(
        settings,
        "BIOMETRIC_ACCESS_SYNC_ENABLED",
        False
    ):

        raise RuntimeError(
            "Live biometric access synchronization "
            "is currently disabled."
        )

    if execute and not getattr(
        settings,
        "BIOMETRIC_DEVICE_WRITES_ENABLED",
        False
    ):

        raise RuntimeError(
            "Live biometric device writes are disabled."
        )

    # -------------------------------------------------
    # Preview mode
    # No database writes or live device commands
    # -------------------------------------------------

    if not execute:

        target = get_biometric_access_target(
            member=member
        )

        return {
            "success": True,
            "mode": "preview",
            "action": "block",
            "member_id": member.pk,
            "member_name": member.name,
            "employee_code": target["employee_code"],
            "device_name": target["device_name"],
            "days_expired": days_expired,
        }

    # -------------------------------------------------
    # Lock target for entire blocking operation
    # LIVE DEVICE COMMAND WHEN ENABLED
    # -------------------------------------------------

    with locked_member_access_target(
        member,
        expected_target=expected_target,
    ) as (target, registration):

        # ---------------------------------------------
        # Validate expected employee identity
        # ---------------------------------------------

        expected_employee_name = str(
            target.get("employee_name") or ""
        ).strip()

        if not expected_employee_name:

            raise ValueError(
                "Verified biometric employee name is missing. "
                "Blocking command cancelled."
            )

        # ---------------------------------------------
        # Block the verified biometric employee
        # Using the same locked registration
        # ---------------------------------------------

        block_result = block_essl_user(
            employee_code=target["employee_code"],
            serial_number=target["serial_number"],
            tenant_id=target["tenant_id"],
            registration=registration,
            expected_employee_name=expected_employee_name,
        )

        # ---------------------------------------------
        # Return synchronization result
        # ---------------------------------------------

        return {
            "success": True,
            "mode": "executed",
            "action": "block",
            "member_id": member.pk,
            "employee_code": target["employee_code"],
            "device_name": target["device_name"],
            "block_result": block_result,
            "physical_access_verified": False,
        }