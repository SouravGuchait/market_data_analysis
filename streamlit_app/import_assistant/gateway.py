"""Django REST gateway for the import assistant."""

from __future__ import annotations

from collections.abc import Callable

from streamlit_app.api import endpoints
from streamlit_app.api.client import ApiClient
from streamlit_app.api.errors import ApiError
from streamlit_app.config import import_timeout_seconds
from streamlit_app.import_assistant.models import (
    CompiledDocument,
    GatewayError,
    ImportRequest,
    IngestionSnapshot,
    OwnedConfiguration,
    document_payload,
)
from streamlit_app.import_assistant.parse import (
    configurations_from_payload,
    ingestions_from_payload,
    queued_ids,
)


class HttpDjangoGateway:
    """Owner-scoped ingestion and validation-rule calls."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def import_files(self, request: ImportRequest) -> tuple[str, ...]:
        payload = self._call(
            lambda: endpoints.post_json(
                self._client,
                "/api/v1/ingestion/files/import/",
                {
                    "storage_backends": list(request.storage_backends),
                    "storage_prefix": request.storage_prefix,
                },
                timeout=import_timeout_seconds(),
            )
        )
        return queued_ids(payload)

    def list_ingestions(self) -> tuple[IngestionSnapshot, ...]:
        payload = self._call(
            lambda: endpoints.get_json(self._client, "/api/v1/ingestion/", {"page_size": 100})
        )
        return ingestions_from_payload(payload)

    def list_configurations(self) -> tuple[OwnedConfiguration, ...]:
        payload = self._call(
            lambda: endpoints.get_json(self._client, "/api/v1/rules/", {"page_size": 100})
        )
        return configurations_from_payload(payload)

    def save_compiled(self, configuration_id: str, document: CompiledDocument) -> None:
        self._call(
            lambda: endpoints.post_json(
                self._client,
                f"/api/v1/rules/{configuration_id}/compiled-config/",
                document_payload(document),
            )
        )

    def approve(self, configuration_id: str) -> None:
        self._post_rule(configuration_id, "approve", {})

    def reject(self, configuration_id: str) -> None:
        self._post_rule(configuration_id, "reject", {})

    def modify(self, configuration_id: str, description: str) -> None:
        self._post_rule(configuration_id, "modify", {"description": description})

    def apply(self, configuration_id: str) -> None:
        self._call(
            lambda: endpoints.post_json(
                self._client,
                "/api/v1/ingestion/apply/",
                {"configuration_id": configuration_id},
            )
        )

    def _post_rule(
        self,
        configuration_id: str,
        action: str,
        body: dict[str, object],
    ) -> None:
        self._call(
            lambda: endpoints.post_json(
                self._client,
                f"/api/v1/rules/{configuration_id}/{action}/",
                body,
            )
        )

    def _call(self, action: Callable[[], object]) -> object:
        try:
            return action()
        except ApiError as exc:
            raise GatewayError(exc.message, status_code=exc.status_code) from exc
