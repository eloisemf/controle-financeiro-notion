"""Transporte HTTP resiliente compartilhado por todas as integrações externas.

Centraliza:
- Gerenciamento de `requests.Session` e ciclo de vida via context manager.
- Rate limiting opcional (`min_interval_s`).
- Timeout padrão, retry automático com backoff exponencial em erros de rede
  e status transitórios (429/5xx), respeitando `Retry-After` quando presente.
"""

from __future__ import annotations

import logging
import time
from types import TracebackType
from typing import Any

import requests

logger = logging.getLogger(__name__)

DEFAULT_RETRY_STATUSES: tuple[int, ...] = (429, 500, 502, 503, 504)


class HttpTransportError(RuntimeError):
    """Exceção levantada quando uma requisição esgota tentativas ou falha de forma irrecuperável."""

    def __init__(
        self,
        method: str,
        url: str,
        message: str,
        *,
        status_code: int | None = None,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message)
        self.method = method
        self.url = url
        self.status_code = status_code
        self.cause = cause


class ResilientHttpClient:
    """Wrapper enxuto sobre `requests.Session` com throttling, timeout e retry/backoff."""

    def __init__(
        self,
        *,
        headers: dict[str, str] | None = None,
        timeout_s: int = 30,
        max_retries: int = 3,
        backoff_s: float = 1.0,
        min_interval_s: float = 0.0,
        retry_statuses: tuple[int, ...] = DEFAULT_RETRY_STATUSES,
        respect_retry_after: bool = True,
    ) -> None:
        self._timeout_s = timeout_s
        self._max_retries = max(1, max_retries)
        self._backoff_s = backoff_s
        self._min_interval_s = min_interval_s
        self._retry_statuses = retry_statuses
        self._respect_retry_after = respect_retry_after
        self._last_request_ts = 0.0
        self._session = requests.Session()
        if headers:
            self._session.headers.update(headers)

    @property
    def session(self) -> requests.Session:
        return self._session

    @session.setter
    def session(self, value: requests.Session) -> None:
        self._session = value

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> ResilientHttpClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def _throttle(self) -> None:
        if self._min_interval_s <= 0:
            return
        decorrido = time.monotonic() - self._last_request_ts
        espera = self._min_interval_s - decorrido
        if espera > 0:
            time.sleep(espera)
        self._last_request_ts = time.monotonic()

    def _calcular_espera_status(self, resp: requests.Response, tentativa: int) -> float:
        if self._respect_retry_after and resp.status_code == 429:
            raw_retry = resp.headers.get("Retry-After")
            if raw_retry is not None:
                try:
                    return max(0.0, float(raw_retry))
                except ValueError:
                    pass
        return self._backoff_s * (2 ** tentativa)

    def request(
        self,
        method: str,
        url: str,
        *,
        raise_on_retry_status: bool = False,
        label: str | None = None,
        **kwargs: Any,
    ) -> requests.Response:
        """Executa uma requisição HTTP com throttling e retry/backoff."""
        alvo_log = label or url
        kwargs.setdefault("timeout", self._timeout_s)
        ultimo_erro: Exception | None = None
        ultimo_status: int | None = None

        for tentativa in range(self._max_retries):
            self._throttle()
            try:
                resp = self._session.request(method, url, **kwargs)
            except (requests.RequestException, OSError) as exc:
                ultimo_erro = exc
                if tentativa + 1 < self._max_retries:
                    espera = self._backoff_s * (2 ** tentativa)
                    logger.warning(
                        "Oscilação de rede em %s %s (%s). Tentativa %d/%d em %.1fs...",
                        method,
                        alvo_log,
                        exc,
                        tentativa + 1,
                        self._max_retries,
                        espera,
                    )
                    time.sleep(espera)
                    continue
                raise HttpTransportError(
                    method,
                    url,
                    f"Falha de rede em {method} {alvo_log}: {exc}",
                    status_code=ultimo_status,
                    cause=exc,
                ) from exc

            ultimo_status = resp.status_code
            if resp.status_code in self._retry_statuses and tentativa + 1 < self._max_retries:
                espera = self._calcular_espera_status(resp, tentativa)
                logger.warning(
                    "HTTP %d transitório em %s %s. Tentativa %d/%d em %.1fs...",
                    resp.status_code,
                    method,
                    alvo_log,
                    tentativa + 1,
                    self._max_retries,
                    espera,
                )
                try:
                    resp.close()
                except Exception:
                    pass
                time.sleep(espera)
                continue

            if resp.status_code in self._retry_statuses and raise_on_retry_status:
                try:
                    resp.close()
                except Exception:
                    pass
                raise HttpTransportError(
                    method,
                    url,
                    f"Excedeu o limite de {self._max_retries} tentativas (HTTP {resp.status_code}) em {method} {alvo_log}.",
                    status_code=resp.status_code,
                )

            return resp

        raise HttpTransportError(
            method,
            url,
            f"Excedeu o limite de {self._max_retries} tentativas em {method} {alvo_log}.",
            status_code=ultimo_status,
            cause=ultimo_erro,
        )

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("POST", url, **kwargs)
