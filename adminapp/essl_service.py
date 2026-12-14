import logging
import xml.etree.ElementTree as ET

import requests
from django.conf import settings
from django.utils import timezone
from devices.credentials import decrypt_password
from devices.models import BiometricConnection
from devices.credentials import decrypt_password
from devices.models import BiometricConnection, DeviceRegistration

from .models import BiometricEmployeeMapping


logger = logging.getLogger(__name__)

SOAP_NAMESPACE = "http://schemas.xmlsoap.org/soap/envelope/"
SERVICE_NAMESPACE = "http://tempuri.org/"


def call_essl(method, parameters, *, connection):
    endpoint = connection.soap_url.strip()

    if not endpoint or not parameters.get("UserName") or not parameters.get("Password"):
        raise RuntimeError("The saved eSSL SOAP connection is incomplete.")

    if endpoint != connection.approved_soap_url:
        raise RuntimeError("The saved SOAP URL needs administrator approval.")

    envelope = ET.Element(f"{{{SOAP_NAMESPACE}}}Envelope")
    body = ET.SubElement(envelope, f"{{{SOAP_NAMESPACE}}}Body")
    operation = ET.SubElement(body, f"{{{SERVICE_NAMESPACE}}}{method}")

    for key, value in parameters.items():
        element = ET.SubElement(operation, f"{{{SERVICE_NAMESPACE}}}{key}")
        element.text = str(value)

    payload = ET.tostring(envelope, encoding="utf-8", xml_declaration=True)

    response = requests.post(
        endpoint,
        data=payload,
        headers={
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": f'"{SERVICE_NAMESPACE}{method}"',
        },
        timeout=connection.timeout,
        allow_redirects=False,
    )

    if 300 <= response.status_code < 400:
        raise RuntimeError("The eSSL SOAP endpoint returned a redirect.")

    response.raise_for_status()

    root = ET.fromstring(response.content)

    if root.find(f".//{{{SOAP_NAMESPACE}}}Fault") is not None:
        raise RuntimeError("The eSSL server returned a SOAP fault.")

    result = root.find(f".//{{{SERVICE_NAMESPACE}}}{method}Result")

    if result is None:
        raise RuntimeError(f"Missing {method}Result in the eSSL response.")

    return (result.text or "").strip()


def get_soap_registration(
    *,
    tenant_id,
    device_id=None,
    branch_id=None,
    serial_number=None,
):
    if tenant_id is None:
        raise ValueError("A tenant is required to select an eSSL device.")

    registrations = DeviceRegistration.objects.filter(
        device__tenant_id=tenant_id,
        device__is_active=True,
        branch__tenant_id=tenant_id,
        connection_type=DeviceRegistration.ConnectionType.ESSL_SOAP,
        connection__tenant_id=tenant_id,
        connection__connection_type=BiometricConnection.ConnectionType.SOAP,
        connection__is_active=True,
    ).select_related("device", "connection")

    if branch_id is not None:
        registrations = registrations.filter(branch_id=branch_id)

    if device_id is not None:
        registrations = registrations.filter(device_id=device_id)

    if serial_number is not None:
        registrations = registrations.filter(device__serial_number=serial_number)

    matches = list(registrations.order_by("pk")[:2])

    if not matches:
        raise ValueError(
            "No active device with a saved eSSL SOAP connection was found."
        )

    if len(matches) > 1:
        raise ValueError("Select an eSSL device for this operation.")

    return matches[0]


def call_saved_soap(method, parameters, *, tenant_id, connection):
    if (
        tenant_id is None
        or connection is None
        or connection.tenant_id != tenant_id
        or connection.connection_type != BiometricConnection.ConnectionType.SOAP
        or not connection.is_active
    ):
        raise ValueError("Select a device with an active saved eSSL SOAP connection.")

    return call_essl(
        method,
        {
            **parameters,
            "UserName": connection.soap_username,
            "Password": decrypt_password(connection.encrypted_password),
        },
        connection=connection,
    )
def get_device_logs(*, tenant_id, connection, location, log_date):
    if (
        tenant_id is None
        or connection is None
        or connection.tenant_id != tenant_id
        or connection.connection_type != BiometricConnection.ConnectionType.SOAP
        or not connection.is_active
    ):
        raise ValueError("Select a device with an active saved eSSL SOAP connection.")

    if not connection.encrypted_password:
        raise ValueError("Save the eBioServer SOAP password before testing.")

    result = call_essl(
        "GetDeviceLogs",
        {
            "UserName": connection.soap_username,
            "Password": decrypt_password(connection.encrypted_password),
            "Location": location,
            "LogDate": log_date.isoformat(),
        },
        connection=connection,
    )

    if result.casefold() == "error":
        raise RuntimeError("eBioServer rejected GetDeviceLogs for this connection.")

    return result


def get_employee_codes(*, registration):
    device = registration.device
    location = device.location.strip()

    if not location:
        raise ValueError("Enter the eSSL location for this device.")

    result = call_saved_soap(
        "GetEmployeeCodes",
        {"EmployeeLocation": location},
        tenant_id=device.tenant_id,
        connection=registration.connection,
    )

    return list(dict.fromkeys(
        code.strip()
        for code in result.split(",")
        if code.strip()
    ))


def get_employee_details(employee_code, *, registration):
    result = call_saved_soap(
        "GetEmployeeDetails",
        {"EmployeeCode": str(employee_code)},
        tenant_id=registration.device.tenant_id,
        connection=registration.connection,
    )

    details = {}

    for item in result.split(","):
        key, separator, value = item.partition("=")

        if separator:
            details[key.strip()] = value.strip()

    return {
        "employee_code": str(employee_code),
        "name": details.get("EmployeeName", ""),
        "location": details.get("EmployeeLocation", ""),
        "role": details.get("EmployeeRole", ""),
        "raw_details": details,
    }


def get_all_employee_details(*, registration):
    employee_codes = get_employee_codes(registration=registration)
    employees = []
    errors = []

    for code in employee_codes:
        try:
            employees.append(get_employee_details(code, registration=registration))
        except Exception:
            logger.exception("eSSL employee lookup failed for code %s", code)
            errors.append({
                "employee_code": code,
                "error": "Unable to retrieve this employee from eSSL.",
            })

    return {
        "total_codes": len(employee_codes),
        "successful": len(employees),
        "failed": len(errors),
        "employees": employees,
        "errors": errors,
    }


def sync_essl_employees(*, tenant, registration):
    if tenant is None or registration.device.tenant_id != tenant.pk:
        raise ValueError("This device does not belong to the current tenant.")

    employee_codes = get_employee_codes(registration=registration)
    synced = 0
    failed = []

    for code in employee_codes:
        try:
            details = get_employee_details(code, registration=registration)

            BiometricEmployeeMapping.objects.update_or_create(
                tenant=tenant,
                essl_employee_code=str(code),
                defaults={
                    "essl_employee_name": details["name"].strip(),
                    "last_synced_at": timezone.now(),
                    "is_active": True,
                },
            )
            synced += 1
        except Exception:
            logger.exception("eSSL employee sync failed for code %s", code)
            failed.append({
                "employee_code": str(code),
                "error": "Unable to sync this employee from eSSL.",
            })

    return {
        "total_codes": len(employee_codes),
        "synced": synced,
        "failed_count": len(failed),
        "failed": failed,
    }


def add_essl_employee(
    employee_code,
    employee_name,
    employee_location=None,
    employee_role="",
    verification_type="",
    *,
    registration,
):
    device = registration.device
    saved_location = device.location.strip()

    if not saved_location:
        raise ValueError("Enter the eSSL location for this device.")

    if employee_location is not None and employee_location.strip() != saved_location:
        raise ValueError("The employee location must match the saved eSSL device location.")

    result = call_saved_soap(
        "UpdateEmployee",
        {
            "EmployeeCode": str(employee_code),
            "EmployeeName": employee_name,
            "EmployeeLocation": saved_location,
            "EmployeeRole": employee_role,
            "EmployeeVerificationType": verification_type,
        },
        tenant_id=device.tenant_id,
        connection=registration.connection,
    )

    if not result:
        raise RuntimeError("eSSL returned an empty UpdateEmployee response.")

    return result


def set_biometric_user_access(employee_code, serial_number, block=True, *, tenant_id):
    if not employee_code:
        raise ValueError("Employee code is required.")

    if not serial_number:
        raise ValueError("Device serial number is required.")

    registration = get_soap_registration(
        tenant_id=tenant_id,
        serial_number=str(serial_number),
    )

    result = call_saved_soap(
        "DeviceCommand_BlockUnBlockUser",
        {
            "DeviceSerialNumber": registration.device.serial_number,
            "EmployeeCode": str(employee_code),
            "BlockUser": "true" if block else "false",
        },
        tenant_id=tenant_id,
        connection=registration.connection,
    )

    if not result:
        raise RuntimeError("eSSL returned an empty block/unblock response.")

    return result


def block_essl_user(employee_code, serial_number, *, tenant_id):
    return set_biometric_user_access(
        employee_code=employee_code,
        serial_number=serial_number,
        block=True,
        tenant_id=tenant_id,
    )


def unblock_essl_user(employee_code, serial_number, *, tenant_id):
    return set_biometric_user_access(
        employee_code=employee_code,
        serial_number=serial_number,
        block=False,
        tenant_id=tenant_id,
    )