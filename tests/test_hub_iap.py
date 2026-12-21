import json
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm
from starlette.requests import Request

from onthat.hub.config import HubConfig
from onthat.hub.iap import DEV_HEADER, IAP_HEADER, IapVerifier, request_email

AUD = "/projects/123/global/backendServices/456"
ISS = "https://cloud.google.com/iap"
KEY = ec.generate_private_key(ec.SECP256R1())
PAST = datetime.now(UTC) - timedelta(hours=1)


class StubJwks:
    def __init__(self, private_key: ec.EllipticCurvePrivateKey) -> None:
        jwk = json.loads(ECAlgorithm.to_jwk(private_key.public_key())) | {"kid": "k1"}
        self.key = jwt.PyJWK(jwk, algorithm="ES256")

    def get_signing_key_from_jwt(self, token: str) -> jwt.PyJWK:
        if jwt.get_unverified_header(token).get("kid") != "k1":
            raise jwt.PyJWKClientError("unknown kid")
        return self.key


def _token(key=KEY, kid="k1", **claims) -> str:
    now = datetime.now(UTC)
    body = {"iss": ISS, "aud": AUD, "email": "dana@example.com", "iat": now}
    body |= {"exp": now + timedelta(minutes=10)} | claims
    body = {k: v for k, v in body.items() if v is not None}  # None: leave the claim out
    return jwt.encode(body, key, algorithm="ES256", headers={"kid": kid})


def _verifier() -> IapVerifier:
    return IapVerifier(AUD, ("example.com",), jwks=StubJwks(KEY))


def _request(host: str, headers: dict[str, str]) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {"type": "http", "method": "GET", "path": "/", "headers": raw, "client": (host, 5000)}
    return Request(scope)


def test_a_good_assertion_gives_the_lower_cased_email():
    assert _verifier().email(_token(email="Dana@Example.com")) == "dana@example.com"


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(_token(aud=AUD[:-1] + "9"), id="wrong aud"),
        pytest.param(_token(iss="https://accounts.google.com"), id="wrong iss"),
        pytest.param(_token(iss="https://cloud.google.com"), id="iss a substring"),
        pytest.param(_token(email="dana@example.org"), id="wrong domain"),
        pytest.param(_token(email="dana@example.com.evil.com"), id="domain as prefix"),
        pytest.param(_token(iat=PAST - timedelta(hours=1), exp=PAST), id="expired"),
        pytest.param(_token(exp=None), id="no exp"),
        pytest.param(_token(iat=None), id="no iat"),
        pytest.param(_token(key=ec.generate_private_key(ec.SECP256R1())), id="other signer"),
        pytest.param(_token(kid="k2"), id="unknown key"),
        pytest.param(jwt.encode({"iss": ISS, "aud": AUD}, "s" * 32, algorithm="HS256"), id="hs"),
        pytest.param("not-a-jwt", id="garbage"),
        pytest.param(None, id="missing"),
    ],
)
def test_anything_but_a_good_assertion_is_nobody(token):
    assert _verifier().email(token) is None


def test_the_dev_header_counts_only_in_dev_mode_from_127_0_0_1(tmp_path):
    dev = HubConfig(db_path=tmp_path / "hub.db", dev=True, domain="example.com")
    prod = HubConfig(db_path=tmp_path / "hub.db", domain="example.com")
    header = {DEV_HEADER: "dana@example.com"}
    assert request_email(_request("127.0.0.1", header), dev, None) == "dana@example.com"
    assert request_email(_request("10.0.0.7", header), dev, None) is None
    assert request_email(_request("127.0.0.1", header), prod, _verifier()) is None
    assert request_email(_request("127.0.0.1", {DEV_HEADER: "eve@example.org"}), dev, None) is None
    good = _request("10.0.0.7", {IAP_HEADER: _token()})
    assert request_email(good, prod, _verifier()) == "dana@example.com"
    assert request_email(good, prod, None) is None


def test_a_hub_without_a_team_domain_lets_nobody_in(tmp_path):
    dev = HubConfig(db_path=tmp_path / "hub.db", dev=True)
    header = {DEV_HEADER: "dana@example.com"}
    assert dev.domain == "" and request_email(_request("127.0.0.1", header), dev, None) is None
    assert IapVerifier(AUD, (), jwks=StubJwks(KEY)).email(_token()) is None


def test_an_extra_team_domain_signs_in_and_others_still_do_not(tmp_path):
    two = IapVerifier(AUD, ("example.com", "example.org"), jwks=StubJwks(KEY))
    assert two.email(_token(email="Dana@Example.org")) == "dana@example.org"
    assert two.email(_token(email="dana@example.com")) == "dana@example.com"
    assert two.email(_token(email="dana@example.net")) is None
    assert two.email(_token(email="dana@example.org.evil.com")) is None
    dev = HubConfig(
        db_path=tmp_path / "hub.db", dev=True, domain="example.com", extra_domains=("example.org",)
    )
    header = {DEV_HEADER: "dana@example.org"}
    assert request_email(_request("127.0.0.1", header), dev, None) == "dana@example.org"


def test_the_join_page_lets_an_extra_domain_in_through_iap_and_still_refuses_others(tmp_path):
    from starlette.testclient import TestClient

    from onthat.hub.store import Store
    from onthat.hub.web import build_web_app

    def join(cfg, email):
        verifier = IapVerifier(AUD, cfg.domains, jwks=StubJwks(KEY))
        app = build_web_app(Store(tmp_path / "hub.db"), cfg, clock=lambda: PAST, verifier=verifier)
        client = TestClient(app, client=("10.0.0.7", 50000))
        r = client.get("/join", headers={IAP_HEADER: _token(email=email)})
        return r.status_code, "Not signed in" in r.text

    site = {"api_url": "https://hub-api.example.com", "web_origin": "https://hub.example.com"}
    one = HubConfig(db_path=tmp_path / "hub.db", domain="example.com", **site)
    two = HubConfig(
        db_path=tmp_path / "hub.db", domain="example.com", extra_domains=("example.org",), **site
    )
    assert join(one, "noor@example.org") == (403, True)  # before: turned away
    assert join(two, "noor@example.org") == (200, False)  # after: the Join page
    assert join(two, "dana@example.com") == (200, False)
    assert join(two, "eve@example.net") == (403, True)
    assert join(two, "eve@example.org.evil.com") == (403, True)
