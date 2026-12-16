import json

from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from rest_framework.test import (
    APIRequestFactory,
    force_authenticate,
)

from adminapp.views import add_member_payment


@override_settings(
    MEMBERSHIP_GRACE_DAYS=7,
    BIOMETRIC_ACCESS_QUEUE_ENABLED=True,
    BIOMETRIC_ACCESS_SYNC_ENABLED=False,
    BIOMETRIC_DEVICE_WRITES_ENABLED=False,
    BIOMETRIC_EMPLOYEE_REGISTRATION_ENABLED=False,
)
class BiometricPaymentTests(SimpleTestCase):

    def setUp(self):

        # -------------------------------------------------
        # Prepare test request
        # -------------------------------------------------

        self.factory = APIRequestFactory()

        self.user = SimpleNamespace(
            is_authenticated=True,
            role="TENANT_ADMIN",
        )

        self.tenant = SimpleNamespace(
            pk=1,
            id=1,
        )

        self.branch = SimpleNamespace(
            pk=1,
            id=1,
            tenant_id=1,
        )

        # -------------------------------------------------
        # Prepare renewed member with outstanding fees
        # -------------------------------------------------

        self.member = SimpleNamespace(
            id="TEST_MEMBER",
            pk="TEST_MEMBER",
            tenant_id=1,
            branch_id=1,
            branch=self.branch,
            name="TEST MEMBER",
            phone="9999999999",
            status="Active",
            expiry_date=date(2027, 1, 7),
            paid_amount=0,
            due_amount=1500,
            is_deleted=False,
            is_paused=False,
            save=Mock(),
        )

        # -------------------------------------------------
        # Mock tenant and branch validation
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

        # -------------------------------------------------
        # Mock member database lookup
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
        # Mock income transaction creation
        # -------------------------------------------------

        self.mock_income = self.enterContext(
            patch(
                "adminapp.views.Income.objects.create"
            )
        )

        self.mock_income.return_value = SimpleNamespace(
            id=101
        )

        # -------------------------------------------------
        # Prevent real database transactions
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.views.transaction.atomic",
                side_effect=lambda: nullcontext(),
            )
        )

        # -------------------------------------------------
        # Mock membership date
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.views.timezone.localdate",
                return_value=date(2026, 12, 16),
            )
        )

        # -------------------------------------------------
        # Mock biometric queue
        # -------------------------------------------------

        self.mock_queue = self.enterContext(
            patch(
                "adminapp.views.queue_member_access"
            )
        )

        self.mock_queue.return_value = SimpleNamespace(
            pk=1,
            status="PENDING",
            revision=1,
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
    # Helper function
    # -------------------------------------------------

    def perform_payment(self, amount):

        request = self.factory.post(
            "/test-member-payment/",
            {
                "amount": str(amount),
                "payment_method": "cash",
            },
            format="json",
        )

        force_authenticate(
            request,
            user=self.user
        )

        response = add_member_payment(
            request,
            member_id=self.member.id
        )

        return response, json.loads(
            response.content
        )

    # -------------------------------------------------
    # 1. Partial payment must not restore access
    # -------------------------------------------------

    def test_partial_payment_does_not_queue_access(self):

        response, data = self.perform_payment(500)

        self.assertEqual(
            response.status_code,
            201
        )

        self.assertEqual(
            self.member.paid_amount,
            500
        )

        self.assertEqual(
            self.member.due_amount,
            1000
        )

        self.assertFalse(
            data["payment_completed"]
        )

        self.assertEqual(
            data["biometric_access"]["status"],
            "awaiting_payment"
        )

        self.mock_income.assert_called_once()

        self.mock_queue.assert_not_called()

        self.member.save.assert_called_once_with(
            update_fields=[
                "paid_amount",
                "due_amount",
            ]
        )

    # -------------------------------------------------
    # 2. Full payment creates restoration request
    # -------------------------------------------------

    def test_full_payment_queues_access(self):

        response, data = self.perform_payment(1500)

        self.assertEqual(
            response.status_code,
            201
        )

        self.assertEqual(
            self.member.paid_amount,
            1500
        )

        self.assertEqual(
            self.member.due_amount,
            0
        )

        self.assertTrue(
            data["payment_completed"]
        )

        self.assertEqual(
            data["biometric_access"]["status"],
            "PENDING"
        )

        self.assertEqual(
            data["biometric_access"]["queue"]["sync_id"],
            1
        )

        self.mock_queue.assert_called_once_with(
            self.member,
            action="RESTORE",
        )

        self.mock_income.assert_called_once()

        self.assertEqual(
            self.mock_income.call_args.kwargs["amount"],
            Decimal("1500.00")
        )

    # -------------------------------------------------
    # 3. Final installment creates restoration request
    # -------------------------------------------------

    def test_final_installment_queues_access(self):

        self.member.paid_amount = 500

        self.member.due_amount = 1000

        response, data = self.perform_payment(1000)

        self.assertEqual(
            response.status_code,
            201
        )

        self.assertEqual(
            self.member.paid_amount,
            1500
        )

        self.assertEqual(
            self.member.due_amount,
            0
        )

        self.assertTrue(
            data["payment_completed"]
        )

        self.assertEqual(
            data["biometric_access"]["status"],
            "PENDING"
        )

        self.mock_queue.assert_called_once_with(
            self.member,
            action="RESTORE",
        )

    # -------------------------------------------------
    # 4. Reject overpayment
    # -------------------------------------------------

    def test_overpayment_rejected(self):

        response, data = self.perform_payment(2000)

        self.assertEqual(
            response.status_code,
            400
        )

        self.assertIn(
            "error",
            data
        )

        self.assertEqual(
            self.member.due_amount,
            1500
        )

        self.mock_income.assert_not_called()

        self.mock_queue.assert_not_called()

        self.member.save.assert_not_called()

    # -------------------------------------------------
    # 5. Prevent payments on fully paid memberships
    # -------------------------------------------------

    def test_already_paid_member_rejected(self):

        self.member.paid_amount = 1500

        self.member.due_amount = 0

        response, data = self.perform_payment(500)

        self.assertEqual(
            response.status_code,
            400
        )

        self.assertIn(
            "error",
            data
        )

        self.mock_income.assert_not_called()

        self.mock_queue.assert_not_called()

        self.member.save.assert_not_called()

    # -------------------------------------------------
    # 6. Payment does not restore expired membership
    # -------------------------------------------------

    def test_blocked_member_payment_does_not_queue_access(self):

        self.member.status = "Blocked"

        self.member.expiry_date = date(
            2026, 12, 8
        )

        response, data = self.perform_payment(1500)

        self.assertEqual(
            response.status_code,
            201
        )

        self.assertTrue(
            data["payment_completed"]
        )

        self.assertEqual(
            self.member.status,
            "Blocked"
        )

        self.assertEqual(
            data["biometric_access"]["status"],
            "not_eligible"
        )

        self.mock_income.assert_called_once()

        self.mock_queue.assert_not_called()

    # -------------------------------------------------
    # 7. Payment succeeds when biometric queue is disabled
    # -------------------------------------------------

    @override_settings(
        BIOMETRIC_ACCESS_QUEUE_ENABLED=False
    )
    def test_full_payment_with_queue_disabled(self):

        response, data = self.perform_payment(1500)

        self.assertEqual(
            response.status_code,
            201
        )

        self.assertTrue(
            data["payment_completed"]
        )

        self.assertEqual(
            data["biometric_access"]["status"],
            "disabled"
        )

        self.mock_income.assert_called_once()

        self.mock_queue.assert_not_called()

    # -------------------------------------------------
    # 8. Payment succeeds even if biometric queue fails
    # -------------------------------------------------

    @patch("adminapp.views.logger")
    def test_full_payment_with_queue_failure(
        self,
        mock_logger
    ):

        self.mock_queue.side_effect = RuntimeError(
            "Test queue failure"
        )

        response, data = self.perform_payment(1500)

        self.assertEqual(
            response.status_code,
            201
        )

        self.assertTrue(
            data["payment_completed"]
        )

        self.assertEqual(
            self.member.paid_amount,
            1500
        )

        self.assertEqual(
            self.member.due_amount,
            0
        )

        self.assertEqual(
            data["biometric_access"]["status"],
            "failed"
        )

        self.mock_income.assert_called_once()

        self.mock_queue.assert_called_once()

        mock_logger.exception.assert_called()