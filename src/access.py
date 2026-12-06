"""Cloudflare Access JWT check for the state-changing fault tools (Cf-Access-Jwt-Assertion header)."""
import jwt

import config

TEAM = "https://sh1220.cloudflareaccess.com"
HEADER = "cf-access-jwt-assertion"
_jwks = jwt.PyJWKClient(f"{TEAM}/cdn-cgi/access/certs")  # caches the JWKS, refetches on unknown kid


class Denied(Exception):
    pass


def verify(token: str | None) -> str:
    """Return the caller (email, else sub) for a valid Access JWT; raise Denied otherwise."""
    if not token:
        raise Denied("fault tools require a Cloudflare Access JWT (Cf-Access-Jwt-Assertion header): "
                     "call them through the Access-protected endpoint https://mcp.sh1220.com/mcp")
    aud = config.CF_ACCESS_AUD
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], issuer=TEAM, audience=aud or None,
                            options={"require": ["exp", "iss"] + (["aud"] if aud else []), "verify_aud": bool(aud)})
    except jwt.PyJWTError as e:
        raise Denied(f"invalid Cloudflare Access JWT: {e}") from None
    email = str(claims.get("email", "")).lower()
    if config.FAULT_ALLOWED_EMAILS and email not in config.FAULT_ALLOWED_EMAILS:
        raise Denied(f"{email or 'this identity'} is not allowed to run fault tools (FAULT_ALLOWED_EMAILS)")
    return email or str(claims.get("sub", ""))
