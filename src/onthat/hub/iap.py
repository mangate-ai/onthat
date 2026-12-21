"""Who is asking, on the web listener: Google IAP's signed header.

The load balancer's IAP signs every request with an ES256 JWT in `x-goog-iap-jwt-assertion`.
We check the signature against Google's published keys, the issuer, our backend's audience
and that the email is at one of the team's domains; anything else is nobody. With `--dev` on
127.0.0.1 a plain header stands in for IAP, so the pages can be tried locally.
"""

from __future__ import annotations

import logging
from typing import Protocol

import jwt
from starlette.requests import Request

from onthat.hub.config import HubConfig

IAP_JWK_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
IAP_HEADER = "x-goog-iap-jwt-assertion"
DEV_HEADER = "x-onthat-dev-email"
IAP_ISSUER = "https://cloud.google.com/iap"
LEEWAY_S = 30  # clock skew between the load balancer and this VM

log = logging.getLogger("onthat.hub")


class SignIn(Protocol):
    """How the web pages know who is asking. Google's IAP is the one built in. Another way to
    sign in is a class with this method, made in serve.py from the hub's config."""

    def email_of(self, request: Request) -> str | None:
        """The verified, lower-cased email at one of the team's domains, or None."""


class IapVerifier:
    def __init__(
        self, audience: str, domains: tuple[str, ...], jwks: jwt.PyJWKClient | None = None
    ) -> None:
        self._audience = audience
        self._domains = domains  # lower-cased and non-empty, as HubConfig.domains gives them
        # The keys rotate rarely; cache them so a page view is not a fetch.
        self._jwks = jwks or jwt.PyJWKClient(IAP_JWK_URL, cache_keys=True, lifespan=3600)

    def email_of(self, request: Request) -> str | None:
        return self.email(request.headers.get(IAP_HEADER))

    def email(self, assertion: str | None) -> str | None:
        """The verified, lower-cased email, or None for a missing or bad assertion."""
        if not assertion:
            return None
        try:
            key = self._jwks.get_signing_key_from_jwt(assertion)
            claims = jwt.decode(
                assertion,
                key,
                algorithms=["ES256"],
                audience=self._audience,
                issuer=IAP_ISSUER,
                leeway=LEEWAY_S,
                options={"require": ["exp", "iat", "aud", "iss"]},
            )
        except jwt.PyJWTError as exc:
            log.info("iap: rejected (%s)", type(exc).__name__)
            return None
        email = claims.get("email")
        if not isinstance(email, str) or not in_domain(email, self._domains):
            return None
        return email.lower()


def in_domain(email: str, domains: tuple[str, ...]) -> bool:
    """Whether the email is at one of the team's domains (HubConfig.domains: lower-cased, none
    empty); with no domains, nobody is."""
    return email.lower().endswith(tuple("@" + d for d in domains)) if domains else False


def request_email(request: Request, cfg: HubConfig, verifier: SignIn | None) -> str | None:
    """The signed-in email for a web request, or None (the page then refuses)."""
    client = request.client
    if cfg.dev and client is not None and client.host == "127.0.0.1":
        email = request.headers.get(DEV_HEADER, "").strip().lower()
        return email if in_domain(email, cfg.domains) else None
    if verifier is None:
        return None
    return verifier.email_of(request)
