import base64

from bahn_connect.db import SCHEMA_VERSION, Database
from bahn_connect.security import totp
from bahn_connect.security.passwords import hash_password, password_problems, verify_password
from bahn_connect.throttle import network_of

RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()


def test_totp_rfc6238_vectors():
    # RFC 6238 Appendix B (SHA-1, 8 digits)
    for t, expected in [(59, "94287082"), (1111111109, "07081804"), (1234567890, "89005924"), (2000000000, "69279037")]:
        assert totp.hotp(RFC_SECRET, t // 30, digits=8) == expected


def test_totp_window_and_replay():
    secret = totp.new_secret()
    now = 1_700_000_000
    code = totp.code_at(secret, now)
    step = totp.verify(secret, code, last_step=None, now=now)
    assert step == now // 30
    assert totp.verify(secret, code, last_step=step, now=now) is None  # replay
    assert totp.verify(secret, totp.code_at(secret, now - 30), last_step=None, now=now) is not None  # drift
    assert totp.verify(secret, totp.code_at(secret, now - 120), last_step=None, now=now) is None
    assert totp.verify(secret, "12345", last_step=None, now=now) is None
    assert totp.qr_data_uri(totp.provisioning_uri(secret, "a", "Issuer")).startswith("data:image/svg+xml")


def test_argon2_and_policy():
    encoded = hash_password("a-long-enough-password")
    assert encoded.startswith("$argon2id$")
    assert verify_password("a-long-enough-password", encoded)
    assert not verify_password("wrong", encoded)
    assert not verify_password("x", None)
    assert password_problems("short")
    assert "This password is too common." in password_problems("password12345")
    assert password_problems("alice-is-great-123", username="alice")
    assert password_problems("aaaaaaaaaaaaaa")
    assert password_problems("a quiet harbour at dawn") == []


def test_fresh_database_and_reopen(tmp_path):
    db = Database(tmp_path / "x.sqlite3")
    assert db.version == SCHEMA_VERSION
    db.close()
    db = Database(tmp_path / "x.sqlite3")
    assert db.version == SCHEMA_VERSION
    db.close()


def test_throttle_key_covers_an_ipv6_network():
    assert network_of("2001:db8:1:2::1") == network_of("2001:db8:1:2:ffff::9") != network_of("2001:db8:1:3::1")
    assert network_of("::ffff:203.0.113.7") == network_of("203.0.113.7") == "203.0.113.7"
    assert network_of("unknown") == "unknown"
