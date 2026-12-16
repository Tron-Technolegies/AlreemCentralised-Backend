from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError

from django.test import TestCase, override_settings

from django.utils import timezone

from adminapp.models import (
    Tenant,
    Member,
    BiometricAccessSync,
)

from adminapp.biometric_access_service import (
    sync_renewed_member_access,
)


@override_settings(
    MEMBERSHIP_GRACE_DAYS=7,
    BIOMETRIC_ACCESS_QUEUE_ENABLED=False,
    BIOMETRIC_ACCESS_SYNC_ENABLED=False,
    BIOMETRIC_DEVICE_WRITES_ENABLED=False,
    BIOMETRIC_EMPLOYEE_REGISTRATION_ENABLED=False,
)
class BiometricRecoveryCommandTests(TestCase):

    def setUp(self):

        # -------------------------------------------------
        # Mock membership date
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.biometric_access_service."
                "timezone.localdate",
                return_value=date(2026, 12, 16),
            )
        )

        # -------------------------------------------------
        # Prevent live HTTP communication
        # -------------------------------------------------

        self.mock_http = self.enterContext(
            patch(
                "adminapp.essl_service.requests.post"
            )
        )

        self.addCleanup(
            self.mock_http.assert_not_called
        )

        # -------------------------------------------------
        # Mock biometric restoration preview
        # -------------------------------------------------

        self.mock_restore = self.enterContext(
            patch(
                "adminapp.management.commands."
                "recover_biometric_access."
                "sync_renewed_member_access"
            )
        )

        self.mock_restore.return_value = {
            "success": True,
            "mode": "preview",
            "employee_code": "TEST001",
            "device_name": "TEST DEVICE",
        }

        # -------------------------------------------------
        # Create temporary tenant
        # -------------------------------------------------

        self.tenant = Tenant.objects.create(
            name="Recovery Command Test Gym",
            slug="recovery-command-test-gym",
        )

        # -------------------------------------------------
        # Create temporary test member
        # -------------------------------------------------

        self.member = Member.objects.create(
            id="RECOVERY_COMMAND_TEST",
            tenant=self.tenant,
            name="Recovery Command Test Member",
            phone="9999999999",
            status="Active",
            expiry_date=date(2027, 1, 15),
            paid_amount=1500,
            due_amount=0,
            is_deleted=False,
            is_paused=False,
        )

        # -------------------------------------------------
        # Create terminal failed request
        # -------------------------------------------------

        self.sync = BiometricAccessSync.objects.create(
            tenant=self.tenant,
            member=self.member,
            action=BiometricAccessSync.Action.RESTORE,
            status=BiometricAccessSync.SyncStatus.FAILED,
            expiry_date=self.member.expiry_date,
            revision=1,
            attempt_count=5,
            last_error="Mock synchronization failure",
            last_attempt_at=timezone.now(),
            next_attempt_at=None,
        )

    # -------------------------------------------------
    # Helper function
    # -------------------------------------------------

    def run_command(
        self,
        revision=1,
        apply=False
    ):

        output = StringIO()

        call_command(
            "recover_biometric_access",
            tenant_id=self.tenant.pk,
            member_id=self.member.pk,
            revision=revision,
            apply=apply,
            stdout=output,
        )

        return output.getvalue()

    # -------------------------------------------------
    # 1. Recovery preview must not change database
    # -------------------------------------------------

    def test_recovery_preview(self):

        output = self.run_command()

        self.sync.refresh_from_db()

        self.assertIn(
            "Recovery eligibility: READY",
            output
        )

        self.assertIn(
            "Proposed revision: 2",
            output
        )

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.FAILED
        )

        self.assertEqual(
            self.sync.revision,
            1
        )

        self.assertEqual(
            self.sync.attempt_count,
            5
        )

        self.mock_restore.assert_called_once_with(
            self.member,
            grace_days=7,
            allow_outstanding_dues=False,
            execute=False,
        )

    # -------------------------------------------------
    # 2. Recovery rejected when queue disabled
    # -------------------------------------------------

    def test_recovery_apply_disabled(self):

        with self.assertRaises(CommandError):

            self.run_command(
                apply=True
            )

        self.sync.refresh_from_db()

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.FAILED
        )

        self.mock_restore.assert_not_called()

    # -------------------------------------------------
    # 3. Successful controlled recovery
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True
    )
    def test_successful_recovery(self):

        output = self.run_command(
            apply=True
        )

        self.sync.refresh_from_db()

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.PENDING
        )

        self.assertEqual(
            self.sync.revision,
            2
        )

        self.assertEqual(
            self.sync.attempt_count,
            0
        )

        self.assertEqual(
            self.sync.last_error,
            ""
        )

        self.assertIsNotNone(
            self.sync.next_attempt_at
        )

        self.assertIn(
            "Recovery completed",
            output
        )

        self.assertEqual(
            BiometricAccessSync.objects.filter(
                member=self.member
            ).count(),
            1
        )

    # -------------------------------------------------
    # 4. Reject outdated revision
    # -------------------------------------------------

    def test_outdated_revision_rejected(self):

        self.sync.revision = 2

        self.sync.save(
            update_fields=["revision"]
        )

        with self.assertRaises(CommandError):

            self.run_command(
                revision=1
            )

        self.sync.refresh_from_db()

        self.assertEqual(
            self.sync.revision,
            2
        )

        self.mock_restore.assert_not_called()

    # -------------------------------------------------
    # 5. Reject recovery of pending request
    # -------------------------------------------------

    def test_pending_request_recovery_rejected(self):

        self.sync.status = (
            BiometricAccessSync.SyncStatus.PENDING
        )

        self.sync.attempt_count = 0

        self.sync.next_attempt_at = timezone.now()

        self.sync.save()

        with self.assertRaises(CommandError):

            self.run_command()

        self.mock_restore.assert_not_called()

    # -------------------------------------------------
    # 6. Preserve scheduled automatic retry
    # -------------------------------------------------

    def test_scheduled_retry_recovery_rejected(self):

        retry_time = (
            timezone.now() + timedelta(minutes=5)
        )

        self.sync.attempt_count = 2

        self.sync.next_attempt_at = retry_time

        self.sync.save()

        with self.assertRaises(CommandError):

            self.run_command()

        self.sync.refresh_from_db()

        self.assertEqual(
            self.sync.next_attempt_at,
            retry_time
        )

        self.assertEqual(
            self.sync.attempt_count,
            2
        )

        self.mock_restore.assert_not_called()

    # -------------------------------------------------
    # 7. Recovery rejected when payment outstanding
    # -------------------------------------------------

    def test_unpaid_member_recovery_rejected(self):

        self.member.due_amount = 500

        self.member.save(
            update_fields=["due_amount"]
        )

        # Execute real payment validation
        # HTTP communication remains mocked
        self.mock_restore.side_effect = (
            sync_renewed_member_access
        )

        with self.assertRaises(CommandError):

            self.run_command()

        self.sync.refresh_from_db()

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.FAILED
        )

        self.assertEqual(
            self.sync.revision,
            1
        )

        self.assertEqual(
            self.sync.attempt_count,
            5
        )