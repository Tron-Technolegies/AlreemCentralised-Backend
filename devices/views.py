import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from adminapp.essl_service import get_device_logs
from adminapp.models import BiometricDevice,Attendance

from .models import DeviceRegistration
from .serializers import DeviceReadSerializer, DeviceRegistrationSerializer


logger = logging.getLogger(__name__)
INDIA_TIMEZONE = ZoneInfo("Asia/Kolkata")


class DeviceViewSet(viewsets.ModelViewSet):
    serializer_class = DeviceRegistrationSerializer
    permission_classes = [IsAuthenticated]
    lookup_field = "device_id"
    lookup_url_kwarg = "device_id"
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)

        self.tenant = getattr(request.user, "tenant", None)
        self.role = getattr(request.user, "role", None)
        self.branch_id = getattr(request.user, "branch_id", None)

        if self.tenant is None:
            raise PermissionDenied("Your account is not assigned to a tenant.")

        if self.role not in {"TENANT_ADMIN", "BRANCH_ADMIN", "STAFF"}:
            raise PermissionDenied("Your role cannot access devices.")

        if self.role != "TENANT_ADMIN" and self.branch_id is None:
            raise PermissionDenied("Your account is not assigned to a branch.")

        if self.role == "STAFF" and request.method == "DELETE":
            raise PermissionDenied("Staff cannot deactivate devices.")

    def get_serializer_class(self):
        if self.action in {"list", "retrieve"}:
            return DeviceReadSerializer

        return DeviceRegistrationSerializer

    def get_queryset(self):
        if self.action in {"list", "retrieve"}:
            devices = (
                BiometricDevice.objects
                .filter(tenant=self.tenant)
                .select_related("registration__branch", "registration__connection")
                .order_by("name", "pk")
            )

            if self.role == "TENANT_ADMIN":
                return devices.filter(
                    Q(registration__isnull=True)
                    | Q(registration__branch__tenant=self.tenant)
                )

            return devices.filter(
                registration__branch_id=self.branch_id,
                registration__branch__tenant=self.tenant,
            )

        registrations = (
            DeviceRegistration.objects
            .filter(device__tenant=self.tenant, branch__tenant=self.tenant)
            .select_related("device", "branch", "connection")
            .order_by("device__name", "device_id")
        )

        if self.role != "TENANT_ADMIN":
            registrations = registrations.filter(branch_id=self.branch_id)

        return registrations

    def get_object(self):
        if self.action != "retrieve":
            return super().get_object()

        device = get_object_or_404(
            self.filter_queryset(self.get_queryset()),
            pk=self.kwargs[self.lookup_url_kwarg],
        )
        self.check_object_permissions(self.request, device)
        return device

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["tenant"] = self.tenant
        return context

    def destroy(self, request, *args, **kwargs):
        registration = self.get_object()

        try:
            with transaction.atomic():
                device = get_object_or_404(
                    BiometricDevice.objects.select_for_update(),
                    pk=registration.device_id,
                    tenant=self.tenant,
                )

                registration = get_object_or_404(
                    self.get_queryset().select_for_update(of=("self",)),
                    pk=registration.pk,
                    device_id=device.pk,
                )

                _, registration_deleted = registration.delete()
                _, device_deleted = device.delete()

                allowed = {
                    DeviceRegistration._meta.label,
                    BiometricDevice._meta.label,
                }
                if (set(registration_deleted) | set(device_deleted)) - allowed:
                    transaction.set_rollback(True)
                    return Response(
                        {"detail": "This device has linked records and cannot be deleted."},
                        status=status.HTTP_409_CONFLICT,
                    )

        except IntegrityError:
            return Response(
                {"detail": "This device has linked records and cannot be deleted."},
                status=status.HTTP_409_CONFLICT,
            )

        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_path="test")
    def test_connection(self, request, *args, **kwargs):
        registration = self.get_object()
        device = registration.device
        connection = registration.connection

        if not device.is_active:
            return Response(
                {"detail": "Activate the device before testing its connection."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if registration.connection_type != DeviceRegistration.ConnectionType.ESSL_SOAP:
            return Response(
                {"detail": "This live test supports eSSL SOAP devices."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        location = device.location.strip()

        if not location:
            return Response(
                {"detail": "Enter the eSSL location before testing this device."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from adminapp.views import parse_essl_attendance_logs

        today = timezone.localdate(timezone=INDIA_TIMEZONE)
        dates_to_check = {today}

        last_imported_punch = (
            Attendance.objects.filter(
                tenant=self.tenant,
                device_id=device.pk,
            )
            .order_by("-punch_time")
            .values_list("punch_time", flat=True)
            .first()
        )

        if last_imported_punch is not None:
            dates_to_check.add(
                timezone.localdate(last_imported_punch, INDIA_TIMEZONE)
            )
        expected_name = (
            registration.external_device_name.strip() or device.name.strip()
        ).casefold()

        latest_punch = None

        try:
            for log_date in sorted(dates_to_check):
                raw_logs = get_device_logs(
                    tenant_id=self.tenant.pk,
                    connection=connection,
                    location=location,
                    log_date=log_date,
                )
                checked_at = timezone.now()

                for punch in parse_essl_attendance_logs(raw_logs):
                    raw_data = punch.get("raw_data") or {}
                    name = str(raw_data.get("device_name") or "").strip().casefold()
                    punch_time = punch.get("punch_time")

                    if name != expected_name or punch_time is None:
                        continue

                    if punch_time > checked_at:
                        continue

                    if latest_punch is None or punch_time > latest_punch:
                        latest_punch = punch_time

        except Exception:
            logger.exception("SOAP connection test failed for device %s", device.pk)
            return Response(
                {"detail": "Unable to test this eSSL SOAP connection."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        # -------------------------------------------------
        # No matching device punch found
        # -------------------------------------------------

        if latest_punch is None:

            return Response({
                "connected": True,
                "verified": False,
                "verified_at": None,
                "recent_punch_received": False,
                "last_punch_at": None,
                "message": (
                    f"{device.name} is unverified."
                ),
            })

        # -------------------------------------------------
        # Check whether latest punch belongs to today
        # -------------------------------------------------

        latest_punch_date = timezone.localdate(
            latest_punch,
            timezone=INDIA_TIMEZONE
        )

        if latest_punch_date != today:

            return Response({
                "connected": True,
                "verified": False,
                "verified_at": None,
                "recent_punch_received": False,
                "last_punch_at": latest_punch,
                "message": (
                    f"{device.name}: SOAP connection successful, "
                    "but no attendance punch was received today."
                ),
            })

        # -------------------------------------------------
        # Save fresh verification time
        # -------------------------------------------------

        verified_at = timezone.now()

        # Save the result only if the configuration we tested is still current.
        matching_registration = DeviceRegistration.objects.filter(
            pk=registration.pk,
            device_id=device.pk,
            device__tenant=self.tenant,
            device__is_active=True,
            device__name=device.name,
            device__location=device.location,
            branch_id=registration.branch_id,
            branch__tenant=self.tenant,
            connection_type=registration.connection_type,
            connection_id=registration.connection_id,
            external_device_name=registration.external_device_name,
        )

        if connection is not None:
            matching_registration = matching_registration.filter(
                connection__tenant=self.tenant,
                connection__is_active=True,
                connection__updated_at=connection.updated_at,
            )

        if not matching_registration.update(verified_at=verified_at):
            return Response(
                {"detail": "The device settings changed during the test. Try again."},
                status=status.HTTP_409_CONFLICT,
            )

        return Response({
            "connected": True,
            "verified": True,
            "verified_at": verified_at,
            "recent_punch_received": True,
            "last_punch_at": latest_punch,
            "message": f"{device.name} verified. A recent punch was received.",
        })