"""Cliente HTTP resiliente para a API REST do Notion.

Implementa:
- Controle de taxa de requisições (~3 req/s documentado pela Notion API).
- Retry automático com respeito ao header `Retry-After` (HTTP 429) e
  exponential backoff para falhas transitórias de servidor (HTTP 5xx) e de rede.
- Paginação transparente para queries de databases, busca e blocos filhos.
"""

from __future__ import annotations

import logging
from types import TracebackType
from typing import Any

import requests

from financas.config import NOTION_API_VERSION, NOTION_BASE_URL
from financas.http import HttpTransportError, ResilientHttpClient

logger = logging.getLogger(__name__)


class NotionApiError(RuntimeError):
    """Exceção levantada quando a API do Notion retorna erro não recuperável ou esgota tentativas."""

    def __init__(self, method: str, path: str, status_code: int | None, code: str, message: str) -> None:
        status_str = f"HTTP {status_code}" if status_code is not None else "NETWORK/RETRY"
        super().__init__(f"{method} {path} -> {status_str} ({code}): {message}")
        self.method = method
        self.path = path
        self.status_code = status_code
        self.code = code
        self.message = message


class NotionClient:
    """Cliente da API do Notion com gerenciamento de sessão, rate limit e paginação."""

    def __init__(
        self,
        token: str,
        base_url: str = NOTION_BASE_URL,
        notion_version: str = NOTION_API_VERSION,
        min_interval_s: float = 0.35,
        max_retries: int = 5,
        timeout_s: int = 30,
    ) -> None:
        if not token or not token.strip():
            raise ValueError("Token do Notion não pode ser vazio.")
        self._base_url = base_url.rstrip("/")
        self._http = ResilientHttpClient(
            headers={
                "Authorization": f"Bearer {token.strip()}",
                "Notion-Version": notion_version,
                "Content-Type": "application/json",
            },
            min_interval_s=min_interval_s,
            max_retries=max_retries,
            timeout_s=timeout_s,
            backoff_s=1.0,
            respect_retry_after=True,
        )

    @property
    def _session(self) -> requests.Session:
        return self._http.session

    @_session.setter
    def _session(self, value: requests.Session) -> None:
        self._http.session = value

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> NotionClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        try:
            resp = self._http.request(
                method,
                url,
                raise_on_retry_status=True,
                label=path,
                **kwargs,
            )
        except HttpTransportError as exc:
            raise NotionApiError(
                method=method,
                path=path,
                status_code=exc.status_code,
                code="max_retries_exceeded",
                message=str(exc),
            ) from exc

        try:
            dados = resp.json()
        except ValueError:
            dados = {}

        if resp.status_code >= 400:
            raise NotionApiError(
                method=method,
                path=path,
                status_code=resp.status_code,
                code=dados.get("code", "unknown_error"),
                message=dados.get("message", resp.text),
            )
        return dados

    def _paginate(
        self,
        method: str,
        path: str,
        base_payload: dict[str, Any] | None = None,
        use_query_params: bool = False,
    ) -> list[dict[str, Any]]:
        """Executa requisições paginadas (page_size=100) acumulando `results` até `has_more=False`."""
        resultados: list[dict[str, Any]] = []
        cursor: str | None = None

        while True:
            params_or_body: dict[str, Any] = {"page_size": 100}
            if base_payload:
                params_or_body.update(base_payload)
            if cursor:
                params_or_body["start_cursor"] = cursor

            if use_query_params:
                dados = self.request(method, path, params=params_or_body)
            else:
                dados = self.request(method, path, json=params_or_body)

            resultados.extend(dados.get("results", []))
            if not dados.get("has_more"):
                return resultados
            cursor = dados.get("next_cursor")

    # --- Endpoints de Usuário / Bot ---
    def get_me(self) -> dict[str, Any]:
        return self.request("GET", "/users/me")

    # --- Endpoints de Busca ---
    def search(self, filter_object: str | None = None, query: str | None = None) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {}
        if filter_object:
            payload["filter"] = {"value": filter_object, "property": "object"}
        if query:
            payload["query"] = query
        return self._paginate("POST", "/search", base_payload=payload)

    # --- Endpoints de Databases ---
    def get_database(self, database_id: str) -> dict[str, Any]:
        return self.request("GET", f"/databases/{database_id}")

    def create_database(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/databases", json=payload)

    def update_database(self, database_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("PATCH", f"/databases/{database_id}", json=payload)

    def query_database(
        self,
        database_id: str,
        filter_payload: dict[str, Any] | None = None,
        sorts: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {}
        if filter_payload:
            payload["filter"] = filter_payload
        if sorts:
            payload["sorts"] = sorts
        return self._paginate("POST", f"/databases/{database_id}/query", base_payload=payload)

    # --- Endpoints de Páginas e Blocos ---
    def create_page(self, database_id: str, properties: dict[str, Any]) -> dict[str, Any]:
        return self.request(
            "POST",
            "/pages",
            json={"parent": {"database_id": database_id}, "properties": properties},
        )

    def update_page(self, page_id: str, properties: dict[str, Any]) -> dict[str, Any]:
        return self.request("PATCH", f"/pages/{page_id}", json={"properties": properties})

    def delete_page(self, page_id: str) -> dict[str, Any]:
        """Exclui (move para a lixeira) uma página. A API do Notion não faz exclusão definitiva."""
        return self.request("PATCH", f"/pages/{page_id}", json={"archived": True})

    def get_block(self, block_id: str) -> dict[str, Any]:
        return self.request("GET", f"/blocks/{block_id}")

    def get_block_children(self, block_id: str) -> list[dict[str, Any]]:
        return self._paginate("GET", f"/blocks/{block_id}/children", use_query_params=True)
