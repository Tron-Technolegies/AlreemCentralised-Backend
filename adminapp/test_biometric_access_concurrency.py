from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Event
from unittest.mock import patch

from django.db import (
    close_old_connections,
    connections,
    transaction,
)

from django.test import (
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
)

from django.utils import timezone

from adminapp.models import (
    Tenant,
    Member,
    BiometricAccessSync,
)

from adminapp.biometric_access_queue import (
    queue_member_access,
)

from adminapp.biometric_access_worker import (
    process_biometric_access_request,
)


@override_settings(
    MEMBERSHIP_GRACE_DAYS=7,
    BIOMETRIC_ACCESS_QUEUE_ENABLED=True,
    BIOMETRIC_ACCESS_SYNC_ENABLED=True,
    BIOMETRIC_DEVICE_WRITES_ENABLED=True,
    BIOMETRIC_EMPLOYEE_REGISTRATION_ENABLED=False,
)
@skipUnlessDBFeature("has_select_for_update")
class BiometricAccessConcurrencyTests(TransactionTestCase):

    def setUp(self):

        # -------------------------------------------------
        # Mock membership date
        # -------------------------------------------------

        self.enterContext(
            patch(
                "adminapp.biometric_access_worker."
                "timezone.localdate",
                return_value=date(2026, 12, 16),
            )
        )

        # -------------------------------------------------
        # Mock biometric communication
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

        self.mock_restore.return_value = {
            "success": True,
            "mode": "executed",
            "physical_access_verified": False,
        }

        # -------------------------------------------------
        # Create temporary test tenant
        # -------------------------------------------------

        self.tenant = Tenant.objects.create(
            name="Concurrency Test Gym",
            slug="concurrency-test-gym",
        )

        # -------------------------------------------------
        # Create temporary test member
        # -------------------------------------------------

        self.member = Member.objects.create(
            id="CONCURRENCY_TEST_MEMBER",
            tenant=self.tenant,
            name="Concurrency Test Member",
            phone="9999999999",
            status="Active",
            expiry_date=date(2027, 1, 15),
            paid_amount=1500,
            due_amount=0,
            is_deleted=False,
            is_paused=False,
        )

        # -------------------------------------------------
        # Create synchronization request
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
    # Execute worker using its own database connection
    # -------------------------------------------------

    def run_worker(
        self,
        expected_revision,
        lock_attempted=None
    ):

        close_old_connections()

        connection = connections["default"]

        try:

            # Prevent indefinite PostgreSQL lock waits
            if connection.vendor == "postgresql":

                with connection.cursor() as cursor:

                    cursor.execute(
                        "SET lock_timeout TO '10s'"
                    )

            # ---------------------------------------------
            # Observe row lock attempts
            # ---------------------------------------------

            def observe_lock(
                execute,
                sql,
                params,
                many,
                context
            ):

                if (
                    lock_attempted is not None
                    and "FOR UPDATE" in str(sql).upper()
                ):

                    lock_attempted.set()

                return execute(
                    sql,
                    params,
                    many,
                    context
                )

            with connection.execute_wrapper(
                observe_lock
            ):

                return process_biometric_access_request(
                    sync_id=self.sync.pk,
                    tenant_id=self.tenant.pk,
                    expected_revision=expected_revision,
                    execute=True,
                )

        finally:

            connection.close()

    # -------------------------------------------------
    # TEST 1:
    # Two workers must not execute the same request twice
    # -------------------------------------------------

    def test_concurrent_workers_execute_only_once(self):

        first_worker_entered = Event()

        second_worker_lock_attempted = Event()

        release_first_worker = Event()

        # ---------------------------------------------
        # Keep first worker active while second attempts
        # to acquire the same database row lock
        # ---------------------------------------------

        def delayed_restore(*args, **kwargs):

            first_worker_entered.set()

            if not release_first_worker.wait(timeout=10):

                raise RuntimeError(
                    "Test worker release timed out."
                )

            return {
                "success": True,
                "mode": "executed",
                "physical_access_verified": False,
            }

        self.mock_restore.side_effect = delayed_restore

        with ThreadPoolExecutor(
            max_workers=2
        ) as executor:

            first_future = executor.submit(
                self.run_worker,
                1
            )

            try:

                self.assertTrue(
                    first_worker_entered.wait(timeout=10)
                )

                second_future = executor.submit(
                    self.run_worker,
                    1,
                    second_worker_lock_attempted,
                )

                self.assertTrue(
                    second_worker_lock_attempted.wait(
                        timeout=10
                    )
                )

            finally:

                release_first_worker.set()

            first_result = first_future.result(
                timeout=15
            )

            second_result = second_future.result(
                timeout=15
            )

        self.sync.refresh_from_db()

        # ---------------------------------------------
        # Verify only one successful execution
        # ---------------------------------------------

        self.assertTrue(
            first_result["success"]
        )

        self.assertFalse(
            second_result["success"]
        )

        self.assertEqual(
            second_result["status"],
            "not_pending"
        )

        self.assertEqual(
            self.sync.status,
            BiometricAccessSync.SyncStatus.SERVER_CONFIRMED
        )

        self.assertEqual(
            self.sync.attempt_count,
            1
        )

        self.mock_restore.assert_called_once()

        self.mock_block.assert_not_called()

    # -------------------------------------------------
    # TEST 2:
    # Renewal replaces an old blocking revision
    # -------------------------------------------------

    def test_concurrent_renewal_prevents_old_block(self):

        # ---------------------------------------------
        # Prepare expired member and blocking request
        # ---------------------------------------------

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

        worker_lock_attempted = Event()

        with ThreadPoolExecutor(
            max_workers=1
        ) as executor:

            with transaction.atomic():

                # -----------------------------------------
                # Simulate the renewal API holding the lock
                # -----------------------------------------

                locked_member = (
                    Member.objects.select_for_update()
                    .get(
                        pk=self.member.pk,
                        tenant_id=self.tenant.pk,
                    )
                )

                # -----------------------------------------
                # Worker attempts old blocking request
                # -----------------------------------------

                worker_future = executor.submit(
                    self.run_worker,
                    1,
                    worker_lock_attempted,
                )

                self.assertTrue(
                    worker_lock_attempted.wait(
                        timeout=10
                    )
                )

                # -----------------------------------------
                # Simulate paid renewal
                # -----------------------------------------

                locked_member.expiry_date += timedelta(
                    days=30
                )

                locked_member.status = "Active"

                locked_member.paid_amount = 1500

                locked_member.due_amount = 0

                locked_member.save(update_fields=[
                    "expiry_date",
                    "status",
                    "paid_amount",
                    "due_amount",
                ])

                new_sync = queue_member_access(
                    locked_member,
                    action=(
                        BiometricAccessSync.Action.RESTORE
                    ),
                )

                self.assertEqual(
                    new_sync.revision,
                    2
                )

            # -----------------------------------------
            # Renewal committed and row lock released
            # -----------------------------------------

            result = worker_future.result(
                timeout=15
            )

        self.member.refresh_from_db()

        self.sync.refresh_from_db()

        self.assertFalse(
            result["success"]
        )

        self.assertEqual(
            result["status"],
            "outdated_revision"
        )

        self.assertEqual(
            self.member.status,
            "Active"
        )

        self.assertEqual(
            self.sync.revision,
            2
        )

        self.assertEqual(
            self.sync.action,
            BiometricAccessSync.Action.RESTORE
        )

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