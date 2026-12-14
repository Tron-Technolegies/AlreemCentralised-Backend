from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from adminapp.models import BiometricDevice, Branch

from .credentials import encrypt_password
from .models import BiometricConnection, DeviceRegistration


CONNECTION_TYPE_MAP = {
    BiometricConnection.ConnectionType.SOAP:
        DeviceRegistration.ConnectionType.ESSL_SOAP,
    BiometricConnection.ConnectionType.TCP:
        DeviceRegistration.ConnectionType.ZK_TCP,
    BiometricConnection.ConnectionType.ISAPI:
        DeviceRegistration.ConnectionType.ISAPI,
}

DIRECT_CONNECTION_TYPES = {
    DeviceRegistration.ConnectionType.ZK_TCP,
    DeviceRegistration.ConnectionType.ISAPI,
}


class DeviceConnectionSerializer(serializers.ModelSerializer):
    password = serializers.CharField(
        write_only=True,
        required=False,
        allow_blank=True,
        trim_whitespace=False,
        max_length=255,
    )

    class Meta:
        model = BiometricConnection
        fields = [
            "name",
            "connection_type",
            "soap_url",
            "soap_username",
            "ip_address",
            "port",
            "isapi_username",
            "isapi_scheme",
            "timeout",
            "password",
        ]
        validators = []

    def validate(self, attrs):
        name = attrs.get("name")
        method = attrs.get("connection_type")

        if not name or not method:
            raise serializers.ValidationError(
                "Enter a connection name and select a connection method."
            )

        attrs.setdefault("timeout", 30)

        if method == BiometricConnection.ConnectionType.SOAP:
            errors = {}

            if not attrs.get("soap_url"):
                errors["soap_url"] = "Enter the eSSL SOAP URL."
            if not attrs.get("soap_username"):
                errors["soap_username"] = "Enter the eSSL username."

            if errors:
                raise serializers.ValidationError(errors)

            attrs["ip_address"] = None
            attrs["port"] = 4370
            attrs["isapi_username"] = ""
            attrs["isapi_scheme"] = "https"
            return attrs

        if not attrs.get("ip_address"):
            raise serializers.ValidationError({
                "ip_address": "Enter the device IP address."
            })

        attrs["soap_url"] = ""
        attrs["soap_username"] = ""

        if method == BiometricConnection.ConnectionType.ISAPI:
            if not attrs.get("isapi_username"):
                raise serializers.ValidationError({
                    "isapi_username": "Enter the Hikvision username."
                })

            scheme = attrs.setdefault("isapi_scheme", "https")
            attrs.setdefault("port", 443 if scheme == "https" else 80)
        else:
            attrs["isapi_username"] = ""
            attrs["isapi_scheme"] = "https"
            attrs.setdefault("port", 4370)

        return attrs


def save_device_connection(tenant, configuration, current_connection_id=None):
    values = configuration.copy()
    password = values.pop("password", None)
    method = values["connection_type"]
    current = None

    if current_connection_id is not None:
        current = (
            BiometricConnection.objects.select_for_update()
            .filter(pk=current_connection_id, tenant=tenant)
            .first()
        )

        if current is None:
            raise serializers.ValidationError({
                "configuration": "The current connection is invalid."
            })

        if current.registrations.count() > 1:
            raise serializers.ValidationError({
                "configuration": "This connection is shared by multiple devices."
            })

    same_method = current is not None and current.connection_type == method
    needs_password = method in {
        BiometricConnection.ConnectionType.SOAP,
        BiometricConnection.ConnectionType.ISAPI,
    }

    if needs_password and not password:
        if not same_method or not current.encrypted_password:
            raise serializers.ValidationError({
                "configuration": {"password": "Enter the connection password."}
            })

        # A blank password in the edit form keeps the saved SOAP/ISAPI password.
        password = None

    if password is not None:
        try:
            values["encrypted_password"] = encrypt_password(password) if password else ""
        except ImproperlyConfigured as exc:
            raise serializers.ValidationError({
                "configuration": "Password storage is unavailable."
            }) from exc
    elif current is not None and not same_method:
        values["encrypted_password"] = ""

    existing_names = BiometricConnection.objects.filter(
        tenant=tenant,
        name=values["name"],
    )
    if current is not None:
        existing_names = existing_names.exclude(pk=current.pk)

    duplicate_name_error = {
        "configuration": {
            "name": "A connection with this name already exists in your tenant."
        }
    }

    if existing_names.exists():
        raise serializers.ValidationError(duplicate_name_error)

    try:
        with transaction.atomic():
            if current is None:
                return BiometricConnection.objects.create(tenant=tenant, **values)

            for field, value in values.items():
                setattr(current, field, value)

            current.save(update_fields=[*values, "updated_at"])
            return current
    except IntegrityError:
        # A concurrent request may have taken the name after the first check.
        if existing_names.exists():
            raise serializers.ValidationError(duplicate_name_error)
        raise


class DeviceRegistrationSerializer(serializers.ModelSerializer):
    id = serializers.ReadOnlyField(source="device.pk")
    name = serializers.CharField(source="device.name", max_length=150)
    serial_number = serializers.CharField(source="device.serial_number", max_length=150)
    location = serializers.CharField(
        source="device.location",
        max_length=150,
        allow_blank=True,
        required=False,
    )
    is_active = serializers.BooleanField(source="device.is_active", required=False)
    is_attendance_device = serializers.BooleanField(
        source="device.is_attendance_device",
        required=False,
    )
    branch = serializers.PrimaryKeyRelatedField(queryset=Branch.objects.none())
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    connection_type = serializers.ChoiceField(
        choices=DeviceRegistration.ConnectionType.choices,
        required=False,
    )
    configuration = DeviceConnectionSerializer(
        source="connection",
        required=False,
    )

    class Meta:
        model = DeviceRegistration
        fields = [
            "id",
            "name",
            "serial_number",
            "location",
            "branch",
            "branch_name",
            "connection_type",
            "ip_address",
            "port",
            "external_device_name",
            "configuration",
            "is_active",
            "is_attendance_device",
            "verified_at",
        ]
        read_only_fields = ["verified_at"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        tenant = self.context.get("tenant")
        request = self.context.get("request")

        if tenant is None or request is None:
            return

        branches = Branch.objects.filter(tenant=tenant)

        if request.user.role != "TENANT_ADMIN":
            branches = branches.filter(pk=request.user.branch_id)

        self.fields["branch"].queryset = branches

    def validate(self, attrs):
        registration = self.instance
        device_data = attrs.get("device", {})
        user = self.context["request"].user

        if (
            user.role == "STAFF"
            and device_data.get("is_active") is False
            and (registration is None or registration.device.is_active)
        ):
            raise PermissionDenied("Staff cannot deactivate devices.")

        if registration is not None:
            serial_number = device_data.get("serial_number")
            if serial_number is not None and serial_number != registration.device.serial_number:
                raise serializers.ValidationError({
                    "serial_number": "Register a replacement device separately."
                })

        configuration = attrs.get("connection")

        if configuration is not None:
            attrs["connection_type"] = CONNECTION_TYPE_MAP[
                configuration["connection_type"]
            ]
            attrs["ip_address"] = configuration["ip_address"]
            attrs["port"] = configuration["port"]
        elif registration is not None and registration.connection_id is not None:
            connection_fields = ("connection_type", "ip_address", "port")

            if any(
                field in attrs and attrs[field] != getattr(registration, field)
                for field in connection_fields
            ):
                raise serializers.ValidationError({
                    "configuration": (
                        "Submit the connection configuration to change its "
                        "method, IP address, or port."
                    )
                })

        connection_type = attrs.get(
            "connection_type",
            registration.connection_type if registration is not None else None,
        )
        ip_address = attrs.get(
            "ip_address",
            registration.ip_address if registration is not None else None,
        )
        location = device_data.get(
            "location",
            registration.device.location if registration is not None else "",
        )
        is_attendance_device = device_data.get(
            "is_attendance_device",
            registration.device.is_attendance_device if registration is not None else False,
        )

        if connection_type is None:
            raise serializers.ValidationError({
                "connection_type": "Select a connection method."
            })

        if connection_type == DeviceRegistration.ConnectionType.ISAPI:
            if configuration is None and (
                registration is None or registration.connection_id is None
            ):
                raise serializers.ValidationError({
                    "configuration": "Enter the Hikvision connection settings."
                })

        if connection_type in DIRECT_CONNECTION_TYPES:
            if not ip_address:
                raise serializers.ValidationError({
                    "ip_address": "Enter the device IP address."
                })

            if is_attendance_device:
                raise serializers.ValidationError({
                    "is_attendance_device": (
                        "Only SOAP devices can use the current eSSL attendance sync."
                    )
                })
        else:
            if not location:
                raise serializers.ValidationError({
                    "location": "Enter the location configured in eSSL."
                })

            attrs["ip_address"] = None

        return attrs

    @transaction.atomic
    def create(self, validated_data):
        device_data = validated_data.pop("device")
        serial_number = device_data.pop("serial_number")
        configuration = validated_data.pop("connection", None)
        tenant = self.context["tenant"]
        user = self.context["request"].user

        device, created = BiometricDevice.objects.get_or_create(
            tenant=tenant,
            serial_number=serial_number,
            defaults=device_data,
        )
        device = BiometricDevice.objects.select_for_update().get(pk=device.pk)

        if DeviceRegistration.objects.filter(device=device).exists():
            raise serializers.ValidationError({
                "serial_number": "This device is already registered."
            })

        if not created:
            if user.role != "TENANT_ADMIN":
                raise PermissionDenied(
                    "Ask a tenant admin to assign this existing device to a branch."
                )

            if (
                validated_data["connection_type"] in DIRECT_CONNECTION_TYPES
                and device.is_attendance_device
            ):
                raise serializers.ValidationError({
                    "connection_type": (
                        "This serial belongs to an existing eSSL attendance "
                        "device. Register it as eSSL SOAP."
                    )
                })

            for field, value in device_data.items():
                setattr(device, field, value)

            if device_data:
                device.save(update_fields=list(device_data))

        if configuration is not None:
            saved_connection_id = None

            if user.role == "TENANT_ADMIN":
                identity_fields = (
                    "name",
                    "connection_type",
                    "ip_address",
                    "port",
                    "isapi_scheme",
                    "isapi_username",
                    "soap_url",
                    "soap_username",
                )
                saved_connection = (
                    BiometricConnection.objects.select_for_update()
                    .filter(
                        tenant=tenant,
                        is_active=True,
                        **{
                            field: configuration.get(field)
                            for field in identity_fields
                        },
                    )
                    .first()
                )

                if (
                    saved_connection is not None
                    and not saved_connection.registrations.exists()
                ):
                    saved_connection_id = saved_connection.pk

                    if not configuration.get("password"):
                        configuration = {**configuration, "password": None}

            validated_data["connection"] = save_device_connection(
                tenant,
                configuration,
                current_connection_id=saved_connection_id,
            )

        return DeviceRegistration.objects.create(device=device, **validated_data)

    @transaction.atomic
    def update(self, instance, validated_data):
        tenant = self.context["tenant"]
        user = self.context["request"].user

        device = BiometricDevice.objects.select_for_update().get(
            pk=instance.device_id,
            tenant=tenant,
        )
        registration = DeviceRegistration.objects.select_for_update().get(
            pk=instance.pk,
            device=device,
        )
        registration.device = device

        if user.role != "TENANT_ADMIN" and registration.branch_id != user.branch_id:
            raise PermissionDenied("You can only edit devices in your branch.")

        self.instance = registration
        validated_data = self.validate(validated_data)
        device_data = validated_data.pop("device", {})
        configuration = validated_data.pop("connection", None)

        connection_fields = (
            "branch",
            "connection_type",
            "ip_address",
            "port",
            "external_device_name",
        )
        connection_changed = any(
            field in validated_data and validated_data[field] != getattr(registration, field)
            for field in connection_fields
        )
        location_changed = (
            "location" in device_data and device_data["location"] != device.location
        )

        for field, value in device_data.items():
            setattr(device, field, value)

        if device_data:
            device.save(update_fields=list(device_data))

        if configuration is not None:
            validated_data["connection"] = save_device_connection(
                tenant,
                configuration,
                current_connection_id=registration.connection_id,
            )

        if configuration is not None or connection_changed or location_changed:
            validated_data["verified_at"] = None

        return super().update(registration, validated_data)


class DeviceReadSerializer(serializers.ModelSerializer):
    branch = serializers.ReadOnlyField(source="registration.branch_id", default=None)
    branch_name = serializers.ReadOnlyField(
        source="registration.branch.name",
        default=None,
    )
    connection_type = serializers.ReadOnlyField(
        source="registration.connection_type",
        default=None,
    )
    ip_address = serializers.IPAddressField(
        source="registration.ip_address",
        read_only=True,
        default=None,
    )
    port = serializers.ReadOnlyField(source="registration.port", default=None)
    external_device_name = serializers.ReadOnlyField(
        source="registration.external_device_name",
        default=None,
    )
    configuration = DeviceConnectionSerializer(
        source="registration.connection",
        read_only=True,
        default=None,
    )
    verified_at = serializers.DateTimeField(
        source="registration.verified_at",
        read_only=True,
        default=None,
    )

    class Meta:
        model = BiometricDevice
        fields = [
            "id",
            "name",
            "serial_number",
            "location",
            "branch",
            "branch_name",
            "connection_type",
            "ip_address",
            "port",
            "external_device_name",
            "configuration",
            "is_active",
            "is_attendance_device",
            "verified_at",
            "last_synced_at",
        ]