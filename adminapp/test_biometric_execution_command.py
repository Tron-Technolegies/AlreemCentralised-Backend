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


@override_settings(
    MEMBERSHIP_GRACE_DAYS=7,
    BIOMETRIC_ACCESS_QUEUE_ENABLED=False,
    BIOMETRIC_ACCESS_SYNC_ENABLED=False,
    BIOMETRIC_DEVICE_WRITES_ENABLED=False,
    BIOMETRIC_EMPLOYEE_REGISTRATION_ENABLED=False,
)
class BiometricExecutionCommandTests(TestCase):

    def setUp(self):

        command_path = (
            "adminapp.management.commands."
            "execute_biometric_access"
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
        # Mock biometric target
        # -------------------------------------------------

        self.mock_target = self.enterContext(
            patch(
                f"{command_path}.get_biometric_access_target"
            )
        )

        self.mock_target.return_value = {
            "employee_code": "TEST001",
            "device_name": "TEST DEVICE",
            "serial_number": "TEST_SERIAL",
        }

        # -------------------------------------------------
        # Mock restoration preview
        # -------------------------------------------------

        self.mock_preview = self.enterContext(
            patch(
                f"{command_path}.sync_renewed_member_access"
            )
        )

        self.mock_preview.return_value = {
            "success": True,
            "mode": "preview",
            "employee_code": "TEST001",
            "device_name": "TEST DEVICE",
            "biometric_expiry": "2027-01-22",
        }

        # -------------------------------------------------
        # Mock actual execution service
        # -------------------------------------------------

        self.mock_execute = self.enterContext(
            patch(
                f"{command_path}."
                "process_biometric_access_request"
            )
        )

        self.mock_execute.return_value = {
            "success": True,
            "status": "SERVER_CONFIRMED",
            "physical_access_verified": False,
        }

        # -------------------------------------------------
        # Create temporary test tenant
        # -------------------------------------------------

        self.tenant = Tenant.objects.create(
            name="Execution Command Test Gym",
            slug="execution-command-test-gym",
        )

        # -------------------------------------------------
        # Create temporary test branch
        # -------------------------------------------------

        self.branch = Branch.objects.create(
            tenant=self.tenant,
            name="Test Branch",
            location="Test Location",
            manager_name="Test Manager",
            phone="9999999999",
            capacity=100,
            is_active=True,
        )

        # -------------------------------------------------
        # Create temporary test member
        # -------------------------------------------------

        self.member = Member.objects.create(
            id="EXECUTION_COMMAND_TEST",
            tenant=self.tenant,
            branch=self.branch,
            name="Execution Command Test Member",
            phone="9999999999",
            status="Active",
            expiry_date=date(2027, 1, 15),
            paid_amount=1500,
            due_amount=0,
            is_deleted=False,
            is_paused=False,
        )

        # -------------------------------------------------
        # Create temporary synchronization request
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

    def run_command(self, **overrides):

        output = StringIO()

        options = {
            "tenant_id": self.tenant.pk,
            "branch_id": self.branch.pk,
            "member_id": self.member.pk,
            "sync_id": self.sync.pk,
            "revision": 1,
            "stdout": output,
        }

        options.update(overrides)

        call_command(
            "execute_biometric_access",
            **options
        )

        return output.getvalue()

    # -------------------------------------------------
    # 1. Preview must not execute device commands
    # -------------------------------------------------

    def test_preview_does_not_execute(self):

        output = self.run_command()

        self.assertIn(
            "PREVIEW MODE",
            output
        )

        self.assertIn(
            "eSSL ID: TEST001",
            output
        )

        self.assertIn(
            "Serial number: TEST_SERIAL",
            output
        )

        self.mock_execute.assert_not_called()

        self.sync.refresh_from_db()

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.PENDING
        )

        self.assertEqual(
            self.sync.attempt_count,
            0
        )

    # -------------------------------------------------
    # 2. Disabled settings prevent execution
    # -------------------------------------------------

    def test_disabled_settings_prevent_execution(self):

        with self.assertRaises(CommandError):

            self.run_command(
                employee_code="TEST001",
                serial_number="TEST_SERIAL",
                execute=True,
            )

        self.mock_execute.assert_not_called()

    # -------------------------------------------------
    # 3. Employee code and serial number required
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True,
        BIOMETRIC_ACCESS_SYNC_ENABLED=True,
        BIOMETRIC_DEVICE_WRITES_ENABLED=True,
    )
    def test_missing_confirmation_rejected(self):

        with self.assertRaises(CommandError):

            self.run_command(
                execute=True
            )

        self.mock_execute.assert_not_called()

    # -------------------------------------------------
    # 4. Incorrect biometric employee code rejected
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True,
        BIOMETRIC_ACCESS_SYNC_ENABLED=True,
        BIOMETRIC_DEVICE_WRITES_ENABLED=True,
    )
    def test_wrong_employee_code_rejected(self):

        with self.assertRaises(CommandError):

            self.run_command(
                employee_code="WRONG_EMPLOYEE",
                serial_number="TEST_SERIAL",
                execute=True,
            )

        self.mock_execute.assert_not_called()

    # -------------------------------------------------
    # 5. Incorrect device serial number rejected
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True,
        BIOMETRIC_ACCESS_SYNC_ENABLED=True,
        BIOMETRIC_DEVICE_WRITES_ENABLED=True,
    )
    def test_wrong_serial_number_rejected(self):

        with self.assertRaises(CommandError):

            self.run_command(
                employee_code="TEST001",
                serial_number="WRONG_SERIAL",
                execute=True,
            )

        self.mock_execute.assert_not_called()

    # -------------------------------------------------
    # 6. Outdated synchronization revision rejected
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

        self.mock_execute.assert_not_called()

        self.mock_target.assert_not_called()

    # -------------------------------------------------
    # 7. Incorrect branch rejected
    # -------------------------------------------------

    def test_wrong_branch_rejected(self):

        other_branch = Branch.objects.create(
            tenant=self.tenant,
            name="Other Branch",
            location="Other Location",
            manager_name="Other Manager",
            phone="9999999998",
            capacity=100,
            is_active=True,
        )

        with self.assertRaises(CommandError):

            self.run_command(
                branch_id=other_branch.pk
            )

        self.mock_target.assert_not_called()

        self.mock_execute.assert_not_called()

    # -------------------------------------------------
    # 8. Authorized mock execution
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True,
        BIOMETRIC_ACCESS_SYNC_ENABLED=True,
        BIOMETRIC_DEVICE_WRITES_ENABLED=True,
    )
    def test_authorized_mock_execution(self):

        output = self.run_command(
            employee_code="TEST001",
            serial_number="TEST_SERIAL",
            execute=True,
        )

        self.mock_execute.assert_called_once_with(
            sync_id=self.sync.pk,
            tenant_id=self.tenant.pk,
            expected_revision=1,
            execute=True,
            expected_target=self.mock_target.return_value,
        )

        self.mock_preview.assert_called_once_with(
            self.member,
            grace_days=7,
            allow_outstanding_dues=False,
            execute=False,
        )

        self.assertIn(
            "SERVER_CONFIRMED",
            output
        )

        self.assertIn(
            "Physical device access has not been verified",
            output
        )