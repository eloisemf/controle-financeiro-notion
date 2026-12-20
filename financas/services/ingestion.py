"""Serviço de ingestão idempotente de faturas usando `ReconciliationPlanner` (puro) + executor fino."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal
import json
import logging
from pathlib import Path
from typing import Iterable

from financas.config import AppConfig
from financas.domain.billing import CalculadoraFatura, parse_mes_competencia
from financas.domain.models import (
    CATEGORIA_EMPRESTIMO,
    ChaveIdempotencia,
    GastoFixo,
    LancamentoTransacao,
    Pessoa,
    RegraCompraTerceiro,
    UsoDinheiro,
    VinculoGastoFixo,
)
from financas.domain.reconciliation import (
    AcaoAtualizarTerceiro,
    AcaoConciliarPrevisto,
    AcaoCriarLancamento,
    AcaoPreencherNomeFatura,
    AcaoVincularGastoFixo,
    AcaoVincularMes,
    ReconciliationPlan,
    ReconciliationPlanner,
    ReconciliationSnapshot,
)
from financas.notion.client import NotionClient
from financas.notion.repositories import NotionRepositories
from financas.storage.protocols import LedgerStore

logger = logging.getLogger(__name__)

ARQUIVO_REGRAS_TERCEIROS = Path(__file__).resolve().parents[2] / "regras_terceiros.json"


def carregar_regras_terceiros(caminho: Path | str | None = None) -> tuple[RegraCompraTerceiro, ...]:
    """Carrega regras customizadas de compras de terceiros a partir de um JSON opcional."""
    alvo = Path(caminho) if caminho else ARQUIVO_REGRAS_TERCEIROS
    if not alvo.is_file():
        return ()
    try:
        conteudo = json.loads(alvo.read_text(encoding="utf-8"))
        if isinstance(conteudo, list):
            regras: list[RegraCompraTerceiro] = []
            for item in conteudo:
                regras.append(
                    RegraCompraTerceiro(
                        padrao_descricao=item["padrao_descricao"],
                        conta_ou_cartao=item.get("conta_ou_cartao", ""),
                        pessoa=item["pessoa"],
                        valor_a_receber=Decimal(str(item["valor_a_receber"])),
                        categoria=item.get("categoria", CATEGORIA_EMPRESTIMO),
                        uso_dinheiro=item.get("uso_dinheiro", UsoDinheiro.EMPRESTIMO.value),
                    )
                )
            return tuple(regras)
    except (OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
        logger.warning("Falha ao carregar regras de terceiros do arquivo JSON: %s", exc)
    return ()


@dataclass
class IngestionReport:
    """Relatório de execução da importação de uma fatura."""

    dry_run: bool = False
    extraidos_da_fatura: int = 0
    parcelas_futuras_projetadas: int = 0
    gravados: list[str] = field(default_factory=list)
    conciliados_previsto_para_realizado: list[str] = field(default_factory=list)
    religados_ao_mes: list[str] = field(default_factory=list)
    ignorados_por_idempotencia: list[str] = field(default_factory=list)
    alertas_variacao_fixos: list[str] = field(default_factory=list)

    @property
    def tem_alteracoes(self) -> bool:
        return bool(
            self.gravados
            or self.conciliados_previsto_para_realizado
            or self.religados_ao_mes
        )

    def formatar_resumo(self) -> str:
        sep = "=" * 68
        titulo = (
            "🧪 [DRY-RUN / SIMULAÇÃO] RESUMO DA IMPORTAÇÃO"
            if self.dry_run
            else "📥 RESUMO DA IMPORTAÇÃO"
        )
        verbo_criados = "Seriam criados" if self.dry_run else "Criados no Notion"
        verbo_conciliados = (
            "Seriam conciliados (Previsto -> Realizado / Manual)"
            if self.dry_run
            else "Conciliados (Previsto -> Realizado / Manual)"
        )
        verbo_religados = (
            "Órfãos que seriam religados ao mês"
            if self.dry_run
            else "Órfãos religados ao mês"
        )

        linhas = [
            sep,
            titulo,
            sep,
            f"• Extraídos da fatura       : {self.extraidos_da_fatura}",
            f"• Parcelas futuras geradas  : {self.parcelas_futuras_projetadas}",
        ]

        secoes: list[tuple[str, list[str]]] = [
            (f"✅ {verbo_criados} ({len(self.gravados)}):", self.gravados),
            (
                f"🔄 {verbo_conciliados} ({len(self.conciliados_previsto_para_realizado)}):",
                self.conciliados_previsto_para_realizado,
            ),
            (f"🔗 {verbo_religados} ({len(self.religados_ao_mes)}):", self.religados_ao_mes),
            (
                f"⏭️  Ignorados (já existiam) ({len(self.ignorados_por_idempotencia)}):",
                self.ignorados_por_idempotencia,
            ),
            (
                f"⚠️  Alertas de variação >15% em fixos ({len(self.alertas_variacao_fixos)}):",
                self.alertas_variacao_fixos,
            ),
        ]
        for cabecalho, itens in secoes:
            if not itens:
                continue
            linhas.append("")
            linhas.append(cabecalho)
            for item in itens:
                linhas.append(f"   • {item}")

        if not any(itens for _, itens in secoes):
            linhas.append("")
            linhas.append("ℹ️ Nenhum lançamento encontrado para processar.")

        linhas.append(sep)
        return "\n".join(linhas)


class FaturaIngestionService:
    """Lê o estado do ledger, delega a decisão ao `ReconciliationPlanner` e aplica o plano."""

    def __init__(
        self,
        client: NotionClient | None,
        config: AppConfig,
        calculadora: CalculadoraFatura | None = None,
        regras_terceiros: tuple[RegraCompraTerceiro, ...] | None = None,
        competencia_minima: tuple[int, int] | None = None,
        repos: LedgerStore | None = None,
        pessoas_cadastradas: Iterable[Pessoa] | None = None,
    ) -> None:
        self._calc = calculadora or CalculadoraFatura()
        self._regras_terceiros = (
            regras_terceiros if regras_terceiros is not None else carregar_regras_terceiros()
        )
        self._competencia_minima = competencia_minima
        if repos is None:
            if client is None:
                raise ValueError("Informe `client` ou `repos` ao instanciar FaturaIngestionService.")
            repos = NotionRepositories.from_client(client, config)
        self._repos: LedgerStore = repos
        self._pessoas_override = list(pessoas_cadastradas) if pessoas_cadastradas is not None else None
        self._pessoas_cache: list[Pessoa] | None = None
        self._planner = ReconciliationPlanner(
            calculadora=self._calc,
            regras_terceiros=self._regras_terceiros,
            competencia_minima=self._competencia_minima,
        )

    @property
    def _pessoas_cadastradas(self) -> list[Pessoa]:
        if self._pessoas_override is not None:
            return self._pessoas_override
        if self._pessoas_cache is None:
            if self._repos.pessoas is not None:
                try:
                    self._pessoas_cache = self._repos.pessoas.listar_todas()
                except Exception as exc:
                    logger.error("Não foi possível listar pessoas do Notion: %s", exc, exc_info=True)
                    self._pessoas_cache = []
            else:
                self._pessoas_cache = []
        return self._pessoas_cache

    @staticmethod
    def identificar_gasto_fixo(
        descricao_fatura: str, gastos_ativos: list[GastoFixo]
    ) -> GastoFixo | None:
        return ReconciliationPlanner.identificar_gasto_fixo(descricao_fatura, gastos_ativos)

    def identificar_compra_terceiro(
        self, descricao: str, conta_ou_cartao: str
    ) -> RegraCompraTerceiro | None:
        return self._planner.identificar_compra_terceiro(descricao, conta_ou_cartao)

    def expandir_com_parcelas_futuras(
        self, lancamentos_base: list[LancamentoTransacao]
    ) -> tuple[list[LancamentoTransacao], int]:
        return self._planner.expandir_com_parcelas_futuras(
            lancamentos_base, pessoas_override=self._pessoas_cadastradas
        )

    @staticmethod
    def _contas_equivalentes(conta_a: str, conta_b: str) -> bool:
        return ReconciliationPlanner.contas_equivalentes(conta_a, conta_b)

    @classmethod
    def _buscar_chave_telegram_manual(
        cls,
        chave: ChaveIdempotencia,
        chaves_mes: dict[ChaveIdempotencia, str],
        tolerancia_dias: int = 2,
    ) -> ChaveIdempotencia | None:
        return ReconciliationPlanner.buscar_chave_telegram_manual(
            chave, chaves_mes, tolerancia_dias=tolerancia_dias
        )

    @classmethod
    def _buscar_chave_ocr_equivalente(
        cls,
        chave: ChaveIdempotencia,
        chaves_mes: dict[ChaveIdempotencia, str],
        tolerancia_dias: int = 1,
    ) -> ChaveIdempotencia | None:
        return ReconciliationPlanner.buscar_chave_ocr_equivalente(
            chave, chaves_mes, tolerancia_dias=tolerancia_dias
        )

    def _tentar_conciliar_gasto_fixo(
        self,
        item: LancamentoTransacao,
        fixo_match: GastoFixo,
        ano: int,
        mes: int,
        chave_bruta: ChaveIdempotencia,
        chaves_mes: dict[ChaveIdempotencia, str],
        vinculos_mes: dict[str, VinculoGastoFixo],
        relatorio: IngestionReport,
        dry_run: bool,
    ) -> tuple[LancamentoTransacao, bool]:
        """Mantido para compatibilidade com testes legados; delega ao `ReconciliationPlanner`."""
        alertas: list[str] = []
        item_res, acao = self._planner._planejar_gasto_fixo(
            item=item,
            fixo_match=fixo_match,
            ano=ano,
            mes=mes,
            chave_bruta=chave_bruta,
            chaves_mes=chaves_mes,
            vinculos_mes=vinculos_mes,
            alertas=alertas,
        )
        relatorio.alertas_variacao_fixos.extend(alertas)
        if acao is None:
            return item_res, False
        if not dry_run:
            self._aplicar_acao(acao)
        if isinstance(acao, (AcaoConciliarPrevisto, AcaoVincularGastoFixo)):
            relatorio.conciliados_previsto_para_realizado.append(acao.resumo)
        else:
            relatorio.ignorados_por_idempotencia.append(acao.resumo)
        return item_res, True

    def _carregar_snapshot(
        self, todos: list[LancamentoTransacao]
    ) -> ReconciliationSnapshot:
        gastos_fixos_ativos = tuple(self._repos.gastos_fixos.listar_ativos())
        orfas = dict(self._repos.transacoes.buscar_orfas_sem_mes())
        parceladas_existentes = dict(
            self._repos.transacoes.buscar_parceladas_por_chave_parcial()
        )
        chaves_por_mes: dict[str, dict[ChaveIdempotencia, str]] = {}
        vinculos_fixos_por_mes: dict[str, dict[str, VinculoGastoFixo]] = {}

        for item in todos:
            ano, mes = parse_mes_competencia(item.mes_competencia)
            if self._competencia_minima and (ano, mes) < self._competencia_minima:
                continue
            if item.mes_competencia not in chaves_por_mes:
                chaves_por_mes[item.mes_competencia] = dict(
                    self._repos.transacoes.chaves_existentes_no_mes(item.mes_competencia)
                )
            if item.mes_competencia not in vinculos_fixos_por_mes:
                vinculos_fixos_por_mes[item.mes_competencia] = dict(
                    self._repos.transacoes.buscar_vinculos_gasto_fixo_no_mes(
                        item.mes_competencia
                    )
                )

        return ReconciliationSnapshot(
            gastos_fixos_ativos=gastos_fixos_ativos,
            chaves_por_mes=chaves_por_mes,
            vinculos_fixos_por_mes=vinculos_fixos_por_mes,
            orfas=orfas,
            parceladas_existentes=parceladas_existentes,
        )

    def _aplicar_acao(self, acao: object) -> None:
        if isinstance(acao, AcaoConciliarPrevisto):
            self._repos.transacoes.conciliar_previsto_para_realizado(
                transacao_page_id=acao.transacao_page_id,
                valor_real=acao.valor_real,
                data_real=acao.data_real,
                valor_a_receber=acao.valor_a_receber,
                pessoa=acao.pessoa,
            )
        elif isinstance(acao, AcaoVincularGastoFixo):
            self._repos.transacoes.vincular_gasto_fixo_existente(
                acao.transacao_page_id, acao.item
            )
        elif isinstance(acao, AcaoAtualizarTerceiro):
            self._repos.transacoes.atualizar_metadados_terceiro(
                transacao_page_id=acao.transacao_page_id,
                pessoa=acao.pessoa,
                valor_a_receber=acao.valor_a_receber,
                categoria=acao.categoria,
                uso_dinheiro=acao.uso_dinheiro,
                mes_competencia=acao.mes_competencia,
            )
        elif isinstance(acao, AcaoPreencherNomeFatura):
            self._repos.transacoes.preencher_nome_fatura(
                acao.transacao_page_id, acao.nome_fatura
            )
        elif isinstance(acao, AcaoVincularMes):
            self._repos.transacoes.vincular_mes(
                acao.transacao_page_id, acao.mes_competencia
            )
        elif isinstance(acao, AcaoCriarLancamento):
            item = acao.item
            if (
                item.eh_parcelado
                and not item.compra_parcelada_id
                and self._repos.parcelas is not None
            ):
                parcela_mestre_id = self._repos.parcelas.garantir_parcela(item)
                if parcela_mestre_id:
                    item = replace(item, compra_parcelada_id=parcela_mestre_id)
            self._repos.transacoes.criar_lancamento(item)

    def _aplicar_plano(self, plano: ReconciliationPlan) -> None:
        for ano, mes in plano.meses_necessarios:
            self._repos.meses.garantir_mes(ano, mes)
        for acao in plano.acoes:
            self._aplicar_acao(acao)

    @staticmethod
    def _construir_relatorio(plano: ReconciliationPlan, dry_run: bool) -> IngestionReport:
        gravados, conciliados, religados, ignorados = plano.resumir_buckets()
        return IngestionReport(
            dry_run=dry_run,
            extraidos_da_fatura=plano.extraidos_da_fatura,
            parcelas_futuras_projetadas=plano.parcelas_futuras_projetadas,
            gravados=gravados,
            conciliados_previsto_para_realizado=conciliados,
            religados_ao_mes=religados,
            ignorados_por_idempotencia=ignorados,
            alertas_variacao_fixos=list(plano.alertas_variacao_fixos),
        )

    def importar_lancamentos(
        self, lancamentos_base: list[LancamentoTransacao], dry_run: bool = False
    ) -> IngestionReport:
        todos, total_projetadas = self.expandir_com_parcelas_futuras(lancamentos_base)
        snapshot = self._carregar_snapshot(todos)
        plano = self._planner.planejar(
            lancamentos_base,
            snapshot,
            itens_expandidos=(todos, total_projetadas),
        )
        if not dry_run:
            self._aplicar_plano(plano)
        return self._construir_relatorio(plano, dry_run=dry_run)
