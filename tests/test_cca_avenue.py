"""Phase 1 tests for CCAvenue cryptographic foundation and safe configuration.

Covers:
1. Encryption / decryption round trip across block boundaries.
2. Python 3 compatibility (unicode strings, bytes/hex handling, subprocess check).
3. Algorithmic cross-verification against OpenSSL AES-128-CBC (the supplied
   Python 2 kit ``python/NON_SEAMLESS_KIT/ccavutil.py`` requires Python 2 +
   PyCrypto ``md5``/``Crypto.Cipher``, which is not installed in this environment).
4. Empty plaintext.
5. Unicode plaintext (Tamil, Hindi, accented Latin, emoji).
6. Invalid hexadecimal ciphertext.
7. Ciphertext with invalid block length.
8. Wrong Working Key.
9. Invalid PKCS#7 padding (and invalid UTF-8 after decryption).
10. Configuration disabled (default and even when credentials exist).
11. Configuration enabled but missing required credentials.
12. Fully configured state and startup non-breakage.
13. No secrets exposed in errors or logs.
"""
from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app import config as config_module
from app.config import settings, validate_security_config
from app.services import cca_avenue

SAMPLE_WORKING_KEY = "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6"
ALT_WORKING_KEY = "Z9Y8X7W6V5U4T3S2R1Q0P9O8N7M6L5K4"
SAMPLE_MERCHANT_ID = "999999"
SAMPLE_ACCESS_CODE = "AVTESTCODE123456"
SAMPLE_STATUS_ACCESS_CODE = "AVSTATUSCODE6543"
SAMPLE_STATUS_WORKING_KEY = "M1N2B3V4C5X6Z7L8K9J0H1G2F3D4S5A6"
_IV = bytes(range(16))


def _raw_aes_cbc_encrypt(raw_bytes: bytes, working_key: str) -> str:
    """Encrypt already-padded 16-byte-aligned bytes with CCAvenue's AES-128-CBC params."""
    key = hashlib.md5(working_key.encode("utf-8")).digest()
    cipher = Cipher(algorithms.AES(key), modes.CBC(_IV))
    enc = cipher.encryptor()
    return (enc.update(raw_bytes) + enc.finalize()).hex()


def _set_ccavenue_settings(
    monkeypatch,
    *,
    enabled: bool = False,
    sandbox: bool = True,
    merchant_id: str = "",
    access_code: str = "",
    working_key: str = "",
    status_access_code: str = SAMPLE_STATUS_ACCESS_CODE,
    status_working_key: str = SAMPLE_STATUS_WORKING_KEY,
) -> None:
    monkeypatch.setattr(settings, "CCAVENUE_ENABLED", enabled)
    monkeypatch.setattr(settings, "CCAVENUE_SANDBOX", sandbox)
    monkeypatch.setattr(settings, "CCAVENUE_MERCHANT_ID", merchant_id)
    monkeypatch.setattr(settings, "CCAVENUE_ACCESS_CODE", access_code)
    monkeypatch.setattr(settings, "CCAVENUE_WORKING_KEY", working_key)
    monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_ACCESS_CODE", status_access_code)
    monkeypatch.setattr(settings, "CCAVENUE_STATUS_API_WORKING_KEY", status_working_key)


# ---------------------------------------------------------------------------
# 1 & 2. Round trip & Python 3 compatibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "plaintext",
    [
        "a",
        "0123456789abcdef",  # exact 16-byte boundary -> full extra pad block
        "0123456789abcde",   # 15 bytes
        "0123456789abcdefg", # 17 bytes
        "merchant_id=2954&order_id=ORD-1001&currency=INR&amount=1499.00&",
        "x" * 4096,
    ],
)
def test_encrypt_decrypt_round_trip(plaintext: str):
    ct = cca_avenue.encrypt(plaintext, SAMPLE_WORKING_KEY)
    assert isinstance(ct, str)
    assert ct == ct.lower()
    assert len(ct) % 32 == 0 and len(ct) >= 32
    assert cca_avenue.decrypt(ct, SAMPLE_WORKING_KEY) == plaintext


def test_decrypt_accepts_uppercase_hex():
    pt = "order_id=ORD_UPPER&order_status=Success"
    ct = cca_avenue.encrypt(pt, SAMPLE_WORKING_KEY).upper()
    assert cca_avenue.decrypt(ct, SAMPLE_WORKING_KEY) == pt


def test_python3_clean_import_and_round_trip_in_subprocess():
    repo = Path(__file__).resolve().parents[1]
    code = (
        "from app.services.cca_avenue import encrypt, decrypt\n"
        "pt = 'order_id=PY3_CHECK&amount=299.00'\n"
        "ct = encrypt(pt, 'py3_working_key_value')\n"
        "assert decrypt(ct, 'py3_working_key_value') == pt\n"
        "print('ok')\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == "ok"


def test_env_var_parsing_in_clean_subprocess():
    repo = Path(__file__).resolve().parents[1]
    code = (
        "from app.services.cca_avenue import availability, CCAvenueConfigStatus\n"
        "st = availability()\n"
        "assert st.status == CCAvenueConfigStatus.CONFIGURED\n"
        "assert st.enabled is True and st.configured is True and st.sandbox is False\n"
        "print('env_ok')\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo),
        env={
            "PATH": "",
            "RESTAMP_LOAD_DOTENV": "0",
            "CCAVENUE_ENABLED": "1",
            "CCAVENUE_SANDBOX": "0",
            "CCAVENUE_MERCHANT_ID": " 123456 ",
            "CCAVENUE_ACCESS_CODE": " AV_ACCESS ",
            "CCAVENUE_WORKING_KEY": " WK_TEST_123456 ",
            "CCAVENUE_STATUS_API_ACCESS_CODE": " AV_STATUS_ACCESS ",
            "CCAVENUE_STATUS_API_WORKING_KEY": " WK_STATUS_654321 ",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == "env_ok"


# ---------------------------------------------------------------------------
# 3. Cross-verification with independent OpenSSL AES-128-CBC (kit algorithm)
# ---------------------------------------------------------------------------


def test_matches_independent_openssl_aes_128_cbc_and_kit_spec():
    """Verify exact compatibility with the algorithm in ccavutil.py:
    AES-128-CBC, key=MD5(working_key), iv=0x00..0x0f, PKCS#7 padding, lowercase hex.
    """
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl CLI not available")

    pt = "merchant_id=2954&order_id=ORD-42&currency=INR&amount=1.00&"
    key_hex = hashlib.md5(SAMPLE_WORKING_KEY.encode("utf-8")).hexdigest()
    iv_hex = _IV.hex()

    ossl = subprocess.run(
        [openssl, "enc", "-aes-128-cbc", "-K", key_hex, "-iv", iv_hex],
        input=pt.encode("utf-8"),
        capture_output=True,
        check=True,
    )
    expected_hex = ossl.stdout.hex()

    assert cca_avenue.encrypt(pt, SAMPLE_WORKING_KEY) == expected_hex
    assert cca_avenue.decrypt(expected_hex, SAMPLE_WORKING_KEY) == pt


# ---------------------------------------------------------------------------
# 4 & 5. Empty and Unicode plaintext
# ---------------------------------------------------------------------------


def test_empty_plaintext_round_trip():
    ct = cca_avenue.encrypt("", SAMPLE_WORKING_KEY)
    assert len(ct) == 32  # one full PKCS#7 padding block (16 * 0x10)
    assert cca_avenue.decrypt(ct, SAMPLE_WORKING_KEY) == ""


@pytest.mark.parametrize(
    "unicode_text",
    [
        "சென்னை அடுக்குமாடி குடியிருப்பு",
        "मुंबई प्रॉपर्टी ₹1,499",
        "Café Résumé naïve — 🏠🔑",
        "€£¥₹",
    ],
)
def test_unicode_plaintext_round_trip(unicode_text: str):
    ct = cca_avenue.encrypt(unicode_text, SAMPLE_WORKING_KEY)
    assert cca_avenue.decrypt(ct, SAMPLE_WORKING_KEY) == unicode_text


# ---------------------------------------------------------------------------
# 6 & 7. Invalid hexadecimal ciphertext and invalid block length
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_hex",
    [
        "",
        "   ",
        "abc",  # odd length
        "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz",  # non-hex chars
        "0011223344556677 8899aabbccddeeff",  # internal whitespace
        "00112233445566778899aabbccddeefg",  # one invalid hex char
    ],
)
def test_invalid_hex_ciphertext_rejected(bad_hex: str):
    with pytest.raises(cca_avenue.CCAvenueCryptoError):
        cca_avenue.decrypt(bad_hex, SAMPLE_WORKING_KEY)


def test_non_string_inputs_rejected():
    with pytest.raises(cca_avenue.CCAvenueCryptoError):
        cca_avenue.encrypt(None, SAMPLE_WORKING_KEY)  # type: ignore[arg-type]
    with pytest.raises(cca_avenue.CCAvenueCryptoError):
        cca_avenue.decrypt(None, SAMPLE_WORKING_KEY)  # type: ignore[arg-type]


@pytest.mark.parametrize("byte_len", [1, 2, 15, 17, 31, 33])
def test_invalid_block_length_ciphertext_rejected(byte_len: int):
    ct = "ab" * byte_len
    with pytest.raises(cca_avenue.CCAvenueCryptoError, match="multiple of 16 bytes"):
        cca_avenue.decrypt(ct, SAMPLE_WORKING_KEY)


# ---------------------------------------------------------------------------
# 8 & 9. Wrong Working Key & Invalid padding / UTF-8
# ---------------------------------------------------------------------------


def test_wrong_working_key_rejected():
    ct = cca_avenue.encrypt("order_id=ORD1&order_status=Success", SAMPLE_WORKING_KEY)
    with pytest.raises(cca_avenue.CCAvenueCryptoError):
        cca_avenue.decrypt(ct, ALT_WORKING_KEY)


@pytest.mark.parametrize(
    "bad_padded_block",
    [
        b"0123456789abcde\x00",  # pad byte 0 is invalid in PKCS#7
        b"0123456789abcde\x11",  # pad byte 17 > block size 16
        b"0123456789abc\x03\x03\x02",  # inconsistent pad bytes (ends in 2, preceded by 3)
        b"0123456789abcd\x03\x03",  # only two 0x03 bytes
    ],
)
def test_invalid_padding_rejected(bad_padded_block: bytes):
    ct = _raw_aes_cbc_encrypt(bad_padded_block, SAMPLE_WORKING_KEY)
    with pytest.raises(cca_avenue.CCAvenueCryptoError, match="invalid padding"):
        cca_avenue.decrypt(ct, SAMPLE_WORKING_KEY)


def test_invalid_utf8_after_valid_padding_rejected():
    # Valid PKCS#7 padding (\x01), invalid UTF-8 sequence (\xff\xfe).
    raw_block = b"\xff\xfe" + b"a" * 13 + b"\x01"
    ct = _raw_aes_cbc_encrypt(raw_block, SAMPLE_WORKING_KEY)
    with pytest.raises(cca_avenue.CCAvenueCryptoError, match="UTF-8"):
        cca_avenue.decrypt(ct, SAMPLE_WORKING_KEY)


# ---------------------------------------------------------------------------
# 10, 11, 12. Configuration availability check & startup safety
# ---------------------------------------------------------------------------


def test_default_config_is_disabled_and_sandboxed():
    # Suite starts with CCAvenue unset; verify defaults fail closed and safely.
    assert settings.CCAVENUE_ENABLED is False
    assert settings.CCAVENUE_SANDBOX is True
    state = cca_avenue.availability()
    assert state.status == cca_avenue.CCAvenueConfigStatus.DISABLED
    assert state.enabled is False
    assert state.configured is False
    assert state.sandbox is True
    assert state.missing_fields == ()
    assert cca_avenue.configured() is False


def test_disabled_even_when_credentials_are_populated(monkeypatch):
    _set_ccavenue_settings(
        monkeypatch,
        enabled=False,
        sandbox=False,
        merchant_id=SAMPLE_MERCHANT_ID,
        access_code=SAMPLE_ACCESS_CODE,
        working_key=SAMPLE_WORKING_KEY,
    )
    state = cca_avenue.availability()
    assert state.status == cca_avenue.CCAvenueConfigStatus.DISABLED
    assert state.enabled is False
    assert state.configured is False
    assert state.missing_fields == ()
    assert cca_avenue.configured() is False
    with pytest.raises(cca_avenue.CCAvenueConfigError, match="disabled"):
        cca_avenue.require_configured()


@pytest.mark.parametrize(
    ("merchant_id", "access_code", "working_key", "expected_missing"),
    [
        ("", "", "", ("CCAVENUE_MERCHANT_ID", "CCAVENUE_ACCESS_CODE", "CCAVENUE_WORKING_KEY")),
        ("   ", SAMPLE_ACCESS_CODE, SAMPLE_WORKING_KEY, ("CCAVENUE_MERCHANT_ID",)),
        (SAMPLE_MERCHANT_ID, "", SAMPLE_WORKING_KEY, ("CCAVENUE_ACCESS_CODE",)),
        (SAMPLE_MERCHANT_ID, SAMPLE_ACCESS_CODE, "  ", ("CCAVENUE_WORKING_KEY",)),
    ],
)
def test_enabled_but_missing_credentials(
    monkeypatch, merchant_id, access_code, working_key, expected_missing
):
    _set_ccavenue_settings(
        monkeypatch,
        enabled=True,
        sandbox=True,
        merchant_id=merchant_id,
        access_code=access_code,
        working_key=working_key,
    )
    state = cca_avenue.availability()
    assert state.status == cca_avenue.CCAvenueConfigStatus.MISSING_CREDENTIALS
    assert state.enabled is True
    assert state.configured is False
    assert state.missing_fields == expected_missing
    assert cca_avenue.configured() is False
    with pytest.raises(cca_avenue.CCAvenueConfigError, match="missing required credentials"):
        cca_avenue.require_configured()


def test_fully_configured_state_and_default_key_resolution(monkeypatch):
    _set_ccavenue_settings(
        monkeypatch,
        enabled=True,
        sandbox=False,
        merchant_id=SAMPLE_MERCHANT_ID,
        access_code=SAMPLE_ACCESS_CODE,
        working_key=SAMPLE_WORKING_KEY,
    )
    state = cca_avenue.availability()
    assert state.status == cca_avenue.CCAvenueConfigStatus.CONFIGURED
    assert state.enabled is True
    assert state.configured is True
    assert state.sandbox is False
    assert state.missing_fields == ()
    assert cca_avenue.configured() is True
    assert cca_avenue.require_configured() == state

    # Encrypt/decrypt can fall back to configured working key when omitted.
    ct = cca_avenue.encrypt("order_id=CFG_OK")
    assert cca_avenue.decrypt(ct) == "order_id=CFG_OK"


def test_startup_validation_does_not_break_when_unconfigured(monkeypatch, caplog):
    monkeypatch.setattr(settings, "ENV", "production")
    monkeypatch.setattr(settings, "JWT_SECRET", "z" * 40)
    monkeypatch.setattr(settings, "RATE_LIMIT_KEY", "y" * 40)
    monkeypatch.setattr(settings, "DATABASE_URL", "mysql+pymysql://u:p@db.example/restamp")
    monkeypatch.setattr(settings, "CORS_ORIGINS", "https://restamp.in")
    monkeypatch.setattr(settings, "GOOGLE_DEV_MODE", False)
    monkeypatch.setattr(settings, "GOOGLE_ENABLED", False)

    # Disabled & empty: passes cleanly.
    _set_ccavenue_settings(monkeypatch, enabled=False)
    validate_security_config()

    # Enabled with missing credentials: does not break startup; logs warning without secrets.
    _set_ccavenue_settings(
        monkeypatch,
        enabled=True,
        merchant_id=SAMPLE_MERCHANT_ID,
        access_code=SAMPLE_ACCESS_CODE,
        working_key="",
    )
    with caplog.at_level(logging.WARNING, logger="restamp.config"):
        validate_security_config()
    assert "CCAVENUE_ENABLED=1" in caplog.text
    assert SAMPLE_MERCHANT_ID not in caplog.text
    assert SAMPLE_ACCESS_CODE not in caplog.text


# ---------------------------------------------------------------------------
# 13. No secrets exposed in errors or logs
# ---------------------------------------------------------------------------


def test_no_secrets_exposed_in_errors_or_logs(monkeypatch, caplog):
    secret_wk = "SUPER_SECRET_WORKING_KEY_987654321"
    secret_ac = "SUPER_SECRET_ACCESS_CODE_123456"
    secret_mid = "777888999"
    secret_pt = "order_id=SECRET_ORDER&amount=9999.00"

    _set_ccavenue_settings(
        monkeypatch,
        enabled=True,
        sandbox=True,
        merchant_id=secret_mid,
        access_code=secret_ac,
        working_key=secret_wk,
    )

    with caplog.at_level(logging.DEBUG, logger="restamp"):
        state = cca_avenue.availability()
        ct = cca_avenue.encrypt(secret_pt)
        assert cca_avenue.decrypt(ct) == secret_pt

        # Trigger error paths and inspect exception strings.
        errors: list[str] = []
        for fn in (
            lambda: cca_avenue.decrypt("not_hex", secret_wk),
            lambda: cca_avenue.decrypt("abcd", secret_wk),
            lambda: cca_avenue.decrypt(ct, "WRONG_KEY_ABC"),
            lambda: cca_avenue.decrypt(_raw_aes_cbc_encrypt(b"a" * 15 + b"\x00", secret_wk), secret_wk),
        ):
            with pytest.raises(cca_avenue.CCAvenueError) as exc_info:
                fn()
            errors.append(str(exc_info.value))

        # Missing-credentials config error must also never include populated values.
        monkeypatch.setattr(settings, "CCAVENUE_WORKING_KEY", "")
        with pytest.raises(cca_avenue.CCAvenueConfigError) as cfg_exc:
            cca_avenue.require_configured()
        errors.append(str(cfg_exc.value))

        # Empty working key error when omitted.
        with pytest.raises(cca_avenue.CCAvenueConfigError) as key_exc:
            cca_avenue.encrypt(secret_pt)
        errors.append(str(key_exc.value))

    combined = "\n".join([repr(state), caplog.text, *errors])
    for secret in (secret_wk, secret_ac, secret_mid, secret_pt, "WRONG_KEY_ABC"):
        assert secret not in combined
