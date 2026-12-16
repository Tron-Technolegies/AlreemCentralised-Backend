from datetime import date, timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from adminapp.models import (
    Tenant,
    Member,
    BiometricAccessSync,
)

from adminapp.biometric_access_queue import (
    queue_member_access,
)


@override_settings(
    MEMBERSHIP_GRACE_DAYS=7,
    BIOMETRIC_ACCESS_QUEUE_ENABLED=False,
    BIOMETRIC_ACCESS_SYNC_ENABLED=False,
    BIOMETRIC_DEVICE_WRITES_ENABLED=False,
    BIOMETRIC_EMPLOYEE_REGISTRATION_ENABLED=False,
)
class BiometricAccessRecoveryTests(TestCase):

    def setUp(self):

        # -------------------------------------------------
        # Mock membership date
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.biometric_access_queue.timezone.localdate",
                return_value=date(2026, 12, 16),
            )
        )

        # -------------------------------------------------
        # Prevent live HTTP requests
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
        # Create temporary test tenant
        # -------------------------------------------------

        self.tenant = Tenant.objects.create(
            name="Recovery Test Gym",
            slug="recovery-test-gym",
        )

        # -------------------------------------------------
        # Create temporary test member
        # -------------------------------------------------

        self.member = Member.objects.create(
            id="RECOVERY_TEST_MEMBER",
            tenant=self.tenant,
            name="Recovery Test Member",
            phone="9999999999",
            status="Active",
            expiry_date=date(2027, 1, 15),
            paid_amount=1500,
            due_amount=0,
            is_deleted=False,
            is_paused=False,
        )

        # -------------------------------------------------
        # Create initial synchronization record
        # -------------------------------------------------

        self.sync = BiometricAccessSync.objects.create(
            tenant=self.tenant,
            member=self.member,
            action=BiometricAccessSync.Action.RESTORE,
            status=BiometricAccessSync.SyncStatus.PENDING,
            expiry_date=self.member.expiry_date,
            revision=1,
            attempt_count=0,
            next_attempt_at=timezone.now(),
        )

    # -------------------------------------------------
    # Helper function
    # -------------------------------------------------

    def queue_restore(self):

        return queue_member_access(
            self.member,
            action=BiometricAccessSync.Action.RESTORE,
        )

    # -------------------------------------------------
    # 1. Recover request after maximum retry attempts
    # -------------------------------------------------

    def test_terminal_failed_request_recovered(self):

        self.sync.status = (
            BiometricAccessSync.SyncStatus.FAILED
        )

        self.sync.attempt_count = 5

        self.sync.last_error = "Mock communication failure"

        self.sync.last_attempt_at = timezone.now()

        self.sync.next_attempt_at = None

        self.sync.save()

        result = self.queue_restore()

        self.sync.refresh_from_db()

        self.assertEqual(
            result.pk,
            self.sync.pk
        )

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

        self.assertIsNone(
            self.sync.last_attempt_at
        )

        self.assertIsNotNone(
            self.sync.next_attempt_at
        )

        self.assertIsNone(
            self.sync.server_confirmed_at
        )

        self.assertIsNone(
            self.sync.physical_verified_at
        )

        self.assertEqual(
            BiometricAccessSync.objects.filter(
                member=self.member
            ).count(),
            1
        )

    # -------------------------------------------------
    # 2. Recover previously skipped request
    # -------------------------------------------------

    def test_skipped_request_recovered(self):

        self.sync.status = (
            BiometricAccessSync.SyncStatus.SKIPPED
        )

        self.sync.last_error = (
            "Previous membership condition prevented access."
        )

        self.sync.next_attempt_at = None

        self.sync.save()

        result = self.queue_restore()

        self.sync.refresh_from_db()

        self.assertEqual(
            result.pk,
            self.sync.pk
        )

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.PENDING
        )

        self.assertEqual(
            self.sync.revision,
            2
        )

        self.assertEqual(
            self.sync.last_error,
            ""
        )

        self.assertIsNotNone(
            self.sync.next_attempt_at
        )

    # -------------------------------------------------
    # 3. Preserve scheduled retry
    # -------------------------------------------------

    def test_scheduled_retry_preserved(self):

        next_retry = (
            timezone.now()
            + timedelta(minutes=5)
        )

        self.sync.status = (
            BiometricAccessSync.SyncStatus.FAILED
        )

        self.sync.attempt_count = 2

        self.sync.next_attempt_at = next_retry

        self.sync.last_error = "Temporary failure"

        self.sync.save()

        result = self.queue_restore()

        self.sync.refresh_from_db()

        self.assertEqual(
            result.pk,
            self.sync.pk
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
            2
        )

        self.assertEqual(
            self.sync.next_attempt_at,
            next_retry
        )

        self.assertEqual(
            self.sync.last_error,
            "Temporary failure"
        )

    # -------------------------------------------------
    # 4. Preserve server-confirmed request
    # -------------------------------------------------

    def test_server_confirmed_request_preserved(self):

        confirmed_at = timezone.now()

        self.sync.status = (
            BiometricAccessSync.SyncStatus.SERVER_CONFIRMED
        )

        self.sync.attempt_count = 1

        self.sync.server_confirmed_at = confirmed_at

        self.sync.next_attempt_at = None

        self.sync.save()

        result = self.queue_restore()

        self.sync.refresh_from_db()

        self.assertEqual(
            result.pk,
            self.sync.pk
        )

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.SERVER_CONFIRMED
        )

        self.assertEqual(
            self.sync.revision,
            1
        )

        self.assertEqual(
            self.sync.server_confirmed_at,
            confirmed_at
        )

    # -------------------------------------------------
    # 5. Preserve currently processing request
    # -------------------------------------------------

    def test_processing_request_preserved(self):

        self.sync.status = (
            BiometricAccessSync.SyncStatus.PROCESSING
        )

        self.sync.attempt_count = 1

        self.sync.save()

        result = self.queue_restore()

        self.sync.refresh_from_db()

        self.assertEqual(
            result.pk,
            self.sync.pk
        )

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.PROCESSING
        )

        self.assertEqual(
            self.sync.revision,
            1
        )

        self.assertEqual(
            self.sync.attempt_count,
            1
        )

    # -------------------------------------------------
    # 6. Unpaid members cannot recover restoration request
    # -------------------------------------------------

    def test_unpaid_member_cannot_recover_request(self):

        self.sync.status = (
            BiometricAccessSync.SyncStatus.FAILED
        )

        self.sync.attempt_count = 5

        self.sync.next_attempt_at = None

        self.sync.save()

        self.member.due_amount = 500

        self.member.save(
            update_fields=["due_amount"]
        )

        with self.assertRaises(ValueError):

            self.queue_restore()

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

        self.assertIsNone(
            self.sync.next_attempt_at
        )