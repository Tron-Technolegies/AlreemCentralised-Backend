from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from adminapp.essl_service import (
    update_essl_employee_expiry,
    set_biometric_user_access,
)


@override_settings(
    BIOMETRIC_DEVICE_WRITES_ENABLED=True,
    BIOMETRIC_ACCESS_SYNC_ENABLED=True,
)
class BiometricRemoteIdentityTests(SimpleTestCase):

    def setUp(self):

        self.registration = SimpleNamespace(
            device=SimpleNamespace(
                tenant_id=1,
                location="TCR",
                serial_number="TEST_DEVICE",
            ),
            connection=object(),
        )

        self.employee_details = {
            "employee_code": "TEST001",
            "name": "Wrong Employee",
            "location": "TCR",
            "raw_details": {
                "EmployeeCode": "TEST001",
                "EmployeeName": "Wrong Employee",
                "EmployeeLocation": "TCR",
                "EmployeeRole": "Normal User",
                "EmployeeVerificationType": "0",
                "EmployeeExpiryFrom": "2026-01-01T00:00:00",
                "EmployeeExpiryTo": "2026-12-01T23:59:59",
            },
        }

    @patch("adminapp.essl_service.call_saved_soap")
    @patch("adminapp.essl_service.get_employee_details")
    def test_wrong_employee_expiry_rejected(
        self,
        mock_details,
        mock_soap,
    ):

        mock_details.return_value = self.employee_details

        with self.assertRaises((ValueError, RuntimeError)):

            update_essl_employee_expiry(
                employee_code="TEST001",
                expiry_date=date(2027, 1, 15),
                registration=self.registration,
                expected_employee_name="Correct Employee",
            )

        mock_details.assert_called()
        mock_soap.assert_not_called()

    @patch("adminapp.essl_service.call_saved_soap")
    @patch("adminapp.essl_service.get_employee_details")
    @patch("adminapp.essl_service.get_soap_registration")
    def test_wrong_employee_block_and_unblock_rejected(
        self,
        mock_registration,
        mock_details,
        mock_soap,
    ):

        mock_registration.return_value = self.registration
        mock_details.return_value = self.employee_details

        for block in (True, False):

            with self.subTest(block=block):

                with self.assertRaises(
                    (ValueError, RuntimeError)
                ):

                    set_biometric_user_access(
                        employee_code="TEST001",
                        serial_number="TEST_DEVICE",
                        block=block,
                        tenant_id=1,
                        expected_employee_name="Correct Employee",
                    )

        mock_details.assert_called()
        mock_soap.assert_not_called()