from getpass import getpass

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from zk.exception import ZKError

from devices.models import DeviceRegistration
from devices.zk_service import verify_zk_device


class Command(BaseCommand):
    help = "Verify a registered ZK TCP device and record the result."

    def add_arguments(self, parser):
        parser.add_argument("--tenant-id", required=True)
        parser.add_argument("--device-id", required=True)
        parser.add_argument("--prompt-password", action="store_true")

    def handle(self, *args, **options):
        queryset = DeviceRegistration.objects.filter(
            device_id=options["device_id"],
            device__tenant_id=options["tenant_id"],
            branch__tenant_id=options["tenant_id"],
            device__is_active=True,
            connection_type=DeviceRegistration.ConnectionType.ZK_TCP,
        ).select_related("device")

        registration = queryset.first()
        if registration is None:
            raise CommandError("Active ZK TCP registration not found.")

        password = 0

        try:
            if options["prompt_password"]:
                password = int(getpass("ZK communication password: "))

            serial = verify_zk_device(
                ip_address=registration.ip_address,
                port=registration.port,
                expected_serial=registration.device.serial_number,
                password=password,
            )
        except (OSError, ValueError, ZKError) as exc:
            raise CommandError(f"Device verification failed. {exc}") from exc

        updated = queryset.filter(
            branch_id=registration.branch_id,
            ip_address=registration.ip_address,
            port=registration.port,
            device__serial_number=registration.device.serial_number,
        ).update(verified_at=timezone.now())

        if not updated:
            raise CommandError(
                "The registration changed during verification. Run it again."
            )

        self.stdout.write(self.style.SUCCESS(f"Verified device {serial}."))