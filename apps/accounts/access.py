"""Resolve the current user from a JWT access token."""

from __future__ import annotations

from django.contrib.auth.base_user import AbstractBaseUser
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import TokenError

NOT_AUTHENTICATED = "not authenticated"
_BEARER = "bearer "


class NotAuthenticated(Exception):
    """The access token is missing, expired, or not a valid access token."""

    def __init__(self) -> None:
        super().__init__(NOT_AUTHENTICATED)


def authenticate_access_token(raw_token: str | None) -> AbstractBaseUser:
    """Return the active user for a SimpleJWT access token.

    Refresh tokens and unsigned strings fail the same way as a missing token.
    """

    token = _access_token(raw_token)
    user = None if token is None else _user_for_token(token)
    if user is None or getattr(user, "is_active", False) is not True:
        raise NotAuthenticated()
    return user


def _access_token(raw_token: str | None) -> str | None:
    if raw_token is None:
        return None
    token = raw_token.strip()
    if token.lower().startswith(_BEARER):
        token = token[len(_BEARER) :].strip()
    if token == "":
        return None
    return token


def _user_for_token(token: str) -> AbstractBaseUser | None:
    authenticator = JWTAuthentication()
    try:
        validated = authenticator.get_validated_token(token.encode("utf-8"))
        user = authenticator.get_user(validated)
    except (AuthenticationFailed, TokenError):
        return None
    if isinstance(user, AbstractBaseUser):
        return user
    return None
