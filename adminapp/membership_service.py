from django.db import transaction
from django.conf import settings
from adminapp.models import Member


def get_membership_grace_days():

    grace_days = getattr(
        settings,
        "MEMBERSHIP_GRACE_DAYS",
        7
    )

    if type(grace_days) is not int or grace_days < 0:

        raise ValueError(
            "Invalid membership grace period configuration."
        )

    return grace_days



def calculate_member_status(
    member,
    today,
    *,
    grace_days=None
):

    if grace_days is None:

        grace_days = get_membership_grace_days()

    # -------------------------------------------------
    # Paused member
    # -------------------------------------------------

    if member.is_paused:

        return "Paused"

    # -------------------------------------------------
    # Missing expiry date
    # Preserve existing behaviour
    # -------------------------------------------------

    if member.expiry_date is None:

        return "Active"

    # -------------------------------------------------
    # Active membership
    # -------------------------------------------------

    if member.expiry_date >= today:

        return "Active"

    # -------------------------------------------------
    # Expired or blocked membership
    # -------------------------------------------------

    days_expired = (
        today - member.expiry_date
    ).days

    if days_expired <= grace_days:

        return "Expired"

    return "Blocked"



def update_member_status(member, today, *, grace_days=None):

    # -------------------------------------------------
    # Calculate expected status
    # -------------------------------------------------

    expected_status = calculate_member_status(
        member,
        today,
        grace_days=grace_days,
    )

    # -------------------------------------------------
    # Avoid unnecessary database writes and locks
    # -------------------------------------------------

    if member.status == expected_status:

        return member.status

    # -------------------------------------------------
    # Recheck current database state before updating
    # -------------------------------------------------

    with transaction.atomic():

        locked_member = Member.objects.select_for_update().get(
            pk=member.pk,
            tenant_id=member.tenant_id,
            is_deleted=False,
        )

        # -------------------------------------------------
        # Recalculate using latest membership information
        # -------------------------------------------------

        current_status = calculate_member_status(
            locked_member,
            today,
            grace_days=grace_days,
        )

        # -------------------------------------------------
        # Save only when status actually changes
        # -------------------------------------------------

        if locked_member.status != current_status:

            locked_member.status = current_status

            locked_member.save(
                update_fields=["status"]
            )

        # -------------------------------------------------
        # Refresh original member for API response
        # -------------------------------------------------

        member.refresh_from_db()

        return member.status