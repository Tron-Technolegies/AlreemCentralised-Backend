from datetime import date
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from adminapp.models import (
    Tenant,
    Branch,
    Member,
    BiometricAccessSync,
)

from adminapp.biometric_access_service import (
    sync_blocked_member_access,
)


@override_settings(
    MEMBERSHIP_GRACE_DAYS=7,
    BIOMETRIC_ACCESS_QUEUE_ENABLED=False,
    BIOMETRIC_ACCESS_SYNC_ENABLED=False,
    BIOMETRIC_DEVICE_WRITES_ENABLED=False,
    BIOMETRIC_EMPLOYEE_REGISTRATION_ENABLED=False,
)
class BiometricBlockingQueueTests(TestCase):

    def setUp(self):

        # -------------------------------------------------
        # Mock current date
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.management.commands."
                "queue_blocked_members.timezone.localdate",
                return_value=date(2026, 12, 16),
            )
        )

        # -------------------------------------------------
        # Prevent live device communication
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
        # Mock biometric blocking preview
        # -------------------------------------------------

        self.mock_preview = self.enterContext(
            patch(
                "adminapp.management.commands."
                "queue_blocked_members."
                "sync_blocked_member_access"
            )
        )

        self.mock_preview.return_value = {
            "success": True,
            "mode": "preview",
            "employee_code": "TEST001",
            "device_name": "TEST DEVICE",
            "days_expired": 8,
        }

        # -------------------------------------------------
        # Create temporary test tenant
        # -------------------------------------------------

        self.tenant = Tenant.objects.create(
            name="Blocking Queue Test Gym",
            slug="blocking-queue-test-gym",
        )

        # -------------------------------------------------
        # Create temporary test branch
        # -------------------------------------------------

        self.branch = Branch.objects.create(
            tenant=self.tenant,
            name="Test Branch",
            location="Test Location",
            phone="9999999999",
            manager_name="Test Manager",
            capacity=100,
            is_active=True,
        )

        # -------------------------------------------------
        # Create temporary blocked member
        # -------------------------------------------------

        self.member = Member.objects.create(
            id="BLOCK_QUEUE_TEST_MEMBER",
            tenant=self.tenant,
            branch=self.branch,
            name="Blocking Queue Test Member",
            phone="9999999999",
            status="Blocked",
            expiry_date=date(2026, 12, 8),
            paid_amount=1500,
            due_amount=0,
            is_deleted=False,
            is_paused=False,
        )

    # -------------------------------------------------
    # Helper function
    # -------------------------------------------------

    def run_command(self, **options):

        output = StringIO()

        call_command(
            "queue_blocked_members",
            tenant_id=self.tenant.pk,
            stdout=output,
            **options,
        )

        return output.getvalue()

    # -------------------------------------------------
    # 1. Preview must not create database requests
    # -------------------------------------------------

    def test_preview_does_not_create_queue(self):

        output = self.run_command()

        self.assertIn(
            "PREVIEW MODE",
            output
        )

        self.assertIn(
            "New blocking requests ready: 1",
            output
        )

        self.assertFalse(
            BiometricAccessSync.objects.filter(
                member=self.member
            ).exists()
        )

        self.mock_preview.assert_called_once_with(
            self.member,
            grace_days=7,
            execute=False,
        )

    # -------------------------------------------------
    # 2. Disabled queue prevents apply mode
    # -------------------------------------------------

    def test_apply_rejected_when_queue_disabled(self):

        with self.assertRaises(CommandError):

            self.run_command(
                branch_id=self.branch.pk,
                member_id=self.member.pk,
                apply=True,
            )

        self.assertFalse(
            BiometricAccessSync.objects.filter(
                member=self.member
            ).exists()
        )

        self.mock_preview.assert_not_called()

    # -------------------------------------------------
    # 3. Bulk application must remain disabled
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True
    )
    def test_bulk_apply_rejected(self):

        with self.assertRaises(CommandError):

            self.run_command(
                apply=True
            )

        self.assertFalse(
            BiometricAccessSync.objects.filter(
                member=self.member
            ).exists()
        )

        self.mock_preview.assert_not_called()

    # -------------------------------------------------
    # 4. Controlled blocking queue creation
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True
    )
    def test_single_member_blocking_queue_created(self):

        output = self.run_command(
            branch_id=self.branch.pk,
            member_id=self.member.pk,
            apply=True,
        )

        sync = BiometricAccessSync.objects.get(
            member=self.member
        )

        self.assertEqual(
            sync.tenant_id,
            self.tenant.pk
        )

        self.assertEqual(
            sync.action,
            BiometricAccessSync.Action.BLOCK
        )

        self.assertEqual(
            sync.status,
            BiometricAccessSync.SyncStatus.PENDING
        )

        self.assertEqual(
            sync.expiry_date,
            self.member.expiry_date
        )

        self.assertEqual(
            sync.revision,
            1
        )

        self.assertEqual(
            sync.attempt_count,
            0
        )

        self.assertIn(
            "Blocking requests queued: 1",
            output
        )

        self.mock_preview.assert_called_once_with(
            self.member,
            grace_days=7,
            execute=False,
        )

    # -------------------------------------------------
    # 5. Prevent automatic reset of terminal failures
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True
    )
    def test_existing_terminal_request_preserved(self):

        sync = BiometricAccessSync.objects.create(
            tenant=self.tenant,
            member=self.member,
            action=BiometricAccessSync.Action.BLOCK,
            status=BiometricAccessSync.SyncStatus.FAILED,
            expiry_date=self.member.expiry_date,
            revision=1,
            attempt_count=5,
            next_attempt_at=None,
            last_error="Mock failure",
            last_attempt_at=timezone.now(),
        )

        output = self.run_command(
            branch_id=self.branch.pk,
            member_id=self.member.pk,
            apply=True,
        )

        sync.refresh_from_db()

        self.assertEqual(
            sync.status,
            BiometricAccessSync.SyncStatus.FAILED
        )

        self.assertEqual(
            sync.attempt_count,
            5
        )

        self.assertEqual(
            sync.revision,
            1
        )

        self.assertIsNone(
            sync.next_attempt_at
        )

        self.assertIn(
            "Existing blocking requests: 1",
            output
        )

        self.assertIn(
            "Blocking requests queued: 0",
            output
        )

        self.assertEqual(
            BiometricAccessSync.objects.filter(
                member=self.member
            ).count(),
            1
        )

    # -------------------------------------------------
    # 6. Member without branch must be skipped
    # -------------------------------------------------

    def test_unassigned_member_skipped(self):

        self.member.branch = None

        self.member.save(
            update_fields=["branch"]
        )

        # Use actual branch validation
        # HTTP communication remains mocked
        self.mock_preview.side_effect = (
            sync_blocked_member_access
        )

        output = self.run_command()

        self.assertIn(
            "Skipped members: 1",
            output
        )

        self.assertIn(
            "Person is not assigned to a branch.",
            output
        )

        self.assertFalse(
            BiometricAccessSync.objects.filter(
                member=self.member
            ).exists()
        )