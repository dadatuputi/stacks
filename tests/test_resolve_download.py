"""Table tests for api.resolve_download's format decision, driven by fake
licenserequest responses."""

import pytest

from stacks import api, utils

ASIN = "B06Y4G67WB"
URL = "https://cds.audible.com/download?signed=1"
KEY = "00112233445566778899aabbccddeeff"
IV = "ffeeddccbbaa99887766554433221100"


class FakeClient:
    def __init__(self, response=None, exc=None):
        self.response, self.exc, self.calls = response, exc, []

    def post(self, path, body=None):
        self.calls.append((path, body))
        if self.exc:
            raise self.exc
        return self.response


class FakeAuth:
    def __init__(self):
        self.ab_calls = []

    def get_activation_bytes(self, *args, **kwargs):
        self.ab_calls.append((args, kwargs))
        return "1a2b3c4d"


def _license(fmt="AAX_22_64", voucher=True, url=URL):
    meta = {"content_reference": {"content_format": fmt}}
    if url:
        meta["content_url"] = {"offline_url": url}
    lic = {"asin": ASIN, "content_metadata": meta, "drm_type": "Adrm"}
    if voucher:
        lic["license_response"] = "b64voucher"
    return {"content_license": lic}


@pytest.fixture
def voucher(monkeypatch):
    out = {"key": KEY, "iv": IV}
    monkeypatch.setattr(api, "decrypt_voucher", lambda auth, lr: dict(out))
    return out


@pytest.mark.parametrize(
    "fmt, has_voucher, codec",
    [
        ("AAX_22_64", True, "AAXC"),  # modern Audible: legacy-looking format, but a voucher
        ("AAX_22_32", False, "AAX"),  # genuine legacy AAX: activation bytes
        ("MPEG", False, "MPEG"),  # DRM-free
        ("", False, "UNKNOWN"),  # DRM-free, format unreported
    ],
)
def test_format_decision(voucher, fmt, has_voucher, codec):
    auth = FakeAuth()
    t = api.resolve_download(auth, FakeClient(_license(fmt, has_voucher)), ASIN)
    assert t.codec == codec and t.url == URL and t.asin == ASIN
    if codec == "AAXC":
        assert (t.key, t.iv) == (KEY, IV) and t.activation_bytes is None
        assert auth.ab_calls == []
    elif codec == "AAX":
        assert t.activation_bytes == "1a2b3c4d" and t.key is None
        assert auth.ab_calls == [((), {})]  # no filename=: nothing written to disk
    else:
        assert t.key is None and t.activation_bytes is None


def test_no_url_is_an_api_error(voucher):
    with pytest.raises(api.ApiError, match="download URL"):
        api.resolve_download(FakeAuth(), FakeClient(_license(url=None)), ASIN)


def test_license_denied_is_an_api_error():
    with pytest.raises(api.ApiError, match="license request failed"):
        api.resolve_download(FakeAuth(), FakeClient(exc=RuntimeError("403 not owned")), ASIN)


def test_denied_license_body_without_content_is_an_api_error():
    denied = {"content_license": {"asin": ASIN, "status_code": "Denied", "message": "not owned"}}
    with pytest.raises(api.ApiError, match=r"refused the license .*\(Denied\): not owned"):
        api.resolve_download(FakeAuth(), FakeClient(denied), ASIN)


def test_denied_license_reports_audibles_reasons(voucher):
    # A denial can still carry content_reference, so it must not read as a
    # missing URL: the status and reasons are what tell the user why.
    lr = _license()
    lr["content_license"].update(
        status_code="Denied",
        message="License not granted",
        license_denial_reasons=[
            {"message": "Device limit", "rejectionReason": "DeviceLimitReached", "validationType": "Device"},
            "not a dict",
        ],
    )
    with pytest.raises(api.ApiError) as e:
        api.resolve_download(FakeAuth(), FakeClient(lr), ASIN)
    assert "(Denied): License not granted; Device limit / DeviceLimitReached / Device" in str(e.value)


@pytest.mark.parametrize(
    "bad",
    [
        {"key": KEY[:-2], "iv": IV},  # short
        {"key": KEY, "iv": IV + "00"},  # long
        {"key": "zz" * 16, "iv": IV},  # not hex
        {"key": KEY},  # missing iv
        {"key": 123, "iv": IV},  # wrong type
        {"key": KEY + "\n", "iv": IV},  # trailing newline
    ],
)
def test_voucher_key_and_iv_must_be_128_bit_hex(monkeypatch, bad):
    monkeypatch.setattr(api, "decrypt_voucher", lambda auth, lr: bad)
    with pytest.raises(api.ApiError, match="128-bit hex"):
        api.resolve_download(FakeAuth(), FakeClient(_license()), ASIN)


def test_denial_message_of_any_type_is_reported():
    denied = {"content_license": {"status_code": "Denied", "message": {"code": 7}}}
    with pytest.raises(api.ApiError, match=r"\(Denied\): \{'code': 7\}"):
        api.resolve_download(FakeAuth(), FakeClient(denied), ASIN)


@pytest.mark.parametrize("status", ["Granted", "SomethingNew", None])
def test_a_license_with_a_url_downloads_whatever_its_status(voucher, status):
    lr = _license()
    lr["content_license"]["status_code"] = status
    assert api.resolve_download(FakeAuth(), FakeClient(lr), ASIN).codec == "AAXC"


def test_denial_text_masks_the_customer_id():
    # Real wording from a denied license (id replaced); errors reach CI logs.
    denied = {
        "content_license": {
            "status_code": "Denied",
            "message": f"License not granted to customer [A1B2C3D4E5F6G7] for asin [{ASIN}]",
            "license_denial_reasons": [
                {
                    "message": "Customer id [A1B2C3D4E5F6G7] being throttled",
                    "rejectionReason": "CustomerThrottled",
                    "validationType": "Ownership",
                }
            ],
        }
    }
    with pytest.raises(api.ApiError) as e:
        api.resolve_download(FakeAuth(), FakeClient(denied), ASIN)
    msg = str(e.value)
    assert "A1B2C3D4E5F6G7" not in msg
    assert f"customer [customer] for asin [{ASIN}]" in msg
    assert "Customer id [customer] being throttled / CustomerThrottled / Ownership" in msg


@pytest.mark.parametrize(
    "text, want",
    [
        ("customer [A1B2C3D4E5F6G7] x", "customer [customer] x"),
        ("Customer id [A1B2C3D4E5F6G7]", "Customer id [customer]"),
        ("customerId [A1B2C3D4E5F6G7]", "customerId [customer]"),
        ("customer_id: [A1B2C3D4E5F6G7]", "customer_id: [customer]"),
        ("Customer ID: A1B2C3D4E5F6G7.", "Customer ID: [customer]."),
        ("Customer is not part of any plans", "Customer is not part of any plans"),
        ("customer Administrator", "customer Administrator"),
        (f"for asin [{ASIN}]", f"for asin [{ASIN}]"),
        ('{"customer_id": "A1B2C3D4E5F6G7"}', '{"customer_id": "[customer]"}'),
        ("?customer_id=A1B2C3D4E5F6G7&x=1", "?customer_id=[customer]&x=1"),
        ("owner amzn1.account.AFAKEID0123456789ABCDEFGHIJ.", "owner amzn1.account.[customer]."),
        ("customer A1B2C3D4E5F6G7H8I9J0K1L2M3", "customer [customer]"),  # longer than 21
        ("customer_id=abc", "customer_id=abc"),  # not an id's shape
        ("customers: AUDIBLE_PLUS", "customers: AUDIBLE_PLUS"),
        ("amzn1.ask.account.X", "amzn1.ask.account.X"),
        ("customer_id: 'A1B2C3D4E5F6G7'", "customer_id: '[customer]'"),
        ("customer-id A1B2C3D4E5F6G7", "customer-id [customer]"),
        ("?customer_id%3DA1B2C3D4E5F6G7%26x", "?customer_id%3D[customer]%26x"),
        ("a=customer_id%3dA1B2C3D4E5F6G7", "a=customer_id%3d[customer]"),
        ("customer-AUDIBLE_PLUS", "customer-AUDIBLE_PLUS"),
        ("owner amzn1.account." + "A" * 80 + " x", "owner amzn1.account.[customer] x"),
    ],
)
def test_redact_masks_customer_ids_only(text, want):
    assert utils.redact_customer_id(text) == want


def test_redact_is_linear_on_hostile_input():
    import time

    t = time.perf_counter()
    utils.redact_customer_id("customer[" * 50_000)
    utils.redact_customer_id("customer id " * 50_000)
    utils.redact_customer_id("customer_id%3D" * 50_000)
    utils.redact_customer_id("amzn1.account." + "A" * 500_000)
    assert time.perf_counter() - t < 1


def test_a_failed_license_request_masks_the_customer_id():
    err = RuntimeError("403: License not granted to customer [A1B2C3D4E5F6G7]")
    with pytest.raises(api.ApiError) as e:
        api.resolve_download(FakeAuth(), FakeClient(exc=err), ASIN)
    assert "A1B2C3D4E5F6G7" not in str(e.value)
