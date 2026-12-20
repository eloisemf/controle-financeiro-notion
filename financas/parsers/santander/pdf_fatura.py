"""Parser determinístico para fatura fechada em PDF do cartão Santander."""

from __future__ import annotations

import calendar
from dataclasses import replace
from datetime import date
from decimal import Decimal
import logging
from pathlib import Path
import re

from financas.domain.billing import CalculadoraFatura, adicionar_meses, formatar_mes_competencia
from financas.domain.classification import ClassificadorCategoria
from financas.domain.models import (
    DEFAULT_CARTOES,
    CartaoConfig,
    LancamentoTransacao,
    para_decimal,
)
from financas.parsers.base import BasePdfParser
from financas.parsers.santander._common import obter_cartao_config

logger = logging.getLogger(__name__)


class SantanderCartoesPdfParser(BasePdfParser):
    """Parser determinístico para fatura fechada em PDF do cartão Santander."""

    _RE_FILENAME_VENC = re.compile(r"fatura_(\d{2})(\d{4})", re.IGNORECASE)
    _RE_TEXTO_VENC = re.compile(r"vencimento\s*:?\s*(\d{2})/(\d{2})/(\d{4})", re.IGNORECASE)
    _RE_LINHA_LANCAMENTO = re.compile(
        r"^(?:[1-9]\s+)?(\d{2})/(\d{2})\s+(.+?)(?:\s+(\d{2})/(\d{2}))?\s+(-?[\d\.]+,\d{2})(?:\s+[\d\.,\-]+)?$"
    )
    _RE_SALDO_ANTERIOR = re.compile(r"^saldo\s+anterior\s+(-?[\d\.]+,\d{2})", re.IGNORECASE)
    _RE_TOTAL_PAGAMENTOS = re.compile(r"^\(-\)\s*total\s+de\s+pagamentos\s+(-?[\d\.]+,\d{2})", re.IGNORECASE)
    _RE_SALDO_FATURA = re.compile(r"^\(=\)\s*saldo\s+desta\s+fatura\s+(-?[\d\.]+,\d{2})", re.IGNORECASE)

    def __init__(
        self,
        nome_cartao: str = "Santander Credito",
        calculadora: CalculadoraFatura | None = None,
        cartoes: dict[str, CartaoConfig] | None = None,
        classificador: ClassificadorCategoria | None = None,
    ) -> None:
        self._nome_cartao = nome_cartao
        self._calc = calculadora or CalculadoraFatura()
        self._cartoes = cartoes if cartoes is not None else DEFAULT_CARTOES
        self._classificador = classificador or ClassificadorCategoria()

    def pode_processar(self, arquivo: Path, texto: str = "") -> bool:
        if arquivo.suffix.lower() != ".pdf":
            return False
        t = texto.lower()
        return (
            "esfera.com.vc" in t
            or "santander.com.br" in t
            or "detalhamento da fatura" in t
        )

    def parse_arquivo(self, arquivo: Path, texto_pre_extraido: str = "") -> list[LancamentoTransacao]:
        texto = texto_pre_extraido or self.extrair_texto_mascarado(arquivo)
        return self.parse_texto(texto, nome_arquivo=arquivo.name)

    def parse_pdf(
        self, pdf_path: Path, ano_referencia: int | None = None
    ) -> list[LancamentoTransacao]:
        texto = self.extrair_texto_mascarado(pdf_path)
        return self.parse_texto(texto, nome_arquivo=pdf_path.name, ano_referencia=ano_referencia)

    def _inferir_competencia(
        self, texto: str, nome_arquivo: str = "", ano_referencia: int | None = None
    ) -> tuple[int, int]:
        cartao = obter_cartao_config(self._cartoes, self._nome_cartao)
        hoje = date.today()
        ano_ref = ano_referencia if ano_referencia is not None else hoje.year
        mes_arq: int | None = None

        m_arq = self._RE_FILENAME_VENC.search(nome_arquivo)
        if m_arq:
            mes_arq, ano_ref = int(m_arq.group(1)), int(m_arq.group(2))

        m_txt = self._RE_TEXTO_VENC.search(texto)
        if m_txt:
            mes_arq, ano_ref = int(m_txt.group(2)), int(m_txt.group(3))

        secao = ""
        meses_despesas: list[int] = []
        for ln in texto.splitlines():
            limpa = ln.strip()
            lower = limpa.lower()
            if lower.startswith("despesas"):
                secao = "despesas"
                continue
            if lower.startswith("resumo da fatura"):
                break
            if secao == "despesas":
                m_ln = self._RE_LINHA_LANCAMENTO.match(limpa)
                if m_ln:
                    meses_despesas.append(int(m_ln.group(2)))
        if meses_despesas:
            mes_fech = meses_despesas[-1]
            ano_fech = ano_ref - 1 if (mes_arq == 1 and mes_fech == 12) else ano_ref
            return (ano_fech, mes_fech)

        if mes_arq is not None:
            return self._calc.competencia_por_vencimento(cartao, ano_ref, mes_arq)
        return (ano_ref, hoje.month)

    def parse_texto(
        self, texto: str, nome_arquivo: str = "", ano_referencia: int | None = None
    ) -> list[LancamentoTransacao]:
        ano_comp, mes_comp = self._inferir_competencia(
            texto, nome_arquivo=nome_arquivo, ano_referencia=ano_referencia
        )
        mes_competencia_str = formatar_mes_competencia(ano_comp, mes_comp)

        lancamentos: list[LancamentoTransacao] = []
        secao = ""

        for ln in texto.splitlines():
            limpa = ln.strip()
            if not limpa:
                continue
            lower = limpa.lower()

            if lower.startswith("pagamento e demais"):
                secao = "creditos"
                continue
            if lower.startswith("parcelamentos"):
                secao = "parcelamentos"
                continue
            if lower.startswith("despesas"):
                secao = "despesas"
                continue
            if lower.startswith("resumo da fatura") or lower.startswith("saldo total consolidado"):
                break
            if lower.startswith("valor total") or lower.startswith("compra data"):
                continue

            if secao not in ("parcelamentos", "despesas"):
                continue

            m = self._RE_LINHA_LANCAMENTO.match(limpa)
            if not m:
                continue

            dia_s, mes_s, desc_bruta, parc_at_s, parc_tot_s, valor_s = m.groups()
            if valor_s.startswith("-"):
                continue
            valor = para_decimal(valor_s)
            if valor is None or valor <= Decimal("0.00"):
                continue

            dia_c, mes_c = int(dia_s), int(mes_s)
            p_atual = int(parc_at_s) if parc_at_s else None
            p_total = int(parc_tot_s) if parc_tot_s else None

            if p_atual and p_atual > 1:
                ano_orig, _ = adicionar_meses(ano_comp, mes_comp, -(p_atual - 1))
                ano_c = ano_orig
            else:
                ano_c = ano_comp - 1 if mes_c > mes_comp else ano_comp

            data_compra = date(ano_c, mes_c, dia_c)
            desc_limpa = re.sub(r"\s+", " ", desc_bruta).strip()
            cat, incerto = self._classificador.classificar_descricao(desc_limpa)

            lancamentos.append(
                LancamentoTransacao.criar_saida_classificada(
                    descricao=desc_limpa,
                    valor=valor,
                    data_compra=data_compra,
                    mes_competencia=mes_competencia_str,
                    conta_ou_cartao=self._nome_cartao,
                    categoria=cat,
                    incerto=incerto,
                    parcela_atual=p_atual,
                    total_parcelas=p_total,
                )
            )

        saldo_ant, tot_pag, saldo_fat = self._extrair_resumo_fatura(texto)
        return self._separar_ciclo_atual_se_consolidada(
            lancamentos, ano_comp, mes_comp, saldo_ant, tot_pag, saldo_fat
        )

    @classmethod
    def _extrair_resumo_fatura(
        cls, texto: str
    ) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
        """Extrai `(saldo_anterior, total_pagamentos, saldo_desta_fatura)` do Resumo da Fatura."""
        em_resumo = False
        saldo_ant: Decimal | None = None
        tot_pag: Decimal | None = None
        saldo_fat: Decimal | None = None

        for ln in texto.splitlines():
            limpa = ln.strip()
            if not limpa:
                continue
            if limpa.lower().startswith("resumo da fatura"):
                em_resumo = True
                continue
            if not em_resumo:
                continue

            if m_ant := cls._RE_SALDO_ANTERIOR.match(limpa):
                saldo_ant = para_decimal(m_ant.group(1))
            elif m_pag := cls._RE_TOTAL_PAGAMENTOS.match(limpa):
                tot_pag = para_decimal(m_pag.group(1))
            elif m_fat := cls._RE_SALDO_FATURA.match(limpa):
                saldo_fat = para_decimal(m_fat.group(1))

        return saldo_ant, tot_pag, saldo_fat

    def _separar_ciclo_atual_se_consolidada(
        self,
        itens: list[LancamentoTransacao],
        ano_comp: int,
        mes_comp: int,
        saldo_anterior: Decimal | None,
        total_pagamentos: Decimal | None,
        saldo_desta_fatura: Decimal | None,
    ) -> list[LancamentoTransacao]:
        """Separa PDFs consolidados de 2 ciclos mantendo o ciclo atual e parcelas futuras em aberto."""
        if (
            saldo_anterior is None
            or total_pagamentos is None
            or saldo_desta_fatura is None
        ):
            return itens

        excesso_pagamentos = total_pagamentos - saldo_anterior
        if excesso_pagamentos <= Decimal("0.00") or saldo_desta_fatura <= Decimal("0.00"):
            return itens

        cartao = obter_cartao_config(self._cartoes, self._nome_cartao)
        ano_ant, mes_ant = adicionar_meses(ano_comp, mes_comp, -1)
        data_fech_ant = self._calc.data_fechamento(cartao, ano_ant, mes_ant)
        tolerancia = Decimal("0.05")

        for inclusivo in (True, False):
            anterior: list[LancamentoTransacao] = []
            atual: list[LancamentoTransacao] = []

            for it in itens:
                if it.eh_parcelado:
                    ano_orig, mes_orig = self._calc.competencia_fatura(cartao, it.data_compra)
                    ano_p, mes_p = adicionar_meses(ano_orig, mes_orig, (it.parcela_atual or 1) - 1)
                    vai_anterior = (ano_p, mes_p) < (ano_comp, mes_comp)
                else:
                    vai_anterior = (
                        it.data_compra <= data_fech_ant
                        if inclusivo
                        else it.data_compra < data_fech_ant
                    )
                if vai_anterior:
                    anterior.append(it)
                else:
                    atual.append(it)

            if not anterior or not atual:
                continue

            soma_ant = sum((it.valor for it in anterior), Decimal("0.00"))
            soma_atual = sum((it.valor for it in atual), Decimal("0.00"))
            if (
                abs(soma_ant - excesso_pagamentos) <= tolerancia
                and abs(soma_atual - saldo_desta_fatura) <= tolerancia
            ):
                ano_prox, mes_prox = adicionar_meses(ano_comp, mes_comp, 1)
                mes_prox_label = formatar_mes_competencia(ano_prox, mes_prox)
                ultimo_dia_prox = calendar.monthrange(ano_prox, mes_prox)[1]

                futuros_carregados: list[LancamentoTransacao] = []
                for it in anterior:
                    if it.eh_parcelado and it.parcela_atual and it.total_parcelas and it.parcela_atual < it.total_parcelas:
                        futuros_carregados.append(
                            replace(
                                it,
                                parcela_atual=it.parcela_atual + 1,
                                data_compra=date(
                                    ano_prox,
                                    mes_prox,
                                    min(it.data_compra.day, ultimo_dia_prox),
                                ),
                                mes_competencia=mes_prox_label,
                            )
                        )

                logger.info(
                    "Fatura consolidada de 2 ciclos detectada (%d itens pagos R$ %s, %d do ciclo atual R$ %s, %d parcelas futuras carregadas).",
                    len(anterior),
                    soma_ant,
                    len(atual),
                    soma_atual,
                    len(futuros_carregados),
                )
                return atual + futuros_carregados

        return itens
