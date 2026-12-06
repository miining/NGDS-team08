"""Cloudflare Access JWT check for the state-changing fault tools (Cf-Access-Jwt-Assertion header)."""
import jwt

import config

TEAM = "https://sh1220.cloudflareaccess.com"
HEADER = "cf-access-jwt-assertion"
_jwks = jwt.PyJWKClient(f"{TEAM}/cdn-cgi/access/certs")  # caches the JWKS, refetches on unknown kid


class Denied(Exception):
    pass


def verify(token: str | None) -> str:
    """Return the caller's email for a valid Access JWT; raise Denied otherwise (fails closed)."""
    aud = config.CF_ACCESS_AUD
    if not aud:  # without an audience any Access app's token for this team would pass
        raise Denied("CF_ACCESS_AUD not configured: fault tools are disabled until mcp.accessAud is set")
    if not token:
        raise Denied("fault tools require a Cloudflare Access JWT (Cf-Access-Jwt-Assertion header): "
                     "call them through the Access-protected endpoint https://mcp.sh1220.com/mcp")
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], issuer=TEAM, audience=aud,
                            options={"require": ["exp", "iss", "aud"], "verify_aud": True})
    except jwt.PyJWTError as e:
        raise Denied(f"invalid Cloudflare Access JWT: {e}") from None
    email = str(claims.get("email") or "").strip().lower()
    if not email:
        raise Denied("Cloudflare Access JWT has no email claim (service tokens are not allowed)")
    if config.FAULT_ALLOWED_EMAILS and email not in config.FAULT_ALLOWED_EMAILS:
        raise Denied(f"{email} is not allowed to run fault tools (FAULT_ALLOWED_EMAILS)")
    return email
