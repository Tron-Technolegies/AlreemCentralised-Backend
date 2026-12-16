from datetime import date
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from adminapp.models import BiometricAccessSync


@override_settings(
    MEMBERSHIP_GRACE_DAYS=7,
    BIOMETRIC_ACCESS_QUEUE_ENABLED=False,
    BIOMETRIC_ACCESS_SYNC_ENABLED=False,
    BIOMETRIC_DEVICE_WRITES_ENABLED=False,
    BIOMETRIC_EMPLOYEE_REGISTRATION_ENABLED=False,
)
class BiometricAccessWorkerTests(SimpleTestCase):

    def setUp(self):

        self.command_path = (
            "adminapp.management.commands."
            "process_biometric_access_queue"
        )

        # -------------------------------------------------
        # Mock current membership date
        # -------------------------------------------------

        self.enterContext(
            patch(
                f"{self.command_path}.timezone.localdate",
                return_value=date(2026, 12, 16),
            )
        )

        # -------------------------------------------------
        # Mock tenant validation
        # -------------------------------------------------

        mock_tenant = self.enterContext(
            patch(
                f"{self.command_path}.Tenant.objects.filter"
            )
        )

        mock_tenant.return_value.exists.return_value = True

        # -------------------------------------------------
        # Mock queue database query
        # -------------------------------------------------

        self.mock_queue = self.enterContext(
            patch(
                f"{self.command_path}."
                "BiometricAccessSync.objects.filter"
            )
        )

        self.queryset = (
            self.mock_queue.return_value
            .select_related.return_value
            .order_by.return_value
        )

        # -------------------------------------------------
        # Mock biometric services
        # -------------------------------------------------

        self.mock_restore = self.enterContext(
            patch(
                f"{self.command_path}."
                "sync_renewed_member_access"
            )
        )

        self.mock_block = self.enterContext(
            patch(
                f"{self.command_path}."
                "sync_blocked_member_access"
            )
        )

        # Prevent real HTTP requests
        self.mock_http = self.enterContext(
            patch("adminapp.essl_service.requests.post")
        )

        # -------------------------------------------------
        # Test member
        # -------------------------------------------------

        self.member = SimpleNamespace(
            pk="TEST_MEMBER",
            name="TEST MEMBER",
            tenant_id=1,
            status="Active",
            expiry_date=date(2027, 1, 15),
            due_amount=0,
            is_deleted=False,
            is_paused=False,
        )

        # -------------------------------------------------
        # Test synchronization request
        # -------------------------------------------------

        self.sync = SimpleNamespace(
            pk=1,
            tenant_id=1,
            member=self.member,
            member_id=self.member.pk,
            action=BiometricAccessSync.Action.RESTORE,
            expiry_date=self.member.expiry_date,
            status=BiometricAccessSync.SyncStatus.PENDING,
            revision=1,
        )

    # -------------------------------------------------
    # Helper function
    # -------------------------------------------------

    def run_worker(self, requests):

        self.queryset.__getitem__.return_value = requests

        output = StringIO()

        call_command(
            "process_biometric_access_queue",
            "--tenant-id",
            "1",
            stdout=output,
        )

        self.mock_http.assert_not_called()

        return output.getvalue()

    # -------------------------------------------------
    # Test empty queue
    # -------------------------------------------------

    def test_empty_queue(self):

        output = self.run_worker([])

        self.assertIn(
            "Requests checked: 0",
            output
        )

        self.mock_restore.assert_not_called()

        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # Test access restoration preview
    # -------------------------------------------------

    def test_restore_preview(self):

        self.mock_restore.return_value = {
            "success": True,
            "mode": "preview",
            "employee_code": "TEST001",
            "device_name": "TEST DEVICE",
            "biometric_expiry": "2027-01-22",
        }

        output = self.run_worker([self.sync])

        self.assertIn(
            "Access restoration ready: 1",
            output
        )

        self.mock_restore.assert_called_once_with(
            self.member,
            grace_days=7,
            allow_outstanding_dues=False,
            execute=False,
        )

        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # Test biometric blocking preview
    # -------------------------------------------------

    def test_block_preview(self):

        self.member.status = "Blocked"

        self.member.expiry_date = date(
            2026, 12, 8
        )

        self.sync.action = (
            BiometricAccessSync.Action.BLOCK
        )

        self.sync.expiry_date = (
            self.member.expiry_date
        )

        self.mock_block.return_value = {
            "success": True,
            "mode": "preview",
            "employee_code": "TEST001",
            "device_name": "TEST DEVICE",
        }

        output = self.run_worker([self.sync])

        self.assertIn(
            "Biometric blocking ready: 1",
            output
        )

        self.mock_block.assert_called_once_with(
            self.member,
            grace_days=7,
            execute=False,
        )

        self.mock_restore.assert_not_called()

    # -------------------------------------------------
    # Test outdated synchronization protection
    # -------------------------------------------------

    def test_outdated_request_skipped(self):

        self.sync.expiry_date = date(
            2026, 12, 1
        )

        output = self.run_worker([self.sync])

        self.assertIn(
            "Outdated synchronization request.",
            output
        )

        self.assertIn(
            "Skipped requests: 1",
            output
        )

        self.mock_restore.assert_not_called()

        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # Test cross-tenant protection
    # -------------------------------------------------

    def test_tenant_mismatch_skipped(self):

        self.member.tenant_id = 2

        output = self.run_worker([self.sync])

        self.assertIn(
            "Member and synchronization tenant mismatch.",
            output
        )

        self.assertIn(
            "Skipped requests: 1",
            output
        )

        self.mock_restore.assert_not_called()

        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # Test unavailable biometric mapping
    # -------------------------------------------------

    def test_missing_mapping_skipped(self):

        self.mock_restore.side_effect = ValueError(
            "No active biometric mapping found."
        )

        output = self.run_worker([self.sync])

        self.assertIn(
            "No active biometric mapping found.",
            output
        )

        self.assertIn(
            "Skipped requests: 1",
            output
        )

        self.mock_block.assert_not_called()