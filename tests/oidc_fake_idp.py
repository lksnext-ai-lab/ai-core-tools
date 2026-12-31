"""A fake identity provider for tests. No network and no real sleeps.

Usage::

    idp = FakeIdP()                      # publishes the keys "rsa-1" and "ec-1"
    store = SigningKeyStore(settings, transport=idp.transport)   # settings.issuer == idp.issuer
    token = idp.sign({"sub": "42", ...})                         # claims are signed as given

What a test can change at any time:

- ``keys``: published private keys by key ID; ``add_key`` and ``rotate`` create new ones.
- ``extra_jwks``: raw entries added to the key document, for example broken ones.
- ``discovery``: entries that replace those of the discovery document, for example ``issuer``.
- ``unreachable``: every request fails to connect.
- ``never_answers``: requests wait until they are cancelled.
- ``gate``: an ``asyncio.Event``; requests wait until it is set.
- ``discovery_requests`` and ``jwks_requests``: how often each document was asked for.
"""

import asyncio
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

import httpx2
from joserfc import jws, jwt
from joserfc.jwk import ECKey, RSAKey

DEFAULT_ISSUER = "https://idp.test/realms/mattin"


@lru_cache(maxsize=None)
def _key(kid: str, kty: str) -> RSAKey | ECKey:
    """Cached, because creating an RSA key is slow. The same ID gives the same key in every IdP."""
    if kty == "EC":
        return ECKey.generate_key("P-256", {"kid": kid, "use": "sig"})
    return RSAKey.generate_key(2048, {"kid": kid, "use": "sig"})


class FakeIdP:
    """Discovery document, key document and token signing of one issuer."""

    def __init__(self, issuer: str = DEFAULT_ISSUER, *, discovery_url: str | None = None) -> None:
        self.issuer = issuer
        self.discovery_url = discovery_url or issuer.rstrip("/") + "/.well-known/openid-configuration"
        self.jwks_uri = issuer.rstrip("/") + "/keys"
        self.keys: dict[str, RSAKey | ECKey] = {}
        self.extra_jwks: list[Any] = []
        self.discovery: dict[str, Any] = {}
        self.unreachable = False
        self.never_answers = False
        self.gate: asyncio.Event | None = None
        self.discovery_requests = 0
        self.jwks_requests = 0
        self.transport = httpx2.MockTransport(self._handle)
        self.add_key("rsa-1")
        self.add_key("ec-1", "EC")

    def add_key(self, kid: str, kty: str = "RSA") -> None:
        """Publish one more key. ``kty`` is "RSA" or "EC"."""
        self.keys[kid] = _key(kid, kty)

    def rotate(self, kid: str, kty: str = "RSA") -> None:
        """Withdraw all keys and publish a new one."""
        self.keys.clear()
        self.add_key(kid, kty)

    def jwks(self) -> list[Any]:
        """Public keys as published."""
        return [key.as_dict(private=False) for key in self.keys.values()] + self.extra_jwks

    def sign(
        self,
        claims: Mapping[str, Any],
        kid: str = "rsa-1",
        alg: str = "RS256",
        header: Mapping[str, Any] | None = None,
    ) -> str:
        """Sign ``claims`` with the published key ``kid``; ``alg`` must fit its type (ES256 for "ec-1").

        ``header`` adds or replaces header entries, and ``None`` as a value removes one:
        ``{"kid": "other"}``, ``{"kid": None}``, ``{"typ": "at+jwt"}``.
        """
        full_header = {"alg": alg, "kid": kid, **(header or {})}
        full_header = {name: value for name, value in full_header.items() if value is not None}
        # Not strict, so that tests can add headers that no standard defines.
        registry = jws.JWSRegistry(algorithms=[alg], strict_check_header=False)
        return jwt.encode(full_header, dict(claims), self.keys[kid], registry=registry)

    async def _handle(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == self.discovery_url:
            self.discovery_requests += 1
        elif url == self.jwks_uri:
            self.jwks_requests += 1
        if self.unreachable:
            raise httpx2.ConnectError("unreachable", request=request)
        if self.never_answers:
            await asyncio.Event().wait()
        if self.gate is not None:
            await self.gate.wait()
        if url == self.discovery_url:
            document = {"issuer": self.issuer, "jwks_uri": self.jwks_uri, **self.discovery}
            return httpx2.Response(200, json=document)
        if url == self.jwks_uri:
            return httpx2.Response(200, json={"keys": self.jwks()})
        return httpx2.Response(404)
