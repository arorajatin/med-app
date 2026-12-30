import json
import urllib.error
import urllib.request
from functools import lru_cache

from fastapi import Depends, HTTPException, Request, status

from app.config import Settings, get_settings
from app.schemas import CurrentUser

# Google is the only sign-in method the first release supports. The identity
# provider can be configured to offer others, so the service checks the method
# itself rather than trusting the provider dashboard to be the only gate.
SUPPORTED_UPSTREAM_PROVIDERS = frozenset({"google"})
UNSUPPORTED_PROVIDER_DETAIL = (
    "Sign in with Google. This release does not support other sign-in methods."
)


def _bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("authorization")
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    return authorization.split(" ", 1)[1].strip()


def _dev_user(request: Request) -> CurrentUser | None:
    user_id = request.headers.get("x-user-id") or _bearer_token(request)
    if not user_id:
        return None
    return CurrentUser(id=user_id)


def _supabase_issuer(settings: Settings) -> str:
    assert settings.supabase_url is not None
    return f"{settings.supabase_url.rstrip('/')}/auth/v1"


def _supabase_jwks_url(settings: Settings) -> str:
    if settings.supabase_jwks_url:
        return settings.supabase_jwks_url
    return f"{_supabase_issuer(settings)}/.well-known/jwks.json"


@lru_cache(maxsize=8)
def _jwk_client(jwks_url: str):
    from jwt import PyJWKClient

    return PyJWKClient(jwks_url, cache_jwk_set=True, lifespan=600)


def _verify_supabase_via_user_endpoint(token: str, settings: Settings) -> dict:
    """Verify legacy HS256 Supabase access tokens directly against Supabase Auth."""

    if not settings.supabase_anon_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Supabase access token.",
        )
    url = f"{_supabase_issuer(settings)}/user"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "apikey": settings.supabase_anon_key,
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Supabase access token.",
        ) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Supabase access token.",
        )
    return {
        "sub": payload["id"],
        "email": payload.get("email"),
        "app_metadata": payload.get("app_metadata"),
    }


def _verify_supabase_jwt(token: str, settings: Settings) -> CurrentUser:
    if not settings.supabase_url:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SUPABASE_URL must be configured when DEV_AUTH_ENABLED=false.",
        )

    try:
        import jwt
    except ImportError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="PyJWT with crypto support is required for Supabase JWT verification.",
        ) from exc

    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Supabase access token.",
        ) from exc

    if header.get("alg") == "HS256" and settings.supabase_anon_key:
        claims = _verify_supabase_via_user_endpoint(token, settings)
    else:
        try:
            jwk_client = _jwk_client(_supabase_jwks_url(settings))
            signing_key = jwk_client.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256", "ES256"],
                audience=settings.supabase_jwt_audience,
                issuer=_supabase_issuer(settings),
                options={"require": ["exp", "iss", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Supabase access token.",
            ) from exc

    user_id = claims.get("sub")
    if not isinstance(user_id, str) or not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Supabase access token is missing a subject.",
        )

    upstream_provider = _upstream_provider(claims)
    if upstream_provider not in SUPPORTED_UPSTREAM_PROVIDERS:
        # Deny before any account is created or reconciled, so an identity made
        # with an unsupported method never reaches private data.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=UNSUPPORTED_PROVIDER_DETAIL,
        )

    return CurrentUser(
        id=user_id,
        email=_string_claim(claims.get("email")),
        upstream_provider=upstream_provider,
    )


def _string_claim(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _upstream_provider(claims: dict) -> str | None:
    """Read the sign-in method from `app_metadata`, which only Supabase can write.

    The sibling `user_metadata` is writable by the account holder, so it is never
    a trustworthy source for how an identity was verified.
    """

    app_metadata = claims.get("app_metadata")
    if not isinstance(app_metadata, dict):
        return None
    return _string_claim(app_metadata.get("provider"))


# definitive method
# _bearer_token -> extraction method
# _verify_supbase_jwt -> verification method
# _jwk_client -> jwks_client -> lru cache using supabase JWK URL
# signing_key -> extracted by jwk_client
# claims -> extracted from token, signing_key, audience, issuer, options
def get_current_user(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> CurrentUser:
    if settings.dev_auth_enabled:
        user = _dev_user(request)
        if user is not None:
            return user
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing local auth user. Send Authorization: Bearer <user_id>.",
        )

    token = _bearer_token(request)
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Supabase access token. Send Authorization: Bearer <jwt>.",
        )

    return _verify_supabase_jwt(token, settings)
