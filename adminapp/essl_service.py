import logging
import xml.etree.ElementTree as ET

from datetime import date, datetime, time

import requests

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from devices.credentials import decrypt_password

from devices.models import (
    BiometricConnection,
    DeviceRegistration,
)

from .models import BiometricEmployeeMapping


logger = logging.getLogger(__name__)


SOAP_NAMESPACE = "http://schemas.xmlsoap.org/soap/envelope/"

SERVICE_NAMESPACE = "http://tempuri.org/"


# =====================================================
# CENTRAL ESSL SOAP COMMUNICATION
# =====================================================

def call_essl(method, parameters, *, connection):

    # -------------------------------------------------
    # Central biometric write protection
    # -------------------------------------------------

    read_only_methods = {
        "GetDeviceLogs",
        "GetDeviceList",
        "GetEmployeeCodes",
        "GetEmployeeDetails",
        "GetEmployeePunchLogs",
    }

    if method not in read_only_methods:

        if not getattr(
            settings,
            "BIOMETRIC_DEVICE_WRITES_ENABLED",
            False
        ):

            raise RuntimeError(
                f"SOAP write operation '{method}' "
                "is currently disabled."
            )

    # -------------------------------------------------
    # Validate saved SOAP configuration
    # -------------------------------------------------

    endpoint = connection.soap_url.strip()

    if (
        not endpoint
        or not parameters.get("UserName")
        or not parameters.get("Password")
    ):

        raise RuntimeError(
            "The saved eSSL SOAP connection is incomplete."
        )

    if endpoint != connection.approved_soap_url:

        raise RuntimeError(
            "The saved SOAP URL needs administrator approval."
        )

    # -------------------------------------------------
    # Build SOAP request
    # -------------------------------------------------

    envelope = ET.Element(
        f"{{{SOAP_NAMESPACE}}}Envelope"
    )

    body = ET.SubElement(
        envelope,
        f"{{{SOAP_NAMESPACE}}}Body"
    )

    operation = ET.SubElement(
        body,
        f"{{{SERVICE_NAMESPACE}}}{method}"
    )

    for key, value in parameters.items():

        element = ET.SubElement(
            operation,
            f"{{{SERVICE_NAMESPACE}}}{key}"
        )

        element.text = str(value)

    payload = ET.tostring(
        envelope,
        encoding="utf-8",
        xml_declaration=True
    )

    # -------------------------------------------------
    # Send SOAP request
    # -------------------------------------------------

    response = requests.post(
        endpoint,
        data=payload,
        headers={
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": (
                f'"{SERVICE_NAMESPACE}{method}"'
            ),
        },
        timeout=connection.timeout,
        allow_redirects=False,
    )

    # -------------------------------------------------
    # Validate HTTP response
    # -------------------------------------------------

    if 300 <= response.status_code < 400:

        raise RuntimeError(
            "The eSSL SOAP endpoint returned a redirect."
        )

    response.raise_for_status()

    # -------------------------------------------------
    # Parse SOAP response
    # -------------------------------------------------

    root = ET.fromstring(response.content)

    if root.find(
        f".//{{{SOAP_NAMESPACE}}}Fault"
    ) is not None:

        raise RuntimeError(
            "The eSSL server returned a SOAP fault."
        )

    result = root.find(
        f".//{{{SERVICE_NAMESPACE}}}{method}Result"
    )

    if result is None:

        raise RuntimeError(
            f"Missing {method}Result in the eSSL response."
        )

    return (
        result.text or ""
    ).strip()


# =====================================================
# GET SAVED SOAP REGISTRATION
# =====================================================

def get_soap_registration(
    *,
    tenant_id,
    device_id=None,
    branch_id=None,
    serial_number=None,
):

    # -------------------------------------------------
    # Validate tenant
    # -------------------------------------------------

    if tenant_id is None:

        raise ValueError(
            "A tenant is required to select an eSSL device."
        )

    # -------------------------------------------------
    # Find active tenant-specific registrations
    # -------------------------------------------------

    registrations = (
        DeviceRegistration.objects.filter(
            device__tenant_id=tenant_id,
            device__is_active=True,

            branch__tenant_id=tenant_id,
            branch__is_active=True,

            connection_type=(
                DeviceRegistration.ConnectionType.ESSL_SOAP
            ),

            connection__tenant_id=tenant_id,

            connection__connection_type=(
                BiometricConnection.ConnectionType.SOAP
            ),

            connection__is_active=True,
        )
        .select_related(
            "device",
            "branch",
            "connection",
        )
    )

    # -------------------------------------------------
    # Apply filters
    # -------------------------------------------------

    if branch_id is not None:

        registrations = registrations.filter(
            branch_id=branch_id
        )

    if device_id is not None:

        registrations = registrations.filter(
            device_id=device_id
        )

    if serial_number is not None:

        serial_number = str(
            serial_number
        ).strip()

        if not serial_number:

            raise ValueError(
                "Device serial number is required."
            )

        registrations = registrations.filter(
            device__serial_number=serial_number
        )

    # -------------------------------------------------
    # Resolve unique device
    # -------------------------------------------------

    matches = list(
        registrations.order_by("pk")[:2]
    )

    if not matches:

        raise ValueError(
            "No active device with a saved eSSL SOAP "
            "connection was found."
        )

    if len(matches) > 1:

        raise ValueError(
            "Select an eSSL device for this operation."
        )

    return matches[0]


# =====================================================
# CALL SAVED SOAP CONNECTION
# =====================================================

def call_saved_soap(
    method,
    parameters,
    *,
    tenant_id,
    connection
):

    if (
        tenant_id is None
        or connection is None
        or connection.tenant_id != tenant_id
        or connection.connection_type
        != BiometricConnection.ConnectionType.SOAP
        or not connection.is_active
    ):

        raise ValueError(
            "Select a device with an active saved "
            "eSSL SOAP connection."
        )

    soap_parameters = {
        **parameters,
        "UserName": connection.soap_username,
        "Password": decrypt_password(
            connection.encrypted_password
        ),
    }

    if method == "DeviceCommand_BlockUnBlockUser":

        soap_parameters = {
            key: soap_parameters[key]
            for key in (
                "UserName",
                "Password",
                "DeviceSerialNumber",
                "EmployeeCode",
                "BlockUser",
            )
        }

    return call_essl(
        method,
        soap_parameters,
        connection=connection,
    )


# =====================================================
# GET DEVICE ATTENDANCE LOGS
# =====================================================

def get_device_logs(
    *,
    tenant_id,
    connection,
    location,
    log_date
):

    if (
        tenant_id is None
        or connection is None
        or connection.tenant_id != tenant_id
        or connection.connection_type
        != BiometricConnection.ConnectionType.SOAP
        or not connection.is_active
    ):

        raise ValueError(
            "Select a device with an active saved "
            "eSSL SOAP connection."
        )

    if not connection.encrypted_password:

        raise ValueError(
            "Save the eBioServer SOAP password before testing."
        )

    result = call_essl(
        "GetDeviceLogs",
        {
            "UserName": connection.soap_username,

            "Password": decrypt_password(
                connection.encrypted_password
            ),

            "Location": location,

            "LogDate": log_date.isoformat(),
        },
        connection=connection,
    )

    if result.casefold() == "error":

        raise RuntimeError(
            "eBioServer rejected GetDeviceLogs "
            "for this connection."
        )

    return result


# =====================================================
# GET EMPLOYEE CODES
# =====================================================

def get_employee_codes(*, registration):

    device = registration.device

    location = device.location.strip()

    # -------------------------------------------------
    # Validate location
    # -------------------------------------------------

    if not location:

        raise ValueError(
            "Enter the eSSL location for this device."
        )

    # -------------------------------------------------
    # Fetch employee codes
    # -------------------------------------------------

    result = call_saved_soap(
        "GetEmployeeCodes",
        {
            "EmployeeLocation": location
        },
        tenant_id=device.tenant_id,
        connection=registration.connection,
    )

    if result.strip().casefold() == "error":

        raise RuntimeError(
            "eBioServer rejected GetEmployeeCodes."
        )

    # -------------------------------------------------
    # Return unique employee codes
    # -------------------------------------------------

    employee_codes = list(dict.fromkeys(
        code.strip()
        for code in result.split(",")
        if code.strip()
    ))

    return employee_codes


# =====================================================
# GET EMPLOYEE DETAILS
# =====================================================

def get_employee_details(
    employee_code,
    *,
    registration
):

    employee_code = str(
        employee_code or ""
    ).strip()

    # -------------------------------------------------
    # Validate employee code
    # -------------------------------------------------

    if not employee_code:

        raise ValueError(
            "Employee code is required."
        )

    # -------------------------------------------------
    # Fetch employee details
    # -------------------------------------------------

    result = call_saved_soap(
        "GetEmployeeDetails",
        {
            "EmployeeCode": employee_code
        },
        tenant_id=registration.device.tenant_id,
        connection=registration.connection,
    )

    if not result or result.strip().casefold() == "error":

        raise RuntimeError(
            f"Unable to retrieve eSSL employee "
            f"details for code {employee_code}."
        )

    # -------------------------------------------------
    # Parse employee details
    # -------------------------------------------------

    details = {}

    for item in result.split(","):

        key, separator, value = item.partition("=")

        if separator:

            details[key.strip()] = value.strip()

    if not details:

        raise RuntimeError(
            f"Invalid employee details received "
            f"for code {employee_code}."
        )

    # -------------------------------------------------
    # Validate employee name
    # -------------------------------------------------

    employee_name = details.get(
        "EmployeeName",
        ""
    ).strip()

    if not employee_name:

        raise RuntimeError(
            f"Employee name is missing for "
            f"eSSL code {employee_code}."
        )

    # -------------------------------------------------
    # Validate returned employee code
    # -------------------------------------------------

    returned_code = details.get(
        "EmployeeCode",
        ""
    ).strip()

    if returned_code and returned_code != employee_code:

        raise RuntimeError(
            f"eSSL employee code mismatch for "
            f"code {employee_code}."
        )

    return {
        "employee_code": employee_code,
        "name": employee_name,
        "location": details.get("EmployeeLocation", ""),
        "role": details.get("EmployeeRole", ""),
        "raw_details": details,
    }


# =====================================================
# NORMALIZE EMPLOYEE IDENTITY
# =====================================================

def normalize_essl_identity(value):

    return " ".join(
        str(value or "").split()
    ).casefold()


# =====================================================
# VERIFY REMOTE EMPLOYEE IDENTITY
# =====================================================

def verify_essl_employee_identity(
    employee_code,
    *,
    registration,
    expected_employee_name,
    employee_details=None
):

    employee_code = str(
        employee_code or ""
    ).strip()

    expected_name = normalize_essl_identity(
        expected_employee_name
    )

    # -------------------------------------------------
    # Validate expected identity
    # -------------------------------------------------

    if not employee_code:

        raise ValueError(
            "Employee code is required."
        )

    if not expected_name:

        raise ValueError(
            "Verified biometric employee name is missing."
        )

    # -------------------------------------------------
    # Retrieve current remote employee details
    # READ-ONLY SOAP operation
    # -------------------------------------------------

    if employee_details is None:

        employee_details = get_employee_details(
            employee_code,
            registration=registration,
        )

    # -------------------------------------------------
    # Validate response
    # -------------------------------------------------

    if not isinstance(employee_details, dict):

        raise RuntimeError(
            "Invalid biometric employee details."
        )

    details = employee_details.get(
        "raw_details"
    )

    if not isinstance(details, dict):

        raise RuntimeError(
            "Invalid biometric employee identity response."
        )

    # -------------------------------------------------
    # Validate employee code
    # -------------------------------------------------

    returned_code = str(
        details.get("EmployeeCode", "")
    ).strip()

    if returned_code and returned_code != employee_code:

        raise RuntimeError(
            "Remote biometric employee code mismatch."
        )

    # -------------------------------------------------
    # Validate employee name
    # -------------------------------------------------

    remote_name = normalize_essl_identity(
        details.get("EmployeeName")
    )

    if not remote_name or remote_name != expected_name:

        raise RuntimeError(
            "Remote biometric employee name does not "
            "match the verified employee mapping."
        )

    # -------------------------------------------------
    # Validate employee location
    # -------------------------------------------------

    remote_location = normalize_essl_identity(
        details.get("EmployeeLocation")
    )

    device_location = normalize_essl_identity(
        registration.device.location
    )

    if (
        not remote_location
        or not device_location
        or remote_location != device_location
    ):

        raise RuntimeError(
            "Remote biometric employee location does not "
            "match the registered device location."
        )

    return employee_details


# =====================================================
# UPDATE ESSL EMPLOYEE EXPIRY DATE
# =====================================================

def update_essl_employee_expiry(
    employee_code,
    expiry_date,
    *,
    registration,
    expected_employee_name=None
):

    employee_code = str(
        employee_code or ""
    ).strip()

    # -------------------------------------------------
    # Validate inputs
    # -------------------------------------------------

    if not employee_code:

        raise ValueError(
            "Employee code is required."
        )

    if (
        not isinstance(expiry_date, date)
        or isinstance(expiry_date, datetime)
    ):

        raise ValueError(
            "A valid expiry date is required."
        )

    # -------------------------------------------------
    # Retrieve existing employee details
    # -------------------------------------------------

    employee = get_employee_details(
        employee_code,
        registration=registration,
    )

    # -------------------------------------------------
    # Verify remote employee identity before updating
    # -------------------------------------------------

    if expected_employee_name is not None:

        verify_essl_employee_identity(
            employee_code,
            registration=registration,
            expected_employee_name=expected_employee_name,
            employee_details=employee,
        )

    existing = employee["raw_details"]

    # -------------------------------------------------
    # Validate existing employee information
    # -------------------------------------------------

    required_fields = [
        "EmployeeName",
        "EmployeeLocation",
        "EmployeeRole",
        "EmployeeVerificationType",
        "EmployeeExpiryFrom",
        "EmployeeExpiryTo",
    ]

    for field in required_fields:

        if not str(
            existing.get(field, "")
        ).strip():

            raise RuntimeError(
                f"Existing eSSL employee field "
                f"{field} is missing."
            )

    # -------------------------------------------------
    # Validate employee location
    # -------------------------------------------------

    if (
        normalize_essl_identity(
            existing["EmployeeLocation"]
        )
        != normalize_essl_identity(
            registration.device.location
        )
    ):

        raise RuntimeError(
            "Employee location does not match "
            "the registered device location."
        )

    # -------------------------------------------------
    # Preserve existing expiry start date
    # -------------------------------------------------

    expiry_from = existing["EmployeeExpiryFrom"]

    try:

        existing_start = datetime.fromisoformat(
            expiry_from
        )

        existing_end = datetime.fromisoformat(
            existing["EmployeeExpiryTo"]
        )

    except (ValueError, TypeError) as exc:

        raise RuntimeError(
            "Unable to parse existing eSSL expiry dates."
        ) from exc

    # -------------------------------------------------
    # Prepare new expiry date
    # -------------------------------------------------

    expected_expiry = datetime.combine(
        expiry_date,
        time(23, 59, 59)
    )

    if expiry_date < existing_start.date():

        raise ValueError(
            "Expiry date cannot be before "
            "the existing validity start date."
        )

    if expiry_date < existing_end.date():

        raise ValueError(
            "The new expiry date would shorten "
            "the existing eSSL validity period."
        )

    expiry_to = expected_expiry.isoformat(
        timespec="seconds"
    )

    # -------------------------------------------------
    # Update employee expiry
    # LIVE SOAP WRITE WHEN ENABLED
    # -------------------------------------------------

    result = call_saved_soap(
        "UpdateEmployeewithExpiryDates",
        {
            "EmployeeCode": employee_code,

            "EmployeeName": existing[
                "EmployeeName"
            ],

            "EmployeeLocation": existing[
                "EmployeeLocation"
            ],

            "EmployeeRole": existing[
                "EmployeeRole"
            ],

            "EmployeeVerificationType": existing[
                "EmployeeVerificationType"
            ],

            "EmployeeExpiryFrom": expiry_from,

            "EmployeeExpiryTo": expiry_to,
        },
        tenant_id=registration.device.tenant_id,
        connection=registration.connection,
    )

    # -------------------------------------------------
    # Validate SOAP response
    # -------------------------------------------------

    if not result or result.strip().casefold() != "success":

        raise RuntimeError(
            f"eSSL expiry update was not confirmed "
            f"for employee {employee_code}."
        )

    # -------------------------------------------------
    # Verify updated expiry using read-back
    # -------------------------------------------------

    updated_employee = get_employee_details(
        employee_code,
        registration=registration,
    )

    # -------------------------------------------------
    # Verify remote identity again
    # -------------------------------------------------

    if expected_employee_name is not None:

        verify_essl_employee_identity(
            employee_code,
            registration=registration,
            expected_employee_name=expected_employee_name,
            employee_details=updated_employee,
        )

    verified_expiry = updated_employee[
        "raw_details"
    ].get("EmployeeExpiryTo")

    try:

        verified_datetime = datetime.fromisoformat(
            verified_expiry or ""
        )

    except (ValueError, TypeError) as exc:

        raise RuntimeError(
            "Unable to verify updated eSSL expiry date."
        ) from exc

    if (
        verified_datetime.date() != expiry_date
        or verified_datetime.time() != time(23, 59, 59)
    ):

        raise RuntimeError(
            f"eSSL expiry verification failed "
            f"for employee {employee_code}."
        )

    # -------------------------------------------------
    # Return server-confirmed expiry result
    # -------------------------------------------------

    return {
        "success": True,

        "employee_code": employee_code,

        "previous_expiry": existing[
            "EmployeeExpiryTo"
        ],

        "new_expiry": expiry_to,

        "verified_expiry": verified_expiry,

        "essl_response": result,
    }


# =====================================================
# GET ALL EMPLOYEE DETAILS
# =====================================================

def get_all_employee_details(*, registration):

    employee_codes = get_employee_codes(
        registration=registration
    )

    employees = []

    errors = []

    for code in employee_codes:

        try:

            employees.append(
                get_employee_details(
                    code,
                    registration=registration,
                )
            )

        except Exception:

            logger.exception(
                "eSSL employee lookup failed for code %s",
                code
            )

            errors.append({
                "employee_code": code,

                "error": (
                    "Unable to retrieve this employee "
                    "from eSSL."
                ),
            })

    return {
        "total_codes": len(employee_codes),
        "successful": len(employees),
        "failed": len(errors),
        "employees": employees,
        "errors": errors,
    }


# =====================================================
# SYNCHRONIZE ESSL EMPLOYEES INTO LOCAL DATABASE
# =====================================================

def sync_essl_employees(*, tenant, registration):

    # -------------------------------------------------
    # Validate tenant
    # -------------------------------------------------

    if (
        tenant is None
        or registration.device.tenant_id != tenant.pk
    ):

        raise ValueError(
            "This device does not belong to "
            "the current tenant."
        )

    # -------------------------------------------------
    # Fetch employee codes
    # -------------------------------------------------

    employee_codes = get_employee_codes(
        registration=registration
    )

    synced = 0

    failed = []

    # -------------------------------------------------
    # Synchronize employees
    # -------------------------------------------------

    for code in employee_codes:

        try:

            details = get_employee_details(
                code,
                registration=registration,
            )

            remote_name = str(
                details["name"]
            ).strip()

            # -----------------------------------------
            # Protect locally verified employee mapping
            # -----------------------------------------

            with transaction.atomic():

                mapping, created = (
                    BiometricEmployeeMapping.objects
                    .select_for_update()
                    .get_or_create(
                        tenant=tenant,
                        essl_employee_code=str(code),
                        defaults={
                            "essl_employee_name": remote_name,
                            "last_synced_at": timezone.now(),
                        },
                    )
                )

                if not created:

                    # ---------------------------------
                    # Preserve verified linked identity
                    # ---------------------------------

                    is_linked = (
                        mapping.member_id is not None
                        or mapping.staff_id is not None
                    )

                    if is_linked:

                        if (
                            normalize_essl_identity(
                                mapping.essl_employee_name
                            )
                            != normalize_essl_identity(
                                remote_name
                            )
                        ):

                            raise ValueError(
                                "Linked employee name changed "
                                "in eSSL. Manual identity "
                                "verification is required."
                            )

                        mapping.last_synced_at = (
                            timezone.now()
                        )

                        mapping.save(
                            update_fields=[
                                "last_synced_at",
                            ]
                        )

                    else:

                        # Unlinked employees can be refreshed
                        mapping.essl_employee_name = (
                            remote_name
                        )

                        mapping.last_synced_at = (
                            timezone.now()
                        )

                        mapping.save(update_fields=[
                            "essl_employee_name",
                            "last_synced_at",
                        ])

            synced += 1

        except ValueError as exc:

            failed.append({
                "employee_code": str(code),
                "error": str(exc),
            })

        except Exception:

            logger.exception(
                "eSSL employee sync failed for code %s",
                code
            )

            failed.append({
                "employee_code": str(code),

                "error": (
                    "Unable to sync this employee from eSSL."
                ),
            })

    # -------------------------------------------------
    # Return synchronization summary
    # -------------------------------------------------

    return {
        "total_codes": len(employee_codes),
        "synced": synced,
        "failed_count": len(failed),
        "failed": failed,
    }


# =====================================================
# ADD ESSL EMPLOYEE
# =====================================================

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

    # -------------------------------------------------
    # Validate location
    # -------------------------------------------------

    if not saved_location:

        raise ValueError(
            "Enter the eSSL location for this device."
        )

    if (
        employee_location is not None
        and employee_location.strip() != saved_location
    ):

        raise ValueError(
            "The employee location must match "
            "the saved eSSL device location."
        )

    # -------------------------------------------------
    # Register employee
    # LIVE SOAP WRITE WHEN ENABLED
    # -------------------------------------------------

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

        raise RuntimeError(
            "eSSL returned an empty UpdateEmployee response."
        )

    return result


# =====================================================
# SET BIOMETRIC USER ACCESS
# =====================================================

def set_biometric_user_access(
    employee_code,
    serial_number,
    block=True,
    *,
    tenant_id,
    registration=None,
    expected_employee_name=None
):

    employee_code = str(
        employee_code or ""
    ).strip()

    serial_number = str(
        serial_number or ""
    ).strip()

    # -------------------------------------------------
    # Validate inputs
    # -------------------------------------------------

    if not employee_code:

        raise ValueError(
            "Employee code is required."
        )

    if not serial_number:

        raise ValueError(
            "Device serial number is required."
        )

    if tenant_id is None:

        raise ValueError(
            "Tenant ID is required."
        )

    if type(block) is not bool:

        raise ValueError(
            "Invalid biometric block action."
        )

    # -------------------------------------------------
    # Resolve registration if not supplied
    # -------------------------------------------------

    if registration is None:

        registration = get_soap_registration(
            tenant_id=tenant_id,
            serial_number=serial_number,
        )

    else:

        # ---------------------------------------------
        # Validate supplied registration
        # ---------------------------------------------

        if registration.device.tenant_id != tenant_id:

            raise ValueError(
                "Device does not belong to this tenant."
            )

        if not registration.device.is_active:

            raise ValueError(
                "The selected biometric device is inactive."
            )

        if registration.branch.tenant_id != tenant_id:

            raise ValueError(
                "Device branch does not belong to this tenant."
            )

        if not registration.branch.is_active:

            raise ValueError(
                "The device branch is inactive."
            )

        if (
            registration.connection_type
            != DeviceRegistration.ConnectionType.ESSL_SOAP
        ):

            raise ValueError(
                "Invalid device registration connection type."
            )

        connection = registration.connection

        if connection is None:

            raise ValueError(
                "The device has no saved SOAP connection."
            )

        if (
            connection.tenant_id != tenant_id
            or not connection.is_active
            or connection.connection_type
            != BiometricConnection.ConnectionType.SOAP
        ):

            raise ValueError(
                "Invalid or inactive tenant SOAP connection."
            )

    # -------------------------------------------------
    # Verify exact device serial number
    # -------------------------------------------------

    registered_serial = str(
        registration.device.serial_number or ""
    ).strip()

    if registered_serial != serial_number:

        raise ValueError(
            "Registered device serial number mismatch."
        )

    if registration.device.tenant_id != tenant_id:

        raise ValueError(
            "Registered device tenant mismatch."
        )

    # -------------------------------------------------
    # Verify remote identity before block / unblock
    # -------------------------------------------------

    if expected_employee_name is not None:

        verify_essl_employee_identity(
            employee_code,
            registration=registration,
            expected_employee_name=expected_employee_name,
        )

    # -------------------------------------------------
    # Send block / unblock SOAP command
    # LIVE DEVICE WRITE WHEN ENABLED
    # -------------------------------------------------

    result = call_saved_soap(
        "DeviceCommand_BlockUnBlockUser",
        {
            "DeviceSerialNumber": registered_serial,

            "EmployeeCode": employee_code,

            "BlockUser": (
                "true" if block else "false"
            ),
        },
        tenant_id=tenant_id,
        connection=registration.connection,
    )

    # -------------------------------------------------
    # Validate response
    # -------------------------------------------------

    action = "block" if block else "unblock"

    if not result:

        raise RuntimeError(
            f"eSSL returned an empty {action} response."
        )

    if result.strip().casefold() != "success":

        raise RuntimeError(
            f"eSSL {action} command was not confirmed "
            f"for employee {employee_code}."
        )

    return result


# =====================================================
# BLOCK ESSL EMPLOYEE
# =====================================================

def block_essl_user(
    employee_code,
    serial_number,
    *,
    tenant_id,
    registration=None,
    expected_employee_name=None
):

    return set_biometric_user_access(
        employee_code=employee_code,
        serial_number=serial_number,
        block=True,
        tenant_id=tenant_id,
        registration=registration,
        expected_employee_name=expected_employee_name,
    )


# =====================================================
# UNBLOCK ESSL EMPLOYEE
# =====================================================

def unblock_essl_user(
    employee_code,
    serial_number,
    *,
    tenant_id,
    registration=None,
    expected_employee_name=None
):

    return set_biometric_user_access(
        employee_code=employee_code,
        serial_number=serial_number,
        block=False,
        tenant_id=tenant_id,
        registration=registration,
        expected_employee_name=expected_employee_name,
    )