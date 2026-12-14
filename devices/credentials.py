from cryptography.fernet import Fernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


def get_credential_cipher():
    try:
        return Fernet(settings.BIOMETRIC_CREDENTIAL_KEY)
    except (TypeError, ValueError) as exc:
        raise ImproperlyConfigured(
            "Set a valid BIOMETRIC_CREDENTIAL_KEY on the backend."
        ) from exc


def encrypt_password(password):
    return get_credential_cipher().encrypt(password.encode()).decode()


def decrypt_password(encrypted_password):
    if not encrypted_password:
        return ""

    return get_credential_cipher().decrypt(encrypted_password.encode()).decode()