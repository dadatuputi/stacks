"""Known-answer tests for AAXC voucher decryption.

The ciphertexts below were produced once, offline, by AES-128-CBC encrypting a
voucher JSON with the published derivation (SHA-256 over device_type +
device_serial_number + customer_id + asin: bytes 0-15 key, 16-31 iv). They are
hard-coded so the test pins the derivation rather than re-deriving it the same
way the code under test does. All identities are synthetic."""

import types

import pytest

from stacks import crypto

DEVICE = {"device_type": "A2CZJZGLK2JJVM", "device_serial_number": "0123456789ABCDEF0123456789ABCDEF"}
CUSTOMER = {"user_id": "amzn1.account.TESTCUSTOMER000000000000"}
ASIN = "B06Y4G67WB"
KEY = "00112233445566778899aabbccddeeff"
IV = "ffeeddccbbaa99887766554433221100"

_PREFIX = (
    "/01WGGo9slupONDq/UGAT+YmXvj3A3XzQRfZq4bzsj0BxTrTIqhA2ZBRYScOMViTAksYx9fq7bo3rq35caQxEQ"
    "uLZovC24N+opdL6jodm1QepImV5+BwD79RA8zVNqw8UbIumrnmxJtUS4rmhgz3RGt5RavxwYMBsXF6FNuEP0DfY8"
    "rDGoSPmBD66ApsGkFrp04H7F+aimXx25VBz5sns"
)
#: plaintext padded with NULs to the block size (what audible-cli expects)
ZERO_PADDED = _PREFIX + "tMueu04C4N2j9SC2+685D4="
#: the same plaintext with PKCS#7 padding
PKCS7_PADDED = _PREFIX + "vFh+77hV2dfypPx41HMpa4="


def _auth(**over):
    return types.SimpleNamespace(device_info=over.get("device_info", DEVICE),
                                 customer_info=over.get("customer_info", CUSTOMER))


def _lr(voucher, asin=ASIN):
    return {"content_license": {"asin": asin, "license_response": voucher}}


@pytest.mark.parametrize("voucher", [ZERO_PADDED, PKCS7_PADDED], ids=["nul-padded", "pkcs7-padded"])
def test_known_answer(voucher):
    out = crypto.decrypt_voucher(_auth(), _lr(voucher))
    assert out["key"] == KEY and out["iv"] == IV


def test_wrong_asin_does_not_yield_the_key():
    # a different ASIN derives a different key: garbage, never the real key/iv
    try:
        out = crypto.decrypt_voucher(_auth(), _lr(ZERO_PADDED, asin="B000000000"))
    except crypto.VoucherDecryptError:
        return
    assert out.get("key") != KEY


def test_missing_identity_is_a_voucher_error():
    with pytest.raises(crypto.VoucherDecryptError, match="device_type"):
        crypto.decrypt_voucher(_auth(device_info={}), _lr(ZERO_PADDED))


def test_missing_license_fields_is_a_voucher_error():
    with pytest.raises(crypto.VoucherDecryptError):
        crypto.decrypt_voucher(_auth(), {"content_license": {"asin": ASIN}})
