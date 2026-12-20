"""Testes unitários do transporte HTTP resiliente (`financas.http`)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

import requests

from financas.http import HttpTransportError, ResilientHttpClient


class TestResilientHttpClient(unittest.TestCase):
    """Garante retry/backoff, `Retry-After`, throttling e erro explícito ao esgotar tentativas."""

    def test_retry_em_erro_de_conexao_e_sucesso(self) -> None:
        resp_ok = MagicMock(status_code=200)
        with ResilientHttpClient(max_retries=3, backoff_s=0.1) as http:
            with (
                patch.object(
                    http.session,
                    "request",
                    side_effect=[requests.ConnectionError("reset"), resp_ok],
                ) as mock_req,
                patch("financas.http.time.sleep") as mock_sleep,
            ):
                resp = http.get("https://exemplo.com/api")
                self.assertIs(resp, resp_ok)
                self.assertEqual(mock_req.call_count, 2)
                mock_sleep.assert_called_once_with(0.1)

    def test_retry_429_respeita_header_retry_after(self) -> None:
        resp_429 = MagicMock(status_code=429, headers={"Retry-After": "2.5"})
        resp_ok = MagicMock(status_code=200)
        with ResilientHttpClient(max_retries=3, backoff_s=0.5, respect_retry_after=True) as http:
            with (
                patch.object(http.session, "request", side_effect=[resp_429, resp_ok]) as mock_req,
                patch("financas.http.time.sleep") as mock_sleep,
            ):
                resp = http.post("https://exemplo.com/api")
                self.assertIs(resp, resp_ok)
                self.assertEqual(mock_req.call_count, 2)
                resp_429.close.assert_called_once()
                mock_sleep.assert_called_once_with(2.5)

    def test_retry_503_com_backoff_exponencial_e_erro_se_raise_ativo(self) -> None:
        resp_503_a = MagicMock(status_code=503, headers={})
        resp_503_b = MagicMock(status_code=503, headers={})
        with ResilientHttpClient(max_retries=2, backoff_s=1.0) as http:
            with (
                patch.object(
                    http.session, "request", side_effect=[resp_503_a, resp_503_b]
                ) as mock_req,
                patch("financas.http.time.sleep") as mock_sleep,
            ):
                with self.assertRaises(HttpTransportError) as ctx:
                    http.get("https://exemplo.com/api", raise_on_retry_status=True)
                self.assertEqual(ctx.exception.status_code, 503)
                self.assertEqual(mock_req.call_count, 2)
                mock_sleep.assert_called_once_with(1.0)

    def test_esgotar_tentativas_de_rede_levanta_http_transport_error(self) -> None:
        with ResilientHttpClient(max_retries=2, backoff_s=0.0) as http:
            with (
                patch.object(
                    http.session,
                    "request",
                    side_effect=requests.Timeout("timed out"),
                ),
                patch("financas.http.time.sleep"),
            ):
                with self.assertRaises(HttpTransportError) as ctx:
                    http.get("https://exemplo.com/api")
                self.assertIsInstance(ctx.exception.cause, requests.Timeout)

    def test_throttle_respeita_intervalo_minimo(self) -> None:
        resp_ok = MagicMock(status_code=200)
        with ResilientHttpClient(min_interval_s=0.5, max_retries=1) as http:
            with (
                patch.object(http.session, "request", return_value=resp_ok),
                patch("financas.http.time.monotonic", side_effect=[10.0, 10.0, 10.2, 10.5]),
                patch("financas.http.time.sleep") as mock_sleep,
            ):
                http.get("https://exemplo.com/1")
                http.get("https://exemplo.com/2")
                self.assertEqual(mock_sleep.call_count, 1)
                self.assertAlmostEqual(mock_sleep.call_args[0][0], 0.3, places=5)


if __name__ == "__main__":
    unittest.main()
