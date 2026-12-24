"""AAXC voucher decryption.

Audible's newer "AAXC" download format ships an encrypted voucher inside the
``licenserequest`` response containing the AES key/iv ffmpeg needs to
decrypt the file. The key material is derived from account/device identity
(never transmitted), so nothing here is a "crack" of Audible's DRM in the
sense of defeating a secret — it's the documented mechanism your own
authenticated device uses to play back audio it has a license for.

The decryption itself is the ``audible`` package's public
``aescipher.decrypt_voucher_from_licenserequest`` (what audible-cli uses);
this module only turns its bare ``Exception``s into a typed error with an
actionable message.
"""

from __future__ import annotations

from typing import Any

from audible.aescipher import decrypt_voucher_from_licenserequest


class VoucherDecryptError(RuntimeError):
    pass


def decrypt_voucher(auth: Any, license_response: dict) -> dict:
    """Given the raw dict returned by POST content/{asin}/licenserequest,
    return the decrypted voucher as a dict with (at least) 'key' and 'iv'
    hex strings suitable for ffmpeg's -audible_key / -audible_iv."""
    device_info = getattr(auth, "device_info", None) or {}
    customer_info = getattr(auth, "customer_info", None) or {}
    if not all([device_info.get("device_type"), device_info.get("device_serial_number"),
                customer_info.get("user_id")]):
        raise VoucherDecryptError(
            "authenticator is missing device_type/device_serial_number/user_id — "
            "re-run `stacks auth login`"
        )
    try:
        voucher = decrypt_voucher_from_licenserequest(auth, license_response)
    except KeyError as e:
        raise VoucherDecryptError(f"license response missing {e} — Audible's API may have changed") from e
    except Exception as e:  # noqa: BLE001 — audible raises bare Exception / ValueError / UnicodeDecodeError
        raise VoucherDecryptError(f"could not decrypt the license voucher ({type(e).__name__})") from e
    if not isinstance(voucher, dict):
        raise VoucherDecryptError("decrypted voucher is not a JSON object")
    return voucher
