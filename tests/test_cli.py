"""Testes unitários da CLI unificada e do bootstrap `CliRuntime`."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from dataclasses import dataclass
from unittest.mock import MagicMock, patch

from financas import cli
from financas.config import AppConfig


@dataclass
class _RelatorioFake:
    alteracoes: bool
    texto: str

    @property
    def tem_alteracoes(self) -> bool:
        return self.alteracoes

    def formatar_resumo(self) -> str:
        return self.texto


class TestCliParser(unittest.TestCase):
    """Garante que o parser principal cobre todos os 6 subcomandos e flags globais."""

    def test_parse_todos_subcomandos_e_flags_globais(self) -> None:
        parser = cli.construir_parser_principal()

        args_ing = parser.parse_args(["-q", "ingest", "--dry-run", "faturas/a.pdf"])
        self.assertTrue(args_ing.quiet)
        self.assertEqual(args_ing.comando, "ingest")
        self.assertTrue(args_ing.dry_run)
        self.assertEqual(args_ing.caminhos, ["faturas/a.pdf"])

        args_fix = parser.parse_args(["-v", "fixos", "2026-Dezembro", "--notificar"])
        self.assertTrue(args_fix.verbose)
        self.assertEqual(args_fix.comando, "fixos")
        self.assertEqual(args_fix.mes_competencia, "2026-Dezembro")
        self.assertTrue(args_fix.notificar)

        args_inv = parser.parse_args(["investimentos", "--cotacao", "--fechar-mes", "--dry-run"])
        self.assertEqual(args_inv.comando, "investimentos")
        self.assertTrue(args_inv.cotacao)
        self.assertTrue(args_inv.fechar_mes)
        self.assertTrue(args_inv.dry_run)

        args_tel = parser.parse_args(["telegram", "--sync", "--checar-previstos", "--virar-mes"])
        self.assertEqual(args_tel.comando, "telegram")
        self.assertTrue(args_tel.sync)
        self.assertTrue(args_tel.checar_previstos)
        self.assertTrue(args_tel.virar_mes)

        self.assertEqual(parser.parse_args(["inspect"]).comando, "inspect")
        self.assertEqual(parser.parse_args(["setup"]).comando, "setup")


class TestCliRuntime(unittest.TestCase):
    """Valida inicialização lazy e fechamento determinístico de recursos HTTP."""

    def _config(self, token_telegram: str | None = "tg-token") -> AppConfig:
        return AppConfig(
            notion_token="notion-token",
            telegram_bot_token=token_telegram,
            telegram_chat_id="12345",
        )

    def test_runtime_abre_e_fecha_clientes_lazy(self) -> None:
        mock_notion = MagicMock()
        mock_notion.__enter__.return_value = mock_notion
        mock_market = MagicMock()
        mock_market.__enter__.return_value = mock_market
        mock_bot = MagicMock()
        mock_bot.__enter__.return_value = mock_bot

        with (
            patch.object(cli.AppConfig, "from_env", return_value=self._config()),
            patch.object(cli, "NotionClient", return_value=mock_notion) as notion_cls,
            patch.object(cli, "MarketDataService", return_value=mock_market) as market_cls,
            patch("financas.telegram.service.TelegramBotService", return_value=mock_bot) as bot_cls,
            patch.object(cli.NotionRepositories, "from_client", return_value=MagicMock()),
        ):
            with cli.CliRuntime() as rt:
                notion_cls.assert_called_once_with(token="notion-token")
                market_cls.assert_not_called()
                bot_cls.assert_not_called()

                self.assertIs(rt.notion, mock_notion)
                self.assertIs(rt.market_data, mock_market)
                self.assertIs(rt.market_data, mock_market)  # cacheado
                self.assertIs(rt.bot_service, mock_bot)
                self.assertIs(rt.bot_service, mock_bot)  # cacheado

                market_cls.assert_called_once()
                bot_cls.assert_called_once()

            mock_bot.__exit__.assert_called_once()
            mock_market.__exit__.assert_called_once()
            mock_notion.__exit__.assert_called_once()

    def test_runtime_telegram_client_exige_token(self) -> None:
        mock_notion = MagicMock()
        with cli.CliRuntime(config=self._config(token_telegram=None), notion_client=mock_notion) as rt:
            with self.assertRaises(ValueError):
                _ = rt.telegram_client

    def test_runtime_fora_do_context_manager_levanta_erro(self) -> None:
        rt = cli.CliRuntime(config=self._config())
        with self.assertRaises(RuntimeError):
            _ = rt.notion


class TestExecutarComModoEDespacho(unittest.TestCase):
    """Testa todos os fluxos de `executar_com_modo` e o despacho em `main`."""

    def test_executar_com_modo_todos_os_caminhos(self) -> None:
        chamadas: list[bool] = []

        def acao_com_mudanca(dry: bool) -> _RelatorioFake:
            chamadas.append(dry)
            return _RelatorioFake(True, f"dry={dry}")

        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.executar_com_modo(acao_com_mudanca, dry_run=True, interactive=False, mensagem_confirmacao="?")
        self.assertEqual(chamadas, [True])
        self.assertIn("dry=True", buf.getvalue())

        chamadas.clear()
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.executar_com_modo(
                lambda dry: (chamadas.append(dry), _RelatorioFake(False, "nada"))[1],
                dry_run=False,
                interactive=True,
                mensagem_confirmacao="?",
            )
        self.assertEqual(chamadas, [True])
        self.assertIn("Nenhuma alteração pendente", buf.getvalue())

        chamadas.clear()
        buf = io.StringIO()
        with patch("builtins.input", return_value="n"), redirect_stdout(buf):
            cli.executar_com_modo(acao_com_mudanca, dry_run=False, interactive=True, mensagem_confirmacao="?")
        self.assertEqual(chamadas, [True])
        self.assertIn("cancelada", buf.getvalue())

        chamadas.clear()
        buf = io.StringIO()
        with patch("builtins.input", return_value="s"), redirect_stdout(buf):
            cli.executar_com_modo(acao_com_mudanca, dry_run=False, interactive=True, mensagem_confirmacao="?")
        self.assertEqual(chamadas, [True, False])
        self.assertIn("dry=False", buf.getvalue())

        chamadas.clear()
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.executar_com_modo(acao_com_mudanca, dry_run=False, interactive=False, mensagem_confirmacao="?")
        self.assertEqual(chamadas, [False])
        self.assertIn("dry=False", buf.getvalue())

    def test_main_despacha_com_runtime_injetado(self) -> None:
        runtime = MagicMock()

        with patch.object(cli, "executar_inspect") as mock_inspect:
            cli.main(["inspect"], runtime=runtime)
            mock_inspect.assert_called_once_with(runtime=runtime)

        with patch.object(cli, "executar_setup") as mock_setup:
            cli.main(["setup"], runtime=runtime)
            mock_setup.assert_called_once_with(runtime=runtime)

        with patch.object(cli, "executar_fixos") as mock_fixos:
            cli.main(["fixos", "2026-Dezembro", "--dry-run"], runtime=runtime)
            mock_fixos.assert_called_once()
            self.assertEqual(mock_fixos.call_args[1]["runtime"], runtime)

        with patch.object(cli, "executar_telegram") as mock_tel:
            cli.main(["telegram", "--sync", "--dry-run"], runtime=runtime)
            mock_tel.assert_called_once()
            self.assertEqual(mock_tel.call_args[1]["runtime"], runtime)


if __name__ == "__main__":
    unittest.main()
