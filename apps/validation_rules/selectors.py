"""Owner-scoped reads for validation configurations."""

from __future__ import annotations

import uuid

from django.contrib.auth.base_user import AbstractBaseUser
from django.db.models import Prefetch, QuerySet

from .models import (
    UserValidationConfiguration,
    ValidationConfigurationStatus,
    ValidationConfigurationVersion,
)


def list_owned_configurations(user: AbstractBaseUser) -> QuerySet[UserValidationConfiguration]:
    """Return configurations belonging to the authenticated user."""

    return UserValidationConfiguration.objects.filter(user=user).select_related(
        "current_version",
        "current_version__approved_by",
    )


def get_owned_configuration(
    user: AbstractBaseUser,
    configuration_id: uuid.UUID,
    *,
    include_history: bool = False,
) -> UserValidationConfiguration | None:
    """Fetch an owned configuration, optionally preloading all versions."""

    queryset = list_owned_configurations(user)
    if include_history:
        queryset = queryset.prefetch_related(
            Prefetch(
                "versions",
                queryset=ValidationConfigurationVersion.objects.select_related("approved_by"),
            )
        )
    return queryset.filter(pk=configuration_id).first()


def approved_configuration_ids(
    user: AbstractBaseUser,
    asset_type: str,
) -> tuple[uuid.UUID, ...]:
    """Return owned configurations of one asset type that have stored approved rules."""

    identifiers = (
        UserValidationConfiguration.objects.filter(
            user=user,
            asset_type=asset_type,
            versions__status=ValidationConfigurationStatus.APPROVED,
            versions__compiled_config__isnull=False,
        )
        .order_by("created_at", "id")
        .distinct()
        .values_list("pk", flat=True)
    )
    return tuple(identifiers)


def latest_approved_for_configuration(
    user: AbstractBaseUser,
    configuration_id: uuid.UUID,
) -> ValidationConfigurationVersion | None:
    """Return the newest approved rules stored on one owned configuration."""

    return (
        ValidationConfigurationVersion.objects.filter(
            configuration__user=user,
            configuration_id=configuration_id,
            status=ValidationConfigurationStatus.APPROVED,
            compiled_config__isnull=False,
        )
        .select_related("configuration")
        .order_by("-version", "-id")
        .first()
    )


def sole_approved_version(
    user: AbstractBaseUser,
    asset_type: str,
) -> ValidationConfigurationVersion | None:
    """Return approved rules only when the user has one such configuration."""

    identifiers = approved_configuration_ids(user, asset_type)
    if len(identifiers) != 1:
        return None
    return latest_approved_for_configuration(user, identifiers[0])
