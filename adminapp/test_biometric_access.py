import json

from contextlib import nullcontext
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from rest_framework.test import (
    APIRequestFactory,
    force_authenticate,
)

from adminapp.essl_service import (
    call_essl,
    update_essl_employee_expiry,
    set_biometric_user_access,
)

from adminapp.biometric_access_service import (
    sync_renewed_member_access,
    sync_blocked_member_access,
)

from adminapp.views import renew_member


# =====================================================
# 1. ESSL SOAP SERVICE TESTS
# =====================================================

class BiometricAccessTests(SimpleTestCase):

    def setUp(self):

        self.registration = SimpleNamespace(
            device=SimpleNamespace(
                tenant_id=1,
                location="TCR",
                serial_number="TEST_DEVICE",
            ),
            connection=object(),
        )

    @patch("adminapp.essl_service.call_saved_soap")
    @patch("adminapp.essl_service.get_employee_details")
    def test_employee_expiry_update(
        self,
        mock_details,
        mock_soap
    ):

        existing_details = {
            "EmployeeName": "TEST MEMBER",
            "EmployeeLocation": "TCR",
            "EmployeeRole": "Normal User",
            "EmployeeVerificationType": "0",
            "EmployeeExpiryFrom": "2026-01-01T00:00:00",
            "EmployeeExpiryTo": "2026-12-01T23:59:59",
        }

        updated_details = {
            **existing_details,
            "EmployeeExpiryTo": "2027-01-01T23:59:59",
        }

        mock_details.side_effect = [
            {"raw_details": existing_details},
            {"raw_details": updated_details},
        ]

        mock_soap.return_value = "success"

        result = update_essl_employee_expiry(
            employee_code="TEST001",
            expiry_date=date(2027, 1, 1),
            registration=self.registration,
        )

        self.assertTrue(result["success"])

        self.assertEqual(
            result["verified_expiry"],
            "2027-01-01T23:59:59"
        )

        self.assertEqual(
            mock_soap.call_args.args[0],
            "UpdateEmployeewithExpiryDates"
        )

        self.assertEqual(
            mock_soap.call_args.args[1]["EmployeeCode"],
            "TEST001"
        )

    @patch("adminapp.essl_service.call_saved_soap")
    @patch("adminapp.essl_service.get_soap_registration")
    def test_employee_unblock(
        self,
        mock_registration,
        mock_soap
    ):

        mock_registration.return_value = self.registration
        mock_soap.return_value = "success"

        result = set_biometric_user_access(
            employee_code="TEST001",
            serial_number="TEST_DEVICE",
            block=False,
            tenant_id=1,
        )

        self.assertEqual(result, "success")

        self.assertEqual(
            mock_soap.call_args.args[1]["BlockUser"],
            "false"
        )

    @patch("adminapp.essl_service.call_saved_soap")
    @patch("adminapp.essl_service.get_soap_registration")
    def test_employee_block(
        self,
        mock_registration,
        mock_soap
    ):

        mock_registration.return_value = self.registration
        mock_soap.return_value = "success"

        result = set_biometric_user_access(
            employee_code="TEST001",
            serial_number="TEST_DEVICE",
            block=True,
            tenant_id=1,
        )

        self.assertEqual(result, "success")

        self.assertEqual(
            mock_soap.call_args.args[1]["BlockUser"],
            "true"
        )

    @patch("adminapp.essl_service.call_saved_soap")
    @patch("adminapp.essl_service.get_soap_registration")
    def test_failed_device_response(
        self,
        mock_registration,
        mock_soap
    ):

        mock_registration.return_value = self.registration
        mock_soap.return_value = "error"

        with self.assertRaises(RuntimeError):

            set_biometric_user_access(
                employee_code="TEST001",
                serial_number="TEST_DEVICE",
                block=False,
                tenant_id=1,
            )


# =====================================================
# 2. MEMBER RENEWAL BIOMETRIC ACCESS TESTS
# =====================================================

class MemberRenewalAccessTests(SimpleTestCase):

    def setUp(self):

        date_patch = patch(
            "adminapp.biometric_access_service.timezone.localdate",
            return_value=date(2026, 12, 16),
        )

        date_patch.start()
        self.addCleanup(date_patch.stop)

        self.member = SimpleNamespace(
            pk="TEST_MEMBER",
            name="Test Member",
            status="Active",
            expiry_date=date(2027, 1, 15),
            due_amount=500,
            is_deleted=False,
            is_paused=False,
        )

        self.target = {
            "tenant_id": 1,
            "employee_code": "TEST001",
            "device_id": 999,
            "device_name": "TEST DEVICE",
            "serial_number": "TEST_SERIAL",
        }

    # -------------------------------------------------
    # Test diagnostic renewal preview
    # -------------------------------------------------

    @patch(
        "adminapp.biometric_access_service.unblock_essl_user"
    )
    @patch(
        "adminapp.biometric_access_service.update_essl_employee_expiry"
    )
    @patch(
        "adminapp.biometric_access_service.get_biometric_access_target"
    )
    def test_renewal_preview(
        self,
        mock_target,
        mock_expiry,
        mock_unblock
    ):

        mock_target.return_value = self.target

        result = sync_renewed_member_access(
            self.member,
            grace_days=7,
            allow_outstanding_dues=True,
            execute=False,
        )

        self.assertTrue(result["success"])

        self.assertEqual(
            result["mode"],
            "preview"
        )

        self.assertEqual(
            result["membership_expiry"],
            "2027-01-15"
        )

        self.assertEqual(
            result["biometric_expiry"],
            "2027-01-22"
        )

        self.assertFalse(
            result["payment_completed"]
        )

        mock_expiry.assert_not_called()
        mock_unblock.assert_not_called()

    # -------------------------------------------------
    # Test blocked member protection
    # -------------------------------------------------

    def test_blocked_member_rejected(self):

        self.member.status = "Blocked"

        with self.assertRaises(ValueError):

            sync_renewed_member_access(
                self.member,
                grace_days=7,
                allow_outstanding_dues=True,
            )

    # -------------------------------------------------
    # Test outstanding fee restriction
    # -------------------------------------------------

    def test_unpaid_member_rejected_when_required(self):

        with self.assertRaises(ValueError):

            sync_renewed_member_access(
                self.member,
                grace_days=7,
                allow_outstanding_dues=False,
            )

    # -------------------------------------------------
    # Test disabled live synchronization
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_SYNC_ENABLED=False,
        BIOMETRIC_DEVICE_WRITES_ENABLED=False,
    )
    @patch(
        "adminapp.biometric_access_service.unblock_essl_user"
    )
    @patch(
        "adminapp.biometric_access_service.update_essl_employee_expiry"
    )
    @patch(
        "adminapp.biometric_access_service.get_biometric_access_target"
    )
    def test_live_sync_disabled(
        self,
        mock_target,
        mock_expiry,
        mock_unblock
    ):

        self.member.due_amount = 0

        mock_target.return_value = self.target

        with self.assertRaises(RuntimeError):

            sync_renewed_member_access(
                self.member,
                grace_days=7,
                allow_outstanding_dues=False,
                execute=True,
            )

        mock_target.assert_not_called()
        mock_expiry.assert_not_called()
        mock_unblock.assert_not_called()

    # -------------------------------------------------
    # Test unpaid live restoration protection
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_SYNC_ENABLED=True,
        BIOMETRIC_DEVICE_WRITES_ENABLED=True,
    )
    @patch(
        "adminapp.biometric_access_service.unblock_essl_user"
    )
    @patch(
        "adminapp.biometric_access_service.update_essl_employee_expiry"
    )
    @patch(
        "adminapp.biometric_access_service.get_biometric_access_target"
    )
    def test_unpaid_live_restoration_rejected(
        self,
        mock_target,
        mock_expiry,
        mock_unblock
    ):

        self.member.due_amount = 500

        mock_target.return_value = self.target

        with self.assertRaises(ValueError):

            sync_renewed_member_access(
                self.member,
                grace_days=7,
                allow_outstanding_dues=True,
                execute=True,
            )

        mock_target.assert_not_called()
        mock_expiry.assert_not_called()
        mock_unblock.assert_not_called()


# =====================================================
# 3. RENEWAL API INTEGRATION TESTS
# =====================================================

@override_settings(
    MEMBERSHIP_GRACE_DAYS=7,
    BIOMETRIC_ACCESS_QUEUE_ENABLED=False,
    BIOMETRIC_ACCESS_SYNC_ENABLED=False,
    BIOMETRIC_DEVICE_WRITES_ENABLED=False,
    BIOMETRIC_EMPLOYEE_REGISTRATION_ENABLED=False,
)
class RenewalIntegrationTests(SimpleTestCase):

    def setUp(self):

        self.factory = APIRequestFactory()

        self.user = SimpleNamespace(
            is_authenticated=True,
            role="TENANT_ADMIN",
        )

        self.tenant = SimpleNamespace(
            pk=1,
            id=1,
        )

        self.plan = SimpleNamespace(
            id=1,
            name="Monthly Plan",
            duration=30,
            price=1500,
        )

        self.member = SimpleNamespace(
            id="TEST_MEMBER",
            pk="TEST_MEMBER",
            name="Test Member",
            status="Blocked",
            expiry_date=date(2026, 12, 8),
            paid_amount=1500,
            due_amount=0,
            is_paused=False,
            is_deleted=False,
            used_pause_days=0,
            pause_start_date=None,
            pause_expiry_date=None,
            save=Mock(),
        )

        # -------------------------------------------------
        # Mock tenant, branch and plan queries
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.views.get_tenant",
                return_value=self.tenant,
            )
        )

        self.enterContext(
            patch(
                "adminapp.views.get_branch_filter",
                return_value={},
            )
        )

        self.enterContext(
            patch(
                "adminapp.views.Plan.objects.get",
                return_value=self.plan,
            )
        )

        # -------------------------------------------------
        # Mock member database query
        # -------------------------------------------------

        member_query = self.enterContext(
            patch(
                "adminapp.views.Member.objects.select_for_update"
            )
        )

        member_query.return_value.get.return_value = (
            self.member
        )

        # -------------------------------------------------
        # Prevent actual database transactions
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.views.transaction.atomic",
                side_effect=lambda: nullcontext(),
            )
        )

        # -------------------------------------------------
        # Mock current membership date
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.views.timezone.localdate",
                return_value=date(2026, 12, 16),
            )
        )

        # -------------------------------------------------
        # Mock pause policy
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.views.get_pause_policy",
                return_value={
                    "max_days": 0,
                    "max_requests": 0,
                },
            )
        )

        # -------------------------------------------------
        # Mock biometric access service
        # -------------------------------------------------

        self.mock_biometric = self.enterContext(
            patch(
                "adminapp.views.sync_renewed_member_access"
            )
        )

        self.mock_biometric.return_value = {
            "success": True,
            "mode": "preview",
            "employee_code": "TEST001",
        }

    # -------------------------------------------------
    # Helper function
    # -------------------------------------------------

    def perform_renewal(self):

        request = self.factory.post(
            "/test-renew-member/",
            {"plan": 1},
            format="json",
        )

        force_authenticate(
            request,
            user=self.user
        )

        response = renew_member(
            request,
            member_id=self.member.id
        )

        return response, json.loads(
            response.content
        )

    # -------------------------------------------------
    # Test successful renewal awaiting payment
    # -------------------------------------------------

    def test_successful_renewal_awaiting_payment(self):

        response, data = self.perform_renewal()

        self.assertEqual(
            response.status_code,
            200
        )

        self.assertTrue(data["success"])

        self.assertEqual(
            self.member.status,
            "Active"
        )

        self.assertEqual(
            self.member.expiry_date,
            date(2027, 1, 7)
        )

        self.assertEqual(
            self.member.paid_amount,
            0
        )

        self.assertEqual(
            self.member.due_amount,
            1500
        )

        self.assertFalse(
            data["payment_completed"]
        )

        self.assertEqual(
            data["biometric_access"]["status"],
            "awaiting_payment"
        )

        self.mock_biometric.assert_not_called()

    # -------------------------------------------------
    # Test previous outstanding fee protection
    # -------------------------------------------------

    def test_renewal_rejected_with_previous_due(self):

        self.member.due_amount = 500

        response, data = self.perform_renewal()

        self.assertEqual(
            response.status_code,
            400
        )

        self.assertFalse(data["success"])

        self.assertEqual(
            self.member.due_amount,
            500
        )

        self.member.save.assert_not_called()

        self.mock_biometric.assert_not_called()

    # -------------------------------------------------
    # Test unavailable biometric mapping
    # -------------------------------------------------

    def test_renewal_without_biometric_mapping(self):

        # No outstanding fee to isolate mapping validation
        self.plan.price = 0

        self.mock_biometric.side_effect = ValueError(
            "No active biometric mapping found."
        )

        response, data = self.perform_renewal()

        self.assertEqual(
            response.status_code,
            200
        )

        self.assertTrue(data["success"])

        self.assertTrue(
            data["payment_completed"]
        )

        self.assertEqual(
            self.member.status,
            "Active"
        )

        self.assertEqual(
            data["biometric_access"]["status"],
            "not_ready"
        )

        self.mock_biometric.assert_called_once_with(
            self.member,
            grace_days=7,
            allow_outstanding_dues=False,
            execute=False,
        )

    # -------------------------------------------------
    # Test successful renewal creates queue
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True
    )
    @patch("adminapp.views.queue_member_access")
    def test_successful_renewal_creates_queue(
        self,
        mock_queue
    ):

        # Zero-cost test plan
        self.plan.price = 0

        mock_queue.return_value = SimpleNamespace(
            pk=1,
            status="PENDING",
            revision=1,
        )

        response, data = self.perform_renewal()

        self.assertEqual(
            response.status_code,
            200
        )

        self.assertTrue(data["success"])

        self.assertTrue(
            data["payment_completed"]
        )

        self.assertEqual(
            self.member.status,
            "Active"
        )

        self.assertEqual(
            self.member.due_amount,
            0
        )

        self.assertEqual(
            data["biometric_access"]["queue"]["status"],
            "PENDING"
        )

        self.assertEqual(
            data["biometric_access"]["queue"]["sync_id"],
            1
        )

        self.assertEqual(
            data["biometric_access"]["queue"]["revision"],
            1
        )

        mock_queue.assert_called_once_with(
            self.member,
            action="RESTORE",
        )

        self.mock_biometric.assert_called_once_with(
            self.member,
            grace_days=7,
            allow_outstanding_dues=False,
            execute=False,
        )

    # -------------------------------------------------
    # Test disabled biometric queue
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=False
    )
    @patch("adminapp.views.queue_member_access")
    def test_renewal_with_queue_disabled(
        self,
        mock_queue
    ):

        # Fully paid fixture isolates the queue setting
        self.plan.price = 0

        response, data = self.perform_renewal()

        self.assertEqual(
            response.status_code,
            200
        )

        self.assertTrue(data["success"])

        self.assertEqual(
            data["biometric_access"]["queue"]["status"],
            "disabled"
        )

        mock_queue.assert_not_called()

    # -------------------------------------------------
    # Test renewal succeeds even if queue creation fails
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True
    )
    @patch("adminapp.views.logger")
    @patch("adminapp.views.queue_member_access")
    def test_renewal_with_queue_failure(
        self,
        mock_queue,
        mock_logger
    ):

        self.plan.price = 0

        mock_queue.side_effect = RuntimeError(
            "Test queue failure"
        )

        response, data = self.perform_renewal()

        self.assertEqual(
            response.status_code,
            200
        )

        self.assertTrue(data["success"])

        self.assertTrue(
            data["payment_completed"]
        )

        self.assertEqual(
            self.member.status,
            "Active"
        )

        self.assertEqual(
            data["biometric_access"]["queue"]["status"],
            "failed"
        )

        mock_queue.assert_called_once()

        mock_logger.exception.assert_called()

    # -------------------------------------------------
    # Test previous dues prevent queue creation
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True
    )
    @patch("adminapp.views.queue_member_access")
    def test_previous_due_prevents_queue(
        self,
        mock_queue
    ):

        self.member.due_amount = 500

        response, data = self.perform_renewal()

        self.assertEqual(
            response.status_code,
            400
        )

        self.assertFalse(data["success"])

        mock_queue.assert_not_called()

        self.member.save.assert_not_called()

        self.mock_biometric.assert_not_called()

    # -------------------------------------------------
    # Test unpaid renewal cannot create restoration queue
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=True
    )
    @patch("adminapp.views.queue_member_access")
    def test_unpaid_renewal_does_not_create_queue(
        self,
        mock_queue
    ):

        self.plan.price = 1500

        response, data = self.perform_renewal()

        self.assertEqual(
            response.status_code,
            200
        )

        self.assertTrue(data["success"])

        self.assertFalse(
            data["payment_completed"]
        )

        self.assertEqual(
            self.member.status,
            "Active"
        )

        self.assertEqual(
            self.member.due_amount,
            1500
        )

        self.assertEqual(
            data["biometric_access"]["status"],
            "awaiting_payment"
        )

        self.assertEqual(
            data["biometric_access"]["queue"]["status"],
            "awaiting_payment"
        )

        mock_queue.assert_not_called()

        self.mock_biometric.assert_not_called()


# =====================================================
# 4. AUTOMATIC MEMBER BLOCKING TESTS
# =====================================================

class MemberBlockingTests(SimpleTestCase):

    def setUp(self):

        date_patch = patch(
            "adminapp.biometric_access_service.timezone.localdate",
            return_value=date(2026, 12, 16),
        )

        date_patch.start()
        self.addCleanup(date_patch.stop)

        self.member = SimpleNamespace(
            pk="TEST_MEMBER",
            name="Test Member",
            status="Blocked",
            expiry_date=date(2026, 12, 8),
            is_deleted=False,
            is_paused=False,
        )

        self.target = {
            "tenant_id": 1,
            "employee_code": "TEST001",
            "employee_name": "Test Member",
            "device_id": 999,
            "device_name": "TEST DEVICE",
            "serial_number": "TEST_SERIAL",
}

    # -------------------------------------------------
    # Test automatic blocking preview
    # -------------------------------------------------

    @patch(
        "adminapp.biometric_access_service.block_essl_user"
    )
    @patch(
        "adminapp.biometric_access_service.get_biometric_access_target"
    )
    def test_blocking_preview(
        self,
        mock_target,
        mock_block
    ):

        mock_target.return_value = self.target

        result = sync_blocked_member_access(
            self.member,
            grace_days=7,
            execute=False,
        )

        self.assertTrue(result["success"])

        self.assertEqual(
            result["mode"],
            "preview"
        )

        self.assertEqual(
            result["action"],
            "block"
        )

        self.assertEqual(
            result["days_expired"],
            8
        )

        mock_block.assert_not_called()

    # -------------------------------------------------
    # Test active member protection
    # -------------------------------------------------

    def test_active_member_not_blocked(self):

        self.member.status = "Active"

        with self.assertRaises(ValueError):

            sync_blocked_member_access(
                self.member,
                grace_days=7,
            )

    # -------------------------------------------------
    # Test seven-day grace period protection
    # -------------------------------------------------

    def test_member_within_grace_period_not_blocked(self):

        self.member.expiry_date = date(
            2026, 12, 9
        )

        with self.assertRaises(ValueError):

            sync_blocked_member_access(
                self.member,
                grace_days=7,
            )

    # -------------------------------------------------
    # Test disabled live synchronization
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_SYNC_ENABLED=False,
        BIOMETRIC_DEVICE_WRITES_ENABLED=False,
    )
    @patch(
        "adminapp.biometric_access_service.block_essl_user"
    )
    @patch(
        "adminapp.biometric_access_service.get_biometric_access_target"
    )
    def test_live_blocking_disabled(
        self,
        mock_target,
        mock_block
    ):

        mock_target.return_value = self.target

        with self.assertRaises(RuntimeError):

            sync_blocked_member_access(
                self.member,
                grace_days=7,
                execute=True,
            )

        mock_target.assert_not_called()

        mock_block.assert_not_called()

    # -------------------------------------------------
    # Test blocking execution using a MOCK device
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_SYNC_ENABLED=True,
        BIOMETRIC_DEVICE_WRITES_ENABLED=True,
    )
    @patch(
        "adminapp.biometric_access_service.block_essl_user"
    )
    @patch(
        "adminapp.biometric_access_service.locked_member_access_target"
    )
    def test_blocking_execution(
        self,
        mock_locked_target,
        mock_block
    ):

        registration = object()

        mock_locked_target.return_value = nullcontext(
            (
                self.target,
                registration,
            )
        )

        mock_block.return_value = "success"

        result = sync_blocked_member_access(
            self.member,
            grace_days=7,
            execute=True,
        )

        self.assertTrue(
            result["success"]
        )

        self.assertEqual(
            result["mode"],
            "executed"
        )

        self.assertEqual(
            result["block_result"],
            "success"
        )

        self.assertFalse(
            result["physical_access_verified"]
        )

        mock_locked_target.assert_called_once_with(
            self.member,
            expected_target=None,
        )

        mock_block.assert_called_once_with(
            employee_code="TEST001",
            serial_number="TEST_SERIAL",
            tenant_id=1,
            registration=registration,
            expected_employee_name="Test Member",
        )
# =====================================================
# 5. BIOMETRIC DEVICE WRITE PROTECTION TESTS
# =====================================================

class BiometricWriteProtectionTests(SimpleTestCase):

    @override_settings(
        BIOMETRIC_DEVICE_WRITES_ENABLED=False
    )
    @patch("adminapp.essl_service.requests.post")
    def test_device_write_blocked(
        self,
        mock_post
    ):

        with self.assertRaises(RuntimeError):

            call_essl(
                "DeviceCommand_BlockUnBlockUser",
                {
                    "EmployeeCode": "TEST001",
                    "BlockUser": "true",
                },
                connection=object(),
            )

        mock_post.assert_not_called()