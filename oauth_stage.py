"""Opt-in OAuth resource-server validation for a separate test deployment.

The identity provider issues tokens; this application does not handle
passwords, authorization codes, refresh tokens or provider client secrets.
"""
import os
from urllib.parse import urlsplit

import jwt

SCOPE = "documents:use"


def _https_origin(value: str) -> str:
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.path not in ("", "/") or parts.query or parts.fragment):
        raise ValueError("OAuth staging requires HTTPS origins")
    return value.rstrip("/")


class StageOAuth:
    def __init__(self, issuer: str, public_origin: str, client_id: str):
        self.issuer = _https_origin(issuer) + "/"
        self.origin = _https_origin(public_origin)
        if not client_id or len(client_id) > 255 or any(c.isspace() for c in client_id):
            raise ValueError("A registered OAuth staging client ID is required")
        self.client_id = client_id
        self.resource = self.origin + "/mcp"
        self.metadata_url = self.origin + "/.well-known/oauth-protected-resource/mcp"
        self._jwks = jwt.PyJWKClient(self.issuer + ".well-known/jwks.json", timeout=3)

    @classmethod
    def from_env(cls, public_origin: str, workdir: str):
        if os.environ.get("DS_OAUTH_STAGE") != "1":
            return None
        origin = _https_origin(public_origin)
        host = urlsplit(origin).hostname
        if host in ("mcp.documentsigner.online", "documentsigner.online",
                    "document-signer-mcp.onrender.com", "document-signer-mcp.fly.dev") or not workdir:
            raise ValueError("Use a separate staging host and empty workspace volume")
        return cls(os.environ["DS_OAUTH_ISSUER"], origin, os.environ["DS_OAUTH_CLIENT_ID"])

    def metadata(self) -> dict:
        return {
            "resource": self.resource,
            "resource_name": "Document Signer (staging)",
            "authorization_servers": [self.issuer],
            "bearer_methods_supported": ["header"],
            "scopes_supported": [SCOPE],
        }

    def authenticate(self, token: str) -> str | None:
        if not token or len(token) > 8192:
            return None
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
                return None
            # Use only keys from the configured issuer. Unknown kid does not
            # force a network refresh; a normal key refresh follows the cache TTL.
            key = next((k.key for k in self._jwks.get_signing_keys() if k.key_id == kid), None)
            if key is None:
                return None
            claims = jwt.decode(
                token, key, algorithms=["RS256"], audience=self.resource, issuer=self.issuer,
                options={"require": ["exp", "iat", "sub", "aud", "iss", "azp", "scope"]},
            )
            subject = claims["sub"]
            if (claims["azp"] == self.client_id
                    and isinstance(claims["scope"], str) and SCOPE in claims["scope"].split()
                    and isinstance(subject, str) and 0 < len(subject) <= 255
                    and not subject.endswith("@clients")
                    and claims.get("gty") not in ("client-credentials", "client_credentials")):
                return subject
        except (jwt.PyJWTError, ValueError, TypeError, OSError):
            pass
        return None
