"""Firebase Phone Auth login, using a locally generated signing key in place of Google's."""
from datetime import datetime, timedelta

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from app.auth.firebase import FirebaseVerifier, set_firebase_verifier
from tests.conftest import auth, login

PROJECT = "hitchr-test"


def _keypair_and_cert():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "securetoken.test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime(2020, 1, 1))
        .not_valid_after(datetime(2035, 1, 1))
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return key_pem, cert.public_bytes(serialization.Encoding.PEM).decode()


SIGNING_KEY, CERT_PEM = _keypair_and_cert()
OTHER_KEY, _ = _keypair_and_cert()


@pytest.fixture
def verifier(app_ctx):
    fetches = []

    def fetch():
        fetches.append(1)
        return {"kid-1": CERT_PEM}, 1e12

    v = FirebaseVerifier(PROJECT, fetch_certs=fetch)
    v.fetches = fetches
    set_firebase_verifier(v)
    yield v
    set_firebase_verifier(None)


def make_token(clock, *, key=SIGNING_KEY, kid="kid-1", phone="+919876543210", **overrides):
    t = int(clock.now().timestamp())
    claims = {
        "iss": f"https://securetoken.google.com/{PROJECT}",
        "aud": PROJECT,
        "sub": "firebase-uid-1",
        "iat": t - 10,
        "exp": t + 3600,
        "auth_time": t - 10,
        "firebase": {"sign_in_provider": "phone"},
    }
    if phone is not None:
        claims["phone_number"] = phone
    claims.update(overrides)
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


async def post(client, token):
    return await client.post("/api/v1/auth/firebase", json={"id_token": token})


async def test_valid_firebase_token_signs_in(client, clock, verifier):
    r = await post(client, make_token(clock))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["is_new"] is True and body["user"]["phone"] == "+919876543210"
    me = await client.get("/api/v1/me", headers=auth(body["token"]))
    assert me.status_code == 200


async def test_same_phone_is_one_identity_across_methods(client, clock, verifier):
    dev = await login(client, "9876543210")
    fb = (await post(client, make_token(clock))).json()
    assert fb["is_new"] is False and fb["user"]["id"] == dev["user"]["id"]


async def test_certs_are_cached(client, clock, verifier):
    await post(client, make_token(clock))
    await post(client, make_token(clock))
    assert len(verifier.fetches) == 1


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"aud": "someone-elses-project"}, "audience"),
        ({"iss": "https://securetoken.google.com/someone-else"}, "issuer"),
        ({"sub": ""}, "subject"),
    ],
)
async def test_rejects_bad_claims(client, clock, verifier, overrides, reason):
    r = await post(client, make_token(clock, **overrides))
    assert r.status_code == 401, reason


async def test_rejects_expired(client, clock, verifier):
    token = make_token(clock)
    clock.advance(3601)
    assert (await post(client, token)).status_code == 401


async def test_rejects_future_issued(client, clock, verifier):
    t = int(clock.now().timestamp())
    assert (await post(client, make_token(clock, iat=t + 600))).status_code == 401
    assert (await post(client, make_token(clock, auth_time=t + 600))).status_code == 401


async def test_rejects_wrong_signature_and_unknown_kid(client, clock, verifier):
    assert (await post(client, make_token(clock, key=OTHER_KEY))).status_code == 401
    assert (await post(client, make_token(clock, kid="kid-unknown"))).status_code == 401


async def test_rejects_non_phone_sign_in(client, clock, verifier):
    assert (await post(client, make_token(clock, phone=None))).status_code == 401


async def test_rejects_non_indian_number(client, clock, verifier):
    assert (await post(client, make_token(clock, phone="+14155552671"))).status_code == 400


async def test_rejects_hs256_forgery(client, clock, verifier):
    t = int(clock.now().timestamp())
    forged = jwt.encode(
        {"iss": f"https://securetoken.google.com/{PROJECT}", "aud": PROJECT, "sub": "x", "iat": t,
         "exp": t + 3600, "auth_time": t, "phone_number": "+919876543210"},
        "secret", algorithm="HS256", headers={"kid": "kid-1"},
    )
    assert (await post(client, forged)).status_code == 401


async def test_firebase_login_unconfigured_returns_503(client, clock):
    set_firebase_verifier(None)
    assert (await post(client, make_token(clock))).status_code == 503
