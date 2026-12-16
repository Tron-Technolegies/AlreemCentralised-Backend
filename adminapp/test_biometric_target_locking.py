from datetime import date
from unittest.mock import patch

from django.test import TestCase, override_settings

from adminapp.models import (
    Tenant,
    Branch,
    Member,
    BiometricDevice,
    BiometricEmployeeMapping,
)

from devices.models import (
    BiometricConnection,
    DeviceRegistration,
)

from adminapp.biometric_access_service import (
    get_biometric_access_target,
    sync_renewed_member_access,
    sync_blocked_member_access,
)

from adminapp.essl_service import (
    set_biometric_user_access,
)


@override_settings(
    MEMBERSHIP_GRACE_DAYS=7,
    BIOMETRIC_ACCESS_QUEUE_ENABLED=True,
    BIOMETRIC_ACCESS_SYNC_ENABLED=True,
    BIOMETRIC_DEVICE_WRITES_ENABLED=True,
    BIOMETRIC_EMPLOYEE_REGISTRATION_ENABLED=False,
)
class BiometricTargetLockingTests(TestCase):

    def setUp(self):

        # -------------------------------------------------
        # Mock current membership date
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.biometric_access_service."
                "timezone.localdate",
                return_value=date(2026, 12, 16),
            )
        )

        # -------------------------------------------------
        # Prevent live biometric communication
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
        # Mock expiry update
        # -------------------------------------------------

        self.mock_expiry = self.enterContext(
            patch(
                "adminapp.biometric_access_service."
                "update_essl_employee_expiry"
            )
        )

        self.mock_expiry.return_value = {
            "success": True,
            "verified_expiry": "2027-01-22T23:59:59",
        }

        # -------------------------------------------------
        # Mock unblock and block operations
        # -------------------------------------------------

        self.mock_unblock = self.enterContext(
            patch(
                "adminapp.biometric_access_service."
                "unblock_essl_user"
            )
        )

        self.mock_unblock.return_value = "success"

        self.mock_block = self.enterContext(
            patch(
                "adminapp.biometric_access_service."
                "block_essl_user"
            )
        )

        self.mock_block.return_value = "success"

        # -------------------------------------------------
        # Temporary test tenant
        # -------------------------------------------------

        self.tenant = Tenant.objects.create(
            name="Target Locking Test Gym",
            slug="target-locking-test-gym",
        )

        # -------------------------------------------------
        # Temporary test branch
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
        # Temporary test member
        # -------------------------------------------------

        self.member = Member.objects.create(
            id="TARGET_LOCKING_TEST",
            tenant=self.tenant,
            branch=self.branch,
            name="Target Test Member",
            phone="9999999999",
            status="Active",
            expiry_date=date(2027, 1, 15),
            paid_amount=1500,
            due_amount=0,
            is_deleted=False,
            is_paused=False,
        )

        # -------------------------------------------------
        # Temporary test biometric connection
        # -------------------------------------------------

        self.connection = BiometricConnection.objects.create(
            tenant=self.tenant,
            name="Test SOAP Connection",
            connection_type=(
                BiometricConnection.ConnectionType.SOAP
            ),
            soap_url="https://example.invalid/webservice.asmx",
            approved_soap_url=(
                "https://example.invalid/webservice.asmx"
            ),
            soap_username="TEST_USER",
            is_active=True,
        )

        # -------------------------------------------------
        # Temporary test device
        # -------------------------------------------------

        self.device = BiometricDevice.objects.create(
            tenant=self.tenant,
            name="TEST DEVICE",
            serial_number="TEST_SERIAL",
            location="TCR",
            is_active=True,
        )

        # -------------------------------------------------
        # Temporary device registration
        # -------------------------------------------------

        self.registration = DeviceRegistration.objects.create(
            device=self.device,
            branch=self.branch,
            connection=self.connection,
            connection_type=(
                DeviceRegistration.ConnectionType.ESSL_SOAP
            ),
            external_device_name="TEST DEVICE",
        )

        # -------------------------------------------------
        # Temporary test biometric mapping
        # -------------------------------------------------

        self.mapping = BiometricEmployeeMapping.objects.create(
            tenant=self.tenant,
            member=self.member,
            staff=None,
            essl_employee_code="TEST001",
            essl_employee_name=self.member.name,
            is_active=True,
        )

    # -------------------------------------------------
    # Helper function
    # -------------------------------------------------

    def restore(self, expected_target=None):

        return sync_renewed_member_access(
            self.member,
            grace_days=7,
            allow_outstanding_dues=False,
            execute=True,
            expected_target=expected_target,
        )

    # -------------------------------------------------
    # 1. Preview resolves correct biometric target
    # -------------------------------------------------

    def test_preview_resolves_correct_target(self):

        target = get_biometric_access_target(
            member=self.member
        )

        self.assertEqual(
            target["employee_code"],
            "TEST001"
        )

        self.assertEqual(
            target["registration_id"],
            self.registration.pk
        )

        self.assertEqual(
            target["connection_id"],
            self.connection.pk
        )

        self.assertEqual(
            target["mapping_id"],
            self.mapping.pk
        )

        result = sync_renewed_member_access(
            self.member,
            grace_days=7,
            allow_outstanding_dues=False,
            execute=False,
        )

        self.assertTrue(
            result["success"]
        )

        self.assertEqual(
            result["mode"],
            "preview"
        )

        self.mock_expiry.assert_not_called()

        self.mock_unblock.assert_not_called()

        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # 2. Expiry update and unblock reuse same registration
    # -------------------------------------------------

    def test_restore_reuses_same_registration(self):

        expected_target = get_biometric_access_target(
            member=self.member
        )

        result = self.restore(
            expected_target=expected_target
        )

        self.assertTrue(
            result["success"]
        )

        expiry_registration = (
            self.mock_expiry.call_args
            .kwargs["registration"]
        )

        unblock_registration = (
            self.mock_unblock.call_args
            .kwargs["registration"]
        )

        self.assertIs(
            expiry_registration,
            unblock_registration
        )

        self.assertEqual(
            expiry_registration.pk,
            self.registration.pk
        )

        self.mock_expiry.assert_called_once_with(
            employee_code="TEST001",
            expiry_date=date(2027, 1, 22),
            registration=expiry_registration,
            expected_employee_name=self.mapping.essl_employee_name,
            
        )

        self.mock_unblock.assert_called_once_with(
            employee_code="TEST001",
            serial_number="TEST_SERIAL",
            tenant_id=self.tenant.pk,
            registration=expiry_registration,
            expected_employee_name=self.mapping.essl_employee_name,
        )

        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # 3. Blocking uses verified registration
    # -------------------------------------------------

    def test_block_reuses_verified_registration(self):

        self.member.status = "Blocked"

        self.member.expiry_date = date(
            2026, 12, 8
        )

        self.member.save(update_fields=[
            "status",
            "expiry_date",
        ])

        expected_target = get_biometric_access_target(
            member=self.member
        )

        result = sync_blocked_member_access(
            self.member,
            grace_days=7,
            execute=True,
            expected_target=expected_target,
        )

        self.assertTrue(
            result["success"]
        )

        block_registration = (
            self.mock_block.call_args
            .kwargs["registration"]
        )

        self.assertEqual(
            block_registration.pk,
            self.registration.pk
        )

        self.mock_block.assert_called_once_with(
            employee_code="TEST001",
            serial_number="TEST_SERIAL",
            tenant_id=self.tenant.pk,
            registration=block_registration,
            expected_employee_name=self.mapping.essl_employee_name,
            
        )

        self.mock_expiry.assert_not_called()

        self.mock_unblock.assert_not_called()

    # -------------------------------------------------
    # 4. Changed employee mapping prevents execution
    # -------------------------------------------------

    def test_changed_mapping_rejected(self):

        expected_target = get_biometric_access_target(
            member=self.member
        )

        self.mapping.essl_employee_code = "TEST002"

        self.mapping.save(
            update_fields=["essl_employee_code"]
        )

        with self.assertRaises(RuntimeError):

            self.restore(
                expected_target=expected_target
            )

        self.mock_expiry.assert_not_called()

        self.mock_unblock.assert_not_called()

    # -------------------------------------------------
    # 5. Changed SOAP connection prevents execution
    # -------------------------------------------------

    def test_changed_connection_rejected(self):

        expected_target = get_biometric_access_target(
            member=self.member
        )

        new_connection = BiometricConnection.objects.create(
            tenant=self.tenant,
            name="Replacement Test Connection",
            connection_type=(
                BiometricConnection.ConnectionType.SOAP
            ),
            soap_url=(
                "https://example.invalid/other.asmx"
            ),
            approved_soap_url=(
                "https://example.invalid/other.asmx"
            ),
            soap_username="TEST_USER",
            is_active=True,
        )

        self.registration.connection = new_connection

        self.registration.save(
            update_fields=["connection"]
        )

        with self.assertRaises(RuntimeError):

            self.restore(
                expected_target=expected_target
            )

        self.mock_expiry.assert_not_called()

        self.mock_unblock.assert_not_called()

    # -------------------------------------------------
    # 6. Stale payment information prevents execution
    # -------------------------------------------------

    def test_stale_member_payment_rejected(self):

        expected_target = get_biometric_access_target(
            member=self.member
        )

        # Change database value without refreshing the
        # member instance passed to the execution service.
        Member.objects.filter(
            pk=self.member.pk
        ).update(
            due_amount=500
        )

        with self.assertRaises(RuntimeError):

            self.restore(
                expected_target=expected_target
            )

        self.mock_expiry.assert_not_called()

        self.mock_unblock.assert_not_called()

    # -------------------------------------------------
    # 7. Supplied registration avoids second lookup
    # -------------------------------------------------

    @patch(
        "adminapp.essl_service.call_saved_soap"
    )
    @patch(
        "adminapp.essl_service.get_soap_registration"
    )
    def test_supplied_registration_prevents_reselection(
        self,
        mock_registration,
        mock_soap
    ):

        mock_soap.return_value = "success"

        result = set_biometric_user_access(
            employee_code="TEST001",
            serial_number="TEST_SERIAL",
            block=False,
            tenant_id=self.tenant.pk,
            registration=self.registration,
        )

        self.assertEqual(
            result,
            "success"
        )

        mock_registration.assert_not_called()

        mock_soap.assert_called_once_with(
            "DeviceCommand_BlockUnBlockUser",
            {
                "DeviceSerialNumber": "TEST_SERIAL",
                "EmployeeCode": "TEST001",
                "BlockUser": "false",
            },
            tenant_id=self.tenant.pk,
            connection=self.connection,
        )