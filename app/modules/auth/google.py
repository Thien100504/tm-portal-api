"""Sign in with Google: verify the ID token the browser got from Google.

The web page uses Google Identity Services, which hands it a signed ID token
(a JWT). The token is checked here against Google's public keys, so a forged or
foreign token is refused without trusting anything the browser says.
"""

from dataclasses import dataclass

import jwt
from starlette.concurrency import run_in_threadpool

GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")

# Google rotates its keys every few days; the client caches them for an hour
# and fetches again when a token names a key it does not know
_jwks = jwt.PyJWKClient(GOOGLE_CERTS_URL, cache_keys=True, lifespan=3600, timeout=10)


class GoogleTokenError(Exception):
    """The token is not a valid Google ID token for this app."""


class GoogleUnavailableError(Exception):
    """Google's keys could not be fetched."""


@dataclass(frozen=True)
class GoogleIdentity:
    sub: str
    email: str
    email_verified: bool
    name: str | None
    picture: str | None


def _decode(credential: str, client_id: str) -> dict:
    key = _jwks.get_signing_key_from_jwt(credential)
    return jwt.decode(
        credential,
        key.key,
        algorithms=["RS256"],
        audience=client_id,
        issuer=GOOGLE_ISSUERS,
        options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        leeway=30,  # small clock differences between Google and this server
    )


async def verify_id_token(credential: str, client_id: str) -> GoogleIdentity:
    """Check signature, audience (this app), issuer and expiry of a Google ID token."""
    try:
        # the key client uses blocking urllib
        claims = await run_in_threadpool(_decode, credential, client_id)
    except jwt.PyJWKClientConnectionError as exc:
        raise GoogleUnavailableError() from exc
    except jwt.PyJWTError as exc:
        raise GoogleTokenError() from exc

    email = claims.get("email")
    if not isinstance(email, str) or not email:
        raise GoogleTokenError()
    return GoogleIdentity(
        sub=str(claims["sub"]),
        email=email.strip().lower(),
        # Google sends a boolean; very old tokens sent the string "true"
        email_verified=claims.get("email_verified") in (True, "true"),
        name=claims.get("name") or None,
        picture=claims.get("picture") or None,
    )
