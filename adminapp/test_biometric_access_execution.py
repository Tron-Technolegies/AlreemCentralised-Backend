from datetime import date, timedelta
from unittest.mock import patch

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

from adminapp.biometric_access_worker import (
    process_biometric_access_request,
    MAX_SYNC_ATTEMPTS,
)


@override_settings(
    MEMBERSHIP_GRACE_DAYS=7,
    BIOMETRIC_ACCESS_QUEUE_ENABLED=True,
    BIOMETRIC_ACCESS_SYNC_ENABLED=True,
    BIOMETRIC_DEVICE_WRITES_ENABLED=True,
    BIOMETRIC_EMPLOYEE_REGISTRATION_ENABLED=False,
)
class BiometricAccessExecutionTests(TestCase):

    def setUp(self):

        # -------------------------------------------------
        # Mock all device communication
        # -------------------------------------------------

        self.mock_restore = self.enterContext(
            patch(
                "adminapp.biometric_access_worker."
                "sync_renewed_member_access"
            )
        )

        self.mock_block = self.enterContext(
            patch(
                "adminapp.biometric_access_worker."
                "sync_blocked_member_access"
            )
        )

        self.mock_http = self.enterContext(
            patch(
                "adminapp.essl_service.requests.post"
            )
        )

        self.addCleanup(
            self.mock_http.assert_not_called
        )

        # -------------------------------------------------
        # Mock current membership date
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.biometric_access_worker."
                "timezone.localdate",
                return_value=date(2026, 12, 16),
            )
        )

        # -------------------------------------------------
        # Create temporary test tenant
        # -------------------------------------------------

        self.tenant = Tenant.objects.create(
            name="Worker Test Gym",
            slug="worker-test-gym",
        )

        # -------------------------------------------------
        # Create temporary test member
        # -------------------------------------------------

        self.member = Member.objects.create(
            id="WORKER_TEST_MEMBER",
            tenant=self.tenant,
            name="Worker Test Member",
            phone="9999999999",
            status="Active",
            expiry_date=date(2027, 1, 15),
            paid_amount=1500,
            due_amount=0,
            is_deleted=False,
            is_paused=False,
        )

        # -------------------------------------------------
        # Create pending synchronization request
        # -------------------------------------------------

        self.sync = BiometricAccessSync.objects.create(
            tenant=self.tenant,
            member=self.member,
            action=BiometricAccessSync.Action.RESTORE,
            status=BiometricAccessSync.SyncStatus.PENDING,
            expiry_date=self.member.expiry_date,
            revision=1,
            attempt_count=0,
            next_attempt_at=(
                timezone.now() - timedelta(seconds=1)
            ),
        )

        # -------------------------------------------------
        # Successful mock biometric responses
        # -------------------------------------------------

        self.mock_restore.return_value = {
            "success": True,
            "mode": "executed",
            "physical_access_verified": False,
        }

        self.mock_block.return_value = {
            "success": True,
            "mode": "executed",
            "physical_access_verified": False,
        }

    # -------------------------------------------------
    # Helper function
    # -------------------------------------------------

    def process_request(self, revision=None):

        return process_biometric_access_request(
            sync_id=self.sync.pk,
            tenant_id=self.tenant.pk,
            expected_revision=(
                self.sync.revision
                if revision is None
                else revision
            ),
            execute=True,
        )

    # -------------------------------------------------
    # 1. Explicit execution must be required
    # -------------------------------------------------

    def test_execution_requires_explicit_permission(self):

        with self.assertRaises(RuntimeError):

            process_biometric_access_request(
                sync_id=self.sync.pk,
                tenant_id=self.tenant.pk,
                expected_revision=1,
                execute=False,
            )

        self.sync.refresh_from_db()

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.PENDING
        )

        self.assertEqual(
            self.sync.attempt_count,
            0
        )

        self.mock_restore.assert_not_called()
        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # 2. Disabled live execution prevents processing
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_DEVICE_WRITES_ENABLED=False
    )
    def test_disabled_execution_prevents_processing(self):

        with self.assertRaises(RuntimeError):

            self.process_request()

        self.sync.refresh_from_db()

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.PENDING
        )

        self.assertEqual(
            self.sync.attempt_count,
            0
        )

        self.mock_restore.assert_not_called()
        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # 3. Successful restoration
    # -------------------------------------------------

    def test_successful_restore(self):

        result = self.process_request()

        self.sync.refresh_from_db()

        self.assertTrue(result["success"])

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.SERVER_CONFIRMED
        )

        self.assertEqual(
            self.sync.attempt_count,
            1
        )

        self.assertIsNotNone(
            self.sync.server_confirmed_at
        )

        self.assertIsNone(
            self.sync.next_attempt_at
        )

        self.assertIsNone(
            self.sync.physical_verified_at
        )

        self.assertFalse(
            result["physical_access_verified"]
        )

        self.mock_restore.assert_called_once_with(
            self.member,
            grace_days=7,
            allow_outstanding_dues=False,
            execute=True,
        )

        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # 4. Successful biometric blocking
    # -------------------------------------------------

    def test_successful_block(self):

        self.member.status = "Blocked"

        self.member.expiry_date = date(
            2026, 12, 8
        )

        self.member.save(update_fields=[
            "status",
            "expiry_date",
        ])

        self.sync.action = (
            BiometricAccessSync.Action.BLOCK
        )

        self.sync.expiry_date = (
            self.member.expiry_date
        )

        self.sync.save(update_fields=[
            "action",
            "expiry_date",
        ])

        result = self.process_request()

        self.sync.refresh_from_db()

        self.assertTrue(
            result["success"]
        )

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.SERVER_CONFIRMED
        )

        self.mock_block.assert_called_once_with(
            self.member,
            grace_days=7,
            execute=True,
        )

        self.mock_restore.assert_not_called()

    # -------------------------------------------------
    # 5. Prevent outdated revision execution
    # -------------------------------------------------

    def test_outdated_revision_rejected(self):

        self.sync.revision = 2

        self.sync.save(
            update_fields=["revision"]
        )

        result = self.process_request(
            revision=1
        )

        self.sync.refresh_from_db()

        self.assertFalse(
            result["success"]
        )

        self.assertEqual(
            result["status"],
            "outdated_revision"
        )

        self.assertEqual(
            self.sync.attempt_count,
            0
        )

        self.mock_restore.assert_not_called()
        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # 6. Prevent outdated expiry synchronization
    # -------------------------------------------------

    def test_outdated_expiry_skipped(self):

        self.member.expiry_date = date(
            2027, 2, 15
        )

        self.member.save(
            update_fields=["expiry_date"]
        )

        result = self.process_request()

        self.sync.refresh_from_db()

        self.assertFalse(
            result["success"]
        )

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.SKIPPED
        )

        self.assertIsNone(
            self.sync.next_attempt_at
        )

        self.mock_restore.assert_not_called()
        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # 7. Prevent restoration when fees become unpaid
    # -------------------------------------------------

    def test_unpaid_member_cannot_be_restored(self):

        self.member.due_amount = 500

        self.member.save(
            update_fields=["due_amount"]
        )

        # Use real validation while keeping HTTP mocked
        self.mock_restore.side_effect = (
            sync_renewed_member_access
        )

        with patch(
            "adminapp.biometric_access_service."
            "get_biometric_access_target"
        ) as mock_target:

            result = self.process_request()

        self.sync.refresh_from_db()

        self.assertFalse(
            result["success"]
        )

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.FAILED
        )

        self.assertIn(
            "full membership payment",
            self.sync.last_error
        )

        mock_target.assert_not_called()

        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # 8. Failed synchronization schedules retry
    # -------------------------------------------------

    def test_failed_sync_schedules_retry(self):

        self.mock_restore.side_effect = RuntimeError(
            "Mock communication failure"
        )

        result = self.process_request()

        self.sync.refresh_from_db()

        self.assertFalse(
            result["success"]
        )

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.FAILED
        )

        self.assertEqual(
            self.sync.attempt_count,
            1
        )

        self.assertIsNotNone(
            self.sync.next_attempt_at
        )

        self.assertGreater(
            self.sync.next_attempt_at,
            self.sync.last_attempt_at
        )

        self.assertIsNone(
            self.sync.server_confirmed_at
        )

    # -------------------------------------------------
    # 9. Do not process before scheduled retry time
    # -------------------------------------------------

    def test_future_retry_not_processed(self):

        self.sync.status = (
            BiometricAccessSync.SyncStatus.FAILED
        )

        self.sync.attempt_count = 1

        self.sync.next_attempt_at = (
            timezone.now() + timedelta(minutes=5)
        )

        self.sync.save(update_fields=[
            "status",
            "attempt_count",
            "next_attempt_at",
        ])

        result = self.process_request()

        self.sync.refresh_from_db()

        self.assertEqual(
            result["status"],
            "not_due"
        )

        self.assertEqual(
            self.sync.attempt_count,
            1
        )

        self.mock_restore.assert_not_called()
        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # 10. Stop automatic retries after five failures
    # -------------------------------------------------

    def test_maximum_retry_attempts(self):

        self.mock_restore.side_effect = RuntimeError(
            "Mock communication failure"
        )

        for attempt in range(
            1,
            MAX_SYNC_ATTEMPTS + 1
        ):

            # Simulate retry time arriving
            self.sync.next_attempt_at = (
                timezone.now() - timedelta(seconds=1)
            )

            self.sync.save(
                update_fields=["next_attempt_at"]
            )

            result = self.process_request()

            self.sync.refresh_from_db()

            self.assertFalse(
                result["success"]
            )

            self.assertEqual(
                self.sync.attempt_count,
                attempt
            )

            self.assertEqual(
                self.sync.status,
                BiometricAccessSync.SyncStatus.FAILED
            )

        self.assertEqual(
            self.sync.attempt_count,
            MAX_SYNC_ATTEMPTS
        )

        self.assertIsNone(
            self.sync.next_attempt_at
        )

        # Further automatic execution must not occur
        self.process_request()

        self.assertEqual(
            self.mock_restore.call_count,
            MAX_SYNC_ATTEMPTS
        )