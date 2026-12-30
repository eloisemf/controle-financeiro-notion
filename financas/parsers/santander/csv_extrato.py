"""Parser determinístico para extrato CSV de conta corrente do Santander."""

from __future__ import annotations

from collections.abc import Iterable
import csv
from datetime import date
from decimal import Decimal
import io
from pathlib import Path
import re

from financas.domain.billing import competencia_conta_corrente, formatar_mes_competencia
from financas.domain.classification import ClassificadorCategoria, identificar_pessoa_reembolso
from financas.domain.models import (
    CATEGORIA_EMPRESTIMO,
    LancamentoTransacao,
    Pessoa,
    Recorrencia,
    TipoTransacao,
    normalizar_texto_chave,
    para_decimal,
)
from financas.parsers.base import BaseDocumentoParser
from financas.parsers.sanitization import MascaradorDadosSensiveis


class SantanderExtratoCsvParser(BaseDocumentoParser):
    """Parser determinístico para extrato CSV de conta corrente do Santander."""

    _PADROES_SALARIO_DEFAULT: tuple[str, ...] = ("liquido de vencimento", "pagamento de salario")
    _PADROES_INTERNA_DEFAULT: tuple[str, ...] = ("transferencia programada",)
    _MAPA_FATURAS_DEFAULT: tuple[tuple[str, str], ...] = (
        ("pagamento cartao credito", "Santander Credito"),
        ("banco bradesco s a", "Bradesco Credito"),
        ("bradescard", "Bradesco Credito"),
    )

    def __init__(
        self,
        nome_conta: str = "Santander Conta",
        nome_titular: str = "",
        pessoas_cadastradas: Iterable[Pessoa] | None = None,
        padroes_salario: tuple[str, ...] | None = None,
        padroes_transferencia_interna: tuple[str, ...] | None = None,
        mapa_pagamento_fatura: tuple[tuple[str, str], ...] | None = None,
        classificador: ClassificadorCategoria | None = None,
    ) -> None:
        self._nome_conta = nome_conta
        self._nome_titular_norm = normalizar_texto_chave(nome_titular) if nome_titular else ""
        self._pessoas_cadastradas = pessoas_cadastradas
        self._padroes_salario = padroes_salario or self._PADROES_SALARIO_DEFAULT
        self._padroes_interna = (
            padroes_transferencia_interna or self._PADROES_INTERNA_DEFAULT
        )
        self._mapa_faturas = mapa_pagamento_fatura or self._MAPA_FATURAS_DEFAULT
        self._classificador = classificador or ClassificadorCategoria()

    def pode_processar(self, arquivo: Path, texto: str = "") -> bool:
        return arquivo.suffix.lower() == ".csv"

    def parse_arquivo(self, arquivo: Path, texto_pre_extraido: str = "") -> list[LancamentoTransacao]:
        return self.parse_csv(arquivo)

    def parse_csv(self, csv_path: Path) -> list[LancamentoTransacao]:
        try:
            conteudo = csv_path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            conteudo = csv_path.read_text(encoding="latin-1")
        return self.parse_texto(MascaradorDadosSensiveis.mascarar(conteudo))

    def _identificar_pagamento_fatura(self, desc_norm: str, det_norm: str) -> str | None:
        combinado = f"{desc_norm} {det_norm}"
        for padrao, destino in self._mapa_faturas:
            if padrao in combinado:
                return destino
        return None

    def parse_texto(self, texto: str) -> list[LancamentoTransacao]:
        linhas = texto.splitlines()
        idx_cabecalho = -1
        for i, ln in enumerate(linhas):
            if ln.strip().lower().startswith("data;descri"):
                idx_cabecalho = i
                break
        if idx_cabecalho == -1:
            raise ValueError(
                "Cabeçalho 'Data;Descrição;Detalhe;Valor;Saldo' não encontrado no CSV Santander."
            )

        leitor = csv.reader(io.StringIO("\n".join(linhas[idx_cabecalho + 1 :])), delimiter=";")
        lancamentos: list[LancamentoTransacao] = []

        for row in leitor:
            if len(row) < 4:
                continue
            data_s, desc_bruta, detalhe_bruto, valor_bruto = (
                row[0].strip(),
                row[1].strip(),
                row[2].strip(),
                row[3].strip(),
            )
            if not re.match(r"^\d{2}/\d{2}/\d{4}$", data_s):
                continue

            d_s, m_s, a_s = data_s.split("/")
            data_op = date(int(a_s), int(m_s), int(d_s))
            ano_ciclo, mes_ciclo = competencia_conta_corrente(data_op)
            mes_comp = formatar_mes_competencia(ano_ciclo, mes_ciclo)
            mes_comp_fatura = formatar_mes_competencia(data_op.year, data_op.month)

            negativo = valor_bruto.startswith("-")
            valor_abs = para_decimal(valor_bruto.lstrip("-").strip())
            if valor_abs is None or valor_abs <= Decimal("0.00"):
                continue

            desc_norm = normalizar_texto_chave(desc_bruta)
            det_norm = normalizar_texto_chave(detalhe_bruto)

            if "remuneracao aplicacao automatica" in desc_norm and valor_abs < Decimal("1.00"):
                continue

            descricao_completa = (
                f"{desc_bruta} {detalhe_bruto}".strip() if detalhe_bruto else desc_bruta
            )

            # 1. Salário / Proventos
            if any(p in desc_norm for p in self._padroes_salario):
                lancamentos.append(
                    LancamentoTransacao(
                        descricao="Salário (Líquido de vencimento)",
                        valor=valor_abs,
                        data_compra=data_op,
                        mes_competencia=mes_comp,
                        tipo=TipoTransacao.ENTRADA,
                        categoria="",
                        conta_ou_cartao=self._nome_conta,
                        recorrencia=Recorrencia.FIXO,
                    )
                )
                continue

            # 2. Transferências próprias / reserva
            if (
                self._nome_titular_norm and self._nome_titular_norm in det_norm
            ) or any(p in desc_norm for p in self._padroes_interna):
                lancamentos.append(
                    LancamentoTransacao(
                        descricao=descricao_completa,
                        valor=valor_abs,
                        data_compra=data_op,
                        mes_competencia=mes_comp,
                        tipo=TipoTransacao.MOVIMENTACAO_INTERNA,
                        categoria="",
                        conta_ou_cartao=self._nome_conta,
                        eh_entrada_na_conta=not negativo,
                    )
                )
                continue

            # 3. Pagamentos de fatura de cartão de crédito
            cartao_destino = self._identificar_pagamento_fatura(desc_norm, det_norm)
            if cartao_destino:
                lancamentos.append(
                    LancamentoTransacao(
                        descricao=descricao_completa,
                        valor=valor_abs,
                        data_compra=data_op,
                        mes_competencia=mes_comp_fatura,
                        tipo=TipoTransacao.PAGAR_FATURA,
                        categoria="",
                        conta_ou_cartao=self._nome_conta,
                        conta_destino=cartao_destino,
                    )
                )
                continue

            # 4. Entradas / Reembolsos via Pix
            if not negativo:
                pessoa_reemb = identificar_pessoa_reembolso(
                    detalhe_bruto, pessoas_cadastradas=self._pessoas_cadastradas
                )
                if pessoa_reemb:
                    lancamentos.append(
                        LancamentoTransacao(
                            descricao=descricao_completa,
                            valor=valor_abs,
                            data_compra=data_op,
                            mes_competencia=mes_comp,
                            tipo=TipoTransacao.REEMBOLSO,
                            categoria=CATEGORIA_EMPRESTIMO,
                            conta_ou_cartao=self._nome_conta,
                            pessoa=pessoa_reemb,
                        )
                    )
                else:
                    lancamentos.append(
                        LancamentoTransacao(
                            descricao=descricao_completa,
                            valor=valor_abs,
                            data_compra=data_op,
                            mes_competencia=mes_comp,
                            tipo=TipoTransacao.ENTRADA,
                            categoria="",
                            conta_ou_cartao=self._nome_conta,
                        )
                    )
                continue

            # 5. Saídas (Pix enviado, Débito automático)
            categoria, incerto = self._classificador.classificar_descricao(descricao_completa)
            lancamentos.append(
                LancamentoTransacao.criar_saida_classificada(
                    descricao=descricao_completa,
                    valor=valor_abs,
                    data_compra=data_op,
                    mes_competencia=mes_comp,
                    conta_ou_cartao=self._nome_conta,
                    categoria=categoria,
                    incerto=incerto,
                )
            )

        return lancamentos
