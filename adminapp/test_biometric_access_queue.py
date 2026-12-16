from datetime import date
from unittest.mock import patch

from django.test import TestCase, override_settings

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
    BIOMETRIC_ACCESS_SYNC_ENABLED=False,
    BIOMETRIC_EMPLOYEE_REGISTRATION_ENABLED=False,
    BIOMETRIC_DEVICE_WRITES_ENABLED=False,
)
class BiometricAccessQueueTests(TestCase):

    def setUp(self):

        # -------------------------------------------------
        # Prevent live SOAP communication during tests
        # -------------------------------------------------

        soap_patch = patch(
            "adminapp.essl_service.requests.post",
            side_effect=AssertionError(
                "Live SOAP communication is not allowed."
            ),
        )

        soap_patch.start()

        self.addCleanup(soap_patch.stop)

        # -------------------------------------------------
        # Set fixed current date
        # -------------------------------------------------

        date_patch = patch(
            "adminapp.biometric_access_queue.timezone.localdate",
            return_value=date(2026, 12, 16),
        )

        date_patch.start()

        self.addCleanup(date_patch.stop)

        # -------------------------------------------------
        # Create temporary test tenant and member
        # -------------------------------------------------

        self.tenant = Tenant.objects.create(
            name="Biometric Test Tenant",
            slug="biometric-test-tenant",
        )

        self.member = Member.objects.create(
            id="BIOMETRIC_TEST_MEMBER",
            tenant=self.tenant,
            name="Test Member",
            phone="9000000000",
            status="Blocked",
            expiry_date=date(2026, 12, 8),
            is_paused=False,
            is_deleted=False,
        )

    # -------------------------------------------------
    # Test pending block request
    # -------------------------------------------------

    def test_create_pending_block_request(self):

        sync = queue_member_access(
            self.member,
            action=BiometricAccessSync.Action.BLOCK,
        )

        self.assertEqual(
            sync.action,
            BiometricAccessSync.Action.BLOCK
        )

        self.assertEqual(
            sync.status,
            BiometricAccessSync.SyncStatus.PENDING
        )

        self.assertEqual(sync.revision, 1)

        self.assertEqual(
            BiometricAccessSync.objects.count(),
            1
        )

    # -------------------------------------------------
    # Test duplicate request prevention
    # -------------------------------------------------

    def test_duplicate_block_request(self):

        first = queue_member_access(
            self.member,
            action=BiometricAccessSync.Action.BLOCK,
        )

        second = queue_member_access(
            self.member,
            action=BiometricAccessSync.Action.BLOCK,
        )

        self.assertEqual(
            first.pk,
            second.pk
        )

        self.assertEqual(
            second.revision,
            1
        )

        self.assertEqual(
            BiometricAccessSync.objects.count(),
            1
        )

    # -------------------------------------------------
    # Test renewal replacing previous blocking request
    # -------------------------------------------------

    def test_renewal_replaces_blocking_request(self):

        first = queue_member_access(
            self.member,
            action=BiometricAccessSync.Action.BLOCK,
        )

        # Simulate membership renewal in test database

        self.member.expiry_date = date(
            2027, 1, 7
        )

        self.member.status = "Active"

        self.member.save(update_fields=[
            "expiry_date",
            "status",
        ])

        updated = queue_member_access(
            self.member,
            action=BiometricAccessSync.Action.RESTORE,
        )

        self.assertEqual(
            first.pk,
            updated.pk
        )

        self.assertEqual(
            updated.action,
            BiometricAccessSync.Action.RESTORE
        )

        self.assertEqual(
            updated.status,
            BiometricAccessSync.SyncStatus.PENDING
        )

        self.assertEqual(
            updated.revision,
            2
        )

        self.assertEqual(
            updated.expiry_date,
            date(2027, 1, 7)
        )

        self.assertEqual(
            BiometricAccessSync.objects.count(),
            1
        )

    # -------------------------------------------------
    # Test blocked member access protection
    # -------------------------------------------------

    def test_blocked_member_cannot_restore_access(self):

        with self.assertRaises(ValueError):

            queue_member_access(
                self.member,
                action=BiometricAccessSync.Action.RESTORE,
            )

        self.assertEqual(
            BiometricAccessSync.objects.count(),
            0
        )