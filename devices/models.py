from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from adminapp.models import TenantBaseModel


class BiometricConnection(TenantBaseModel):
    class ConnectionType(models.TextChoices):
        SOAP = "SOAP", "eSSL SOAP"
        TCP = "TCP", "Direct TCP/IP"
        ISAPI = "ISAPI", "Hikvision ISAPI"

    class IsapiScheme(models.TextChoices):
        HTTP = "http", "HTTP"
        HTTPS = "https", "HTTPS"

    name = models.CharField(max_length=150)

    connection_type = models.CharField(
        max_length=10,
        choices=ConnectionType.choices,
    )

    soap_url = models.URLField(max_length=500, blank=True, default="")
    approved_soap_url = models.URLField(
    max_length=500,
    blank=True,
    default="",
    editable=False,
)
    soap_username = models.CharField(max_length=255, blank=True, default="")

    encrypted_password = models.TextField(blank=True, default="", editable=False)
    credential_key = models.CharField(max_length=255, blank=True, default="")

    ip_address = models.GenericIPAddressField(
        protocol="IPv4",
        null=True,
        blank=True,
    )
    port = models.PositiveIntegerField(
        default=4370,
        validators=[MinValueValidator(1), MaxValueValidator(65535)],
    )

    isapi_username = models.CharField(max_length=255, blank=True, default="")
    isapi_scheme = models.CharField(
        max_length=5,
        choices=IsapiScheme.choices,
        default=IsapiScheme.HTTPS,
    )

    timeout = models.PositiveIntegerField(
        default=30,
        validators=[MinValueValidator(1), MaxValueValidator(60)],
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "name"],
                name="mr_unique_biometric_connection_name",
            ),
            models.CheckConstraint(
                condition=models.Q(port__gte=1, port__lte=65535),
                name="mr_valid_biometric_connection_port",
            ),
            models.CheckConstraint(
                condition=models.Q(timeout__gte=1, timeout__lte=60),
                name="mr_valid_biometric_connection_timeout",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.get_connection_type_display()})"


class DeviceRegistration(models.Model):
    class ConnectionType(models.TextChoices):
        ESSL_SOAP = "ESSL_SOAP", "eSSL SOAP"
        ZK_TCP = "ZK_TCP", "ZK TCP"
        ISAPI = "ISAPI", "Hikvision ISAPI"

    device = models.OneToOneField(
        "adminapp.BiometricDevice",
        on_delete=models.CASCADE,
        related_name="registration",
    )
    branch = models.ForeignKey(
        "adminapp.Branch",
        on_delete=models.PROTECT,
        related_name="device_registrations",
    )
    connection = models.ForeignKey(
        "devices.BiometricConnection",
        on_delete=models.PROTECT,
        related_name="registrations",
        null=True,
        blank=True,
    )
    external_device_name = models.CharField(
        max_length=150,
        blank=True,
        default="",
    )

    # Keep these fields for registrations created by the existing MR Gym API.
    connection_type = models.CharField(
        max_length=20,
        choices=ConnectionType.choices,
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    port = models.PositiveIntegerField(
        default=4370,
        validators=[MinValueValidator(1), MaxValueValidator(65535)],
    )
    verified_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return str(self.device)