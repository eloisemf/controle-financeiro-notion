"""Planejador puro de conciliação e idempotência para importação de faturas.

Sem I/O, sem dependências de Notion e sem ramificações `if not dry_run`:
recebe os lançamentos extraídos + um `ReconciliationSnapshot` e devolve um
`ReconciliationPlan` imutável que pode ser apenas exibido (`dry_run`) ou
aplicado pelo executor (`FaturaIngestionService`).
"""

from __future__ import annotations

import calendar
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from difflib import SequenceMatcher
import re

from financas.domain.billing import CalculadoraFatura, parse_mes_competencia
from financas.domain.classification import identificar_pessoa_reembolso
from financas.domain.models import (
    CATEGORIA_EMPRESTIMO,
    ChaveIdempotencia,
    ChaveParcialTransacao,
    GastoFixo,
    LancamentoTransacao,
    Pessoa,
    Recorrencia,
    RegraCompraTerceiro,
    StatusTransacao,
    UsoDinheiro,
    VinculoGastoFixo,
    formatar_brl,
)


@dataclass(frozen=True)
class AcaoConciliarPrevisto:
    transacao_page_id: str
    valor_real: Decimal
    data_real: date
    valor_a_receber: Decimal | None
    pessoa: str | None
    resumo: str


@dataclass(frozen=True)
class AcaoVincularGastoFixo:
    transacao_page_id: str
    item: LancamentoTransacao
    resumo: str


@dataclass(frozen=True)
class AcaoAtualizarTerceiro:
    transacao_page_id: str
    pessoa: str
    valor_a_receber: Decimal
    categoria: str
    uso_dinheiro: str | None
    mes_competencia: str | None
    resumo: str
    contar_como_religado: bool = False


@dataclass(frozen=True)
class AcaoPreencherNomeFatura:
    transacao_page_id: str
    nome_fatura: str
    resumo: str


@dataclass(frozen=True)
class AcaoVincularMes:
    transacao_page_id: str
    mes_competencia: str
    resumo: str


@dataclass(frozen=True)
class AcaoCriarLancamento:
    item: LancamentoTransacao
    resumo: str


@dataclass(frozen=True)
class AcaoIgnorar:
    resumo: str


AcaoReconciliacao = (
    AcaoConciliarPrevisto
    | AcaoVincularGastoFixo
    | AcaoAtualizarTerceiro
    | AcaoPreencherNomeFatura
    | AcaoVincularMes
    | AcaoCriarLancamento
    | AcaoIgnorar
)


@dataclass(frozen=True)
class ReconciliationSnapshot:
    """Fotografia somente-leitura do estado existente no ledger antes da conciliação."""

    gastos_fixos_ativos: tuple[GastoFixo, ...] = ()
    chaves_por_mes: dict[str, dict[ChaveIdempotencia, str]] = field(default_factory=dict)
    vinculos_fixos_por_mes: dict[str, dict[str, VinculoGastoFixo]] = field(default_factory=dict)
    orfas: dict[ChaveParcialTransacao, str] = field(default_factory=dict)
    parceladas_existentes: dict[ChaveParcialTransacao, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ReconciliationPlan:
    """Plano imutável de ações produzido pelo `ReconciliationPlanner`."""

    extraidos_da_fatura: int
    parcelas_futuras_projetadas: int
    meses_necessarios: tuple[tuple[int, int], ...]
    acoes: tuple[AcaoReconciliacao, ...]
    alertas_variacao_fixos: tuple[str, ...]

    def resumir_buckets(self) -> tuple[list[str], list[str], list[str], list[str]]:
        """Retorna `(gravados, conciliados, religados, ignorados)` derivados das ações."""
        gravados: list[str] = []
        conciliados: list[str] = []
        religados: list[str] = []
        ignorados: list[str] = []
        for acao in self.acoes:
            if isinstance(acao, AcaoCriarLancamento):
                gravados.append(acao.resumo)
            elif isinstance(
                acao, (AcaoConciliarPrevisto, AcaoVincularGastoFixo, AcaoPreencherNomeFatura)
            ):
                conciliados.append(acao.resumo)
            elif isinstance(acao, AcaoVincularMes):
                religados.append(acao.resumo)
            elif isinstance(acao, AcaoAtualizarTerceiro):
                if acao.contar_como_religado:
                    religados.append(acao.resumo)
                else:
                    ignorados.append(acao.resumo)
            elif isinstance(acao, AcaoIgnorar):
                ignorados.append(acao.resumo)
        return gravados, conciliados, religados, ignorados


class ReconciliationPlanner:
    """Motor puro de conciliação: heurísticas de matching, parcelas e idempotência."""

    def __init__(
        self,
        *,
        calculadora: CalculadoraFatura | None = None,
        regras_terceiros: tuple[RegraCompraTerceiro, ...] = (),
        competencia_minima: tuple[int, int] | None = None,
        pessoas_cadastradas: Iterable[Pessoa] = (),
    ) -> None:
        self._calc = calculadora or CalculadoraFatura()
        self._regras_terceiros = regras_terceiros
        self._competencia_minima = competencia_minima
        self._pessoas = list(pessoas_cadastradas)

    @staticmethod
    def identificar_gasto_fixo(
        descricao_fatura: str, gastos_ativos: Iterable[GastoFixo]
    ) -> GastoFixo | None:
        for fixo in gastos_ativos:
            if fixo.corresponde_a_descricao(descricao_fatura):
                return fixo
        return None

    def identificar_compra_terceiro(
        self, descricao: str, conta_ou_cartao: str
    ) -> RegraCompraTerceiro | None:
        for regra in self._regras_terceiros:
            if regra.corresponde(descricao, conta_ou_cartao):
                return regra
        return None

    def _enriquecer_metadados_terceiro(
        self, item: LancamentoTransacao, pessoas: list[Pessoa]
    ) -> LancamentoTransacao:
        regra_terc = self.identificar_compra_terceiro(item.descricao, item.conta_ou_cartao)
        if regra_terc:
            return replace(
                item,
                pessoa=regra_terc.pessoa,
                valor_a_receber=regra_terc.valor_a_receber,
                categoria=regra_terc.categoria,
                uso_dinheiro=regra_terc.uso_dinheiro,
            )
        if not item.pessoa and pessoas:
            pessoa_match = identificar_pessoa_reembolso(item.descricao, pessoas)
            if pessoa_match:
                return replace(
                    item,
                    pessoa=pessoa_match,
                    valor_a_receber=item.valor,
                    categoria=CATEGORIA_EMPRESTIMO,
                    uso_dinheiro=item.uso_dinheiro or UsoDinheiro.EMPRESTIMO.value,
                )
        elif item.pessoa:
            return replace(
                item,
                categoria=CATEGORIA_EMPRESTIMO,
                uso_dinheiro=item.uso_dinheiro or UsoDinheiro.EMPRESTIMO.value,
            )
        return item

    def expandir_com_parcelas_futuras(
        self,
        lancamentos_base: list[LancamentoTransacao],
        pessoas_override: Iterable[Pessoa] | None = None,
    ) -> tuple[list[LancamentoTransacao], int]:
        pessoas = list(pessoas_override) if pessoas_override is not None else self._pessoas
        todos: list[LancamentoTransacao] = []
        total_projetadas = 0
        for item in lancamentos_base:
            if item.eh_parcelado:
                item = replace(
                    item,
                    data_compra=self._calc.data_parcela_na_competencia(
                        item.data_compra, item.mes_competencia
                    ),
                )
            item = self._enriquecer_metadados_terceiro(item, pessoas)
            todos.append(item)
            futuras = self._calc.projetar_parcelas_futuras(item)
            todos.extend(futuras)
            total_projetadas += len(futuras)
        return todos, total_projetadas

    @staticmethod
    def contas_equivalentes(conta_a: str, conta_b: str) -> bool:
        if conta_a == conta_b:
            return True
        return conta_a.replace("santander", "santader") == conta_b.replace("santander", "santader")

    @classmethod
    def buscar_chave_telegram_manual(
        cls,
        chave: ChaveIdempotencia,
        chaves_mes: dict[ChaveIdempotencia, str],
        tolerancia_dias: int = 2,
    ) -> ChaveIdempotencia | None:
        try:
            data_alvo = date.fromisoformat(chave.data_iso)
        except ValueError:
            return None

        sufixo_parcela_match = re.search(r"- parc \d{2}/\d{2}$", chave.descricao_norm)
        sufixo_parcela = sufixo_parcela_match.group(0) if sufixo_parcela_match else None

        melhor: ChaveIdempotencia | None = None
        menor_diff: int | None = None
        for k in chaves_mes:
            eh_match_parcela = (
                sufixo_parcela is not None and k.descricao_norm.endswith(sufixo_parcela)
            )
            descricao_compativel = k.descricao_norm == "" or eh_match_parcela
            if (
                descricao_compativel
                and k.centavos == chave.centavos
                and k.mes_competencia == chave.mes_competencia
                and cls.contas_equivalentes(k.conta_norm, chave.conta_norm)
            ):
                try:
                    data_k = date.fromisoformat(k.data_iso)
                except ValueError:
                    continue
                diff = abs((data_k - data_alvo).days)
                diff_efetivo = diff
                limite = tolerancia_dias
                if eh_match_parcela and data_k.year == data_alvo.year and data_k.month == data_alvo.month:
                    dias_no_mes = calendar.monthrange(data_alvo.year, data_alvo.month)[1]
                    diff_efetivo = min(diff, dias_no_mes - diff)
                    limite = tolerancia_dias + 2
                if diff_efetivo <= limite and (menor_diff is None or diff_efetivo < menor_diff):
                    melhor = k
                    menor_diff = diff_efetivo
        return melhor

    @classmethod
    def buscar_chave_ocr_equivalente(
        cls,
        chave: ChaveIdempotencia,
        chaves_mes: dict[ChaveIdempotencia, str],
        tolerancia_dias: int = 1,
    ) -> ChaveIdempotencia | None:
        re_parc = re.compile(r"\s*-\s*parc\s+(\d{2}/\d{2})$")
        m_alvo = re_parc.search(chave.descricao_norm)
        parc_alvo = m_alvo.group(1) if m_alvo else None
        base_alvo = re_parc.sub("", chave.descricao_norm)
        desc_alvo = re.sub(r"[^a-z0-9]", "", base_alvo).replace("0", "o")
        if len(desc_alvo) < 4:
            return None

        try:
            data_alvo = date.fromisoformat(chave.data_iso)
        except ValueError:
            return None

        for k in chaves_mes:
            if (
                not k.descricao_norm
                or k.mes_competencia != chave.mes_competencia
                or not cls.contas_equivalentes(k.conta_norm, chave.conta_norm)
            ):
                continue

            m_k = re_parc.search(k.descricao_norm)
            parc_k = m_k.group(1) if m_k else None
            if parc_alvo != parc_k:
                continue

            tol_centavos = 5 if parc_alvo is not None else 0
            if abs(k.centavos - chave.centavos) > tol_centavos:
                continue

            try:
                if abs((date.fromisoformat(k.data_iso) - data_alvo).days) > tolerancia_dias:
                    continue
            except ValueError:
                continue

            base_k = re_parc.sub("", k.descricao_norm)
            desc_k = re.sub(r"[^a-z0-9]", "", base_k).replace("0", "o")
            if len(desc_k) < 4:
                continue
            if desc_k.startswith(desc_alvo) or desc_alvo.startswith(desc_k):
                return k
            if len(desc_k) >= 7 and len(desc_alvo) >= 7 and desc_k[:7] == desc_alvo[:7]:
                return k
            if SequenceMatcher(None, desc_k, desc_alvo).ratio() >= 0.72:
                return k
        return None

    def _planejar_gasto_fixo(
        self,
        item: LancamentoTransacao,
        fixo_match: GastoFixo,
        ano: int,
        mes: int,
        chave_bruta: ChaveIdempotencia,
        chaves_mes: dict[ChaveIdempotencia, str],
        vinculos_mes: dict[str, VinculoGastoFixo],
        alertas: list[str],
    ) -> tuple[LancamentoTransacao, AcaoReconciliacao | None]:
        assert fixo_match.page_id is not None
        val_receber_fixo = fixo_match.valor_a_receber_para_competencia(ano, mes)
        resumo_fixo = (
            f"{item.mes_competencia} | {item.data_compra.strftime('%d/%m')} | "
            f"{fixo_match.nome} ('{item.descricao}') — {formatar_brl(item.valor)}"
        )

        if fixo_match.page_id in vinculos_mes:
            transacao_id, status_atual, data_iso = vinculos_mes[fixo_match.page_id]
            if status_atual == StatusTransacao.PREVISTO.value:
                vinculos_mes[fixo_match.page_id] = VinculoGastoFixo(
                    transacao_id,
                    StatusTransacao.REALIZADO.value,
                    item.data_compra.isoformat(),
                )
                valor_previsto = fixo_match.valor_lancamento_para_competencia(ano, mes)
                if valor_previsto and valor_previsto > Decimal("0.00"):
                    diferenca = item.valor - valor_previsto
                    variacao_pct = (diferenca / valor_previsto) * Decimal("100")
                    if diferenca >= Decimal("10.00") and variacao_pct >= Decimal("15"):
                        alertas.append(
                            f"{fixo_match.nome}: previsto R$ {valor_previsto:.2f} -> veio R$ {item.valor:.2f} (+{variacao_pct:.1f}%)"
                        )
                return item, AcaoConciliarPrevisto(
                    transacao_page_id=transacao_id,
                    valor_real=item.valor,
                    data_real=item.data_compra,
                    valor_a_receber=val_receber_fixo,
                    pessoa=fixo_match.pessoa,
                    resumo=resumo_fixo,
                )
            if data_iso == item.data_compra.isoformat():
                return item, AcaoIgnorar(resumo=resumo_fixo)

        item_enriquecido = replace(
            item,
            descricao=fixo_match.nome,
            categoria=fixo_match.categoria,
            recorrencia=Recorrencia.FIXO,
            status=StatusTransacao.REALIZADO,
            gasto_fixo_id=fixo_match.page_id,
            uso_dinheiro=fixo_match.uso_dinheiro or item.uso_dinheiro,
            pessoa=fixo_match.pessoa,
            valor_a_receber=val_receber_fixo,
        )

        if chave_bruta in chaves_mes:
            id_existente = chaves_mes.pop(chave_bruta)
            chaves_mes[item_enriquecido.chave_idempotencia] = id_existente
            vinculos_mes[fixo_match.page_id] = VinculoGastoFixo(
                id_existente,
                StatusTransacao.REALIZADO.value,
                item_enriquecido.data_compra.isoformat(),
            )
            return item_enriquecido, AcaoVincularGastoFixo(
                transacao_page_id=id_existente,
                item=item_enriquecido,
                resumo=resumo_fixo,
            )

        return item_enriquecido, None

    def _planejar_religar_ou_ignorar(
        self,
        item: LancamentoTransacao,
        chave: ChaveIdempotencia,
        chaves_mes: dict[ChaveIdempotencia, str],
        orfas: dict[ChaveParcialTransacao, str],
        parceladas_existentes: dict[ChaveParcialTransacao, str],
    ) -> AcaoReconciliacao | None:
        chave_parcial = chave.chave_parcial
        resumo_item = (
            f"{item.mes_competencia} | {item.data_compra.strftime('%d/%m')} | "
            f"{item.descricao_com_parcela} — {formatar_brl(item.valor)}"
        )

        if chave in chaves_mes:
            if (
                item.eh_parcelado
                and item.pessoa
                and item.valor_a_receber
                and chave_parcial in parceladas_existentes
            ):
                return AcaoAtualizarTerceiro(
                    transacao_page_id=parceladas_existentes[chave_parcial],
                    pessoa=item.pessoa,
                    valor_a_receber=item.valor_a_receber,
                    categoria=item.categoria,
                    uso_dinheiro=item.uso_dinheiro,
                    mes_competencia=None,
                    resumo=resumo_item,
                    contar_como_religado=False,
                )
            return AcaoIgnorar(resumo=resumo_item)

        chave_manual = self.buscar_chave_telegram_manual(chave, chaves_mes)
        if chave_manual is not None:
            page_id_manual = chaves_mes.pop(chave_manual)
            chaves_mes[chave] = page_id_manual
            return AcaoPreencherNomeFatura(
                transacao_page_id=page_id_manual,
                nome_fatura=item.descricao_com_parcela,
                resumo=resumo_item,
            )

        chave_ocr = self.buscar_chave_ocr_equivalente(chave, chaves_mes)
        if chave_ocr is not None:
            return AcaoIgnorar(resumo=resumo_item)

        if chave_parcial in orfas:
            page_id_orfa = orfas.pop(chave_parcial)
            chaves_mes[chave] = page_id_orfa
            return AcaoVincularMes(
                transacao_page_id=page_id_orfa,
                mes_competencia=item.mes_competencia,
                resumo=resumo_item,
            )

        if item.eh_parcelado and chave_parcial in parceladas_existentes:
            page_id_parc = parceladas_existentes.pop(chave_parcial)
            chaves_mes[chave] = page_id_parc
            if item.pessoa and item.valor_a_receber:
                return AcaoAtualizarTerceiro(
                    transacao_page_id=page_id_parc,
                    pessoa=item.pessoa,
                    valor_a_receber=item.valor_a_receber,
                    categoria=item.categoria,
                    uso_dinheiro=item.uso_dinheiro,
                    mes_competencia=item.mes_competencia,
                    resumo=resumo_item,
                    contar_como_religado=True,
                )
            return AcaoVincularMes(
                transacao_page_id=page_id_parc,
                mes_competencia=item.mes_competencia,
                resumo=resumo_item,
            )

        return None

    def planejar(
        self,
        lancamentos_base: list[LancamentoTransacao],
        snapshot: ReconciliationSnapshot,
        *,
        itens_expandidos: tuple[list[LancamentoTransacao], int] | None = None,
    ) -> ReconciliationPlan:
        """Gera o plano imutável de ações sem tocar em nenhum repositório ou flag `dry_run`."""
        todos, total_projetadas = (
            itens_expandidos
            if itens_expandidos is not None
            else self.expandir_com_parcelas_futuras(lancamentos_base)
        )

        # Cópias locais para nunca mutar o snapshot recebido
        chaves_por_mes: dict[str, dict[ChaveIdempotencia, str]] = {
            m: dict(v) for m, v in snapshot.chaves_por_mes.items()
        }
        vinculos_fixos_por_mes: dict[str, dict[str, VinculoGastoFixo]] = {
            m: dict(v) for m, v in snapshot.vinculos_fixos_por_mes.items()
        }
        orfas = dict(snapshot.orfas)
        parceladas_existentes = dict(snapshot.parceladas_existentes)

        meses_necessarios: list[tuple[int, int]] = []
        meses_vistos: set[tuple[int, int]] = set()
        acoes: list[AcaoReconciliacao] = []
        alertas: list[str] = []
        seq_planejado = 0

        for item in todos:
            ano, mes = parse_mes_competencia(item.mes_competencia)
            if self._competencia_minima and (ano, mes) < self._competencia_minima:
                continue
            if (ano, mes) not in meses_vistos:
                meses_vistos.add((ano, mes))
                meses_necessarios.append((ano, mes))

            chaves_mes = chaves_por_mes.setdefault(item.mes_competencia, {})
            vinculos_mes = vinculos_fixos_por_mes.setdefault(item.mes_competencia, {})

            chave_bruta = item.chave_idempotencia
            fixo_match = self.identificar_gasto_fixo(item.descricao, snapshot.gastos_fixos_ativos)
            if fixo_match and fixo_match.page_id:
                item, acao_fixo = self._planejar_gasto_fixo(
                    item=item,
                    fixo_match=fixo_match,
                    ano=ano,
                    mes=mes,
                    chave_bruta=chave_bruta,
                    chaves_mes=chaves_mes,
                    vinculos_mes=vinculos_mes,
                    alertas=alertas,
                )
                if acao_fixo is not None:
                    acoes.append(acao_fixo)
                    continue

            chave = item.chave_idempotencia
            acao_existente = self._planejar_religar_ou_ignorar(
                item=item,
                chave=chave,
                chaves_mes=chaves_mes,
                orfas=orfas,
                parceladas_existentes=parceladas_existentes,
            )
            if acao_existente is not None:
                acoes.append(acao_existente)
                continue

            seq_planejado += 1
            id_planejado = f"planned-{seq_planejado}"
            chaves_mes[chave] = id_planejado
            if item.gasto_fixo_id:
                vinculos_mes[item.gasto_fixo_id] = VinculoGastoFixo(
                    id_planejado,
                    item.status.value,
                    item.data_compra.isoformat(),
                )
            cat_txt = f" ({item.categoria})" if item.categoria else ""
            resumo_criacao = (
                f"{item.mes_competencia} | {item.data_compra.strftime('%d/%m')} | "
                f"{item.descricao_com_parcela} — {formatar_brl(item.valor)}{cat_txt}"
            )
            acoes.append(AcaoCriarLancamento(item=item, resumo=resumo_criacao))

        return ReconciliationPlan(
            extraidos_da_fatura=len(lancamentos_base),
            parcelas_futuras_projetadas=total_projetadas,
            meses_necessarios=tuple(meses_necessarios),
            acoes=tuple(acoes),
            alertas_variacao_fixos=tuple(alertas),
        )
