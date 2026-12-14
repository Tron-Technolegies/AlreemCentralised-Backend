# import xml.etree.ElementTree as ET
# from ipaddress import IPv4Address

# import requests
# from django.conf import settings
# from requests.auth import HTTPDigestAuth

# from .credentials import decrypt_password
# from .models import DeviceRegistration
# from .zk_service import verify_zk_device


# def verify_direct_device(registration, tenant_id):
#     address = str(IPv4Address(registration.ip_address))
#     port = int(registration.port)
#     allowed = getattr(settings, "DIRECT_DEVICE_ENDPOINTS", {}).get(tenant_id, ())

#     if (address, port) not in allowed:
#         raise ValueError("This device endpoint is not approved for this tenant.")

#     connection = registration.connection
#     if connection is not None and (
#         connection.tenant_id != tenant_id or not connection.is_active
#     ):
#         raise ValueError("The saved connection is invalid or inactive.")

#     expected_serial = registration.device.serial_number.strip()
#     if not expected_serial:
#         raise ValueError("Enter the device serial number before testing.")

#     if registration.connection_type == DeviceRegistration.ConnectionType.ZK_TCP:
#         password = (
#             int(decrypt_password(connection.encrypted_password))
#             if connection and connection.encrypted_password
#             else 0
#         )
#         verify_zk_device(address, port, expected_serial, password=password)
#         return

#     if registration.connection_type != DeviceRegistration.ConnectionType.ISAPI:
#         raise ValueError("Unsupported direct device connection type.")

#     if not connection or not connection.isapi_username or not connection.encrypted_password:
#         raise ValueError("Save the Hikvision login settings before testing.")

#     scheme = connection.isapi_scheme
#     if scheme not in {"http", "https"}:
#         raise ValueError("Select HTTP or HTTPS for the Hikvision connection.")

#     url = f"{scheme}://{address}:{port}/ISAPI/System/deviceInfo"
#     auth = HTTPDigestAuth(
#         connection.isapi_username,
#         decrypt_password(connection.encrypted_password),
#     )

#     limit = 64 * 1024
#     with requests.Session() as session:
#         session.trust_env = False
#         with session.get(
#             url,
#             auth=auth,
#             timeout=connection.timeout,
#             allow_redirects=False,
#             stream=True,
#         ) as response:
#             response.raise_for_status()
#             if response.status_code != 200:
#                 raise ValueError("Unexpected response from the Hikvision device.")

#             body = bytearray()
#             for chunk in response.iter_content(chunk_size=4096):
#                 body.extend(chunk)
#                 if len(body) > limit:
#                     raise ValueError("The Hikvision device information is too large.")

#     root = ET.fromstring(body)
#     actual_serial = next(
#         (
#             (node.text or "").strip()
#             for node in root.iter()
#             if node.tag.rsplit("}", 1)[-1] == "serialNumber"
#         ),
#         "",
#     )

#     if actual_serial != expected_serial:
#         raise ValueError("The Hikvision serial does not match the registered device.")