"""Adapters stateful em memória que satisfazem `LedgerStore` para testes rápidos e reais."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
import re
from typing import Any

from financas.domain.billing import formatar_mes_competencia
from financas.domain.models import (
    DEFAULT_CARTOES,
    CartaoConfig,
    ChaveIdempotencia,
    ChaveParcialTransacao,
    GastoFixo,
    LancamentoTransacao,
    Pessoa,
    StatusTransacao,
    TipoTransacao,
    VinculoGastoFixo,
    decimal_para_centavos,
    normalizar_texto_chave,
)


def _chave_parcial_lancamento(item: LancamentoTransacao) -> ChaveParcialTransacao:
    return ChaveParcialTransacao(
        normalizar_texto_chave(item.descricao_com_parcela),
        decimal_para_centavos(item.valor),
        normalizar_texto_chave(item.conta_ou_cartao),
    )


def _descricao_base_parcela(descricao: str) -> str:
    return re.sub(
        r"\s*-?\s*parc\.?\s*\d{1,2}/\d{1,2}\s*$",
        "",
        descricao,
        flags=re.IGNORECASE,
    ).strip()


class InMemoryCatalogoStore:
    """Catálogo em memória de categorias e configurações de cartões."""

    def __init__(
        self,
        categorias: dict[str, str] | None = None,
        cartoes: dict[str, CartaoConfig] | None = None,
    ) -> None:
        self._cartoes = dict(cartoes) if cartoes is not None else dict(DEFAULT_CARTOES)
        self._cat_por_id: dict[str, str] = {}
        self._cat_id_por_norm: dict[str, str] = {}
        for idx, (nome, cat_id) in enumerate((categorias or {}).items(), start=1):
            cid = cat_id or f"cat-{idx}"
            self._cat_por_id[cid] = nome
            self._cat_id_por_norm[normalizar_texto_chave(nome)] = cid

    def adicionar_categoria(self, nome: str, page_id: str | None = None) -> str:
        norm = normalizar_texto_chave(nome)
        if norm in self._cat_id_por_norm:
            return self._cat_id_por_norm[norm]
        cid = page_id or f"cat-{len(self._cat_por_id) + 1}"
        self._cat_por_id[cid] = nome.strip()
        self._cat_id_por_norm[norm] = cid
        return cid

    def id_categoria(self, nome: str) -> str:
        norm = normalizar_texto_chave(nome)
        if norm not in self._cat_id_por_norm:
            raise KeyError(f"Categoria não encontrada: '{nome}'")
        return self._cat_id_por_norm[norm]

    def nome_categoria_por_id(self, page_id: str) -> str:
        return self._cat_por_id.get(page_id, "")

    def obter_configuracao_cartoes(
        self, fallback: dict[str, CartaoConfig] | None = None
    ) -> dict[str, CartaoConfig]:
        base = dict(fallback) if fallback else {}
        base.update(self._cartoes)
        return base


class InMemoryMesesStore:
    """Controle em memória dos meses de competência criados."""

    def __init__(self, meses_iniciais: dict[str, str] | None = None) -> None:
        self._meses: dict[str, str] = dict(meses_iniciais or {})
        self._resumos: dict[str, dict[str, Decimal]] = {}

    @property
    def meses_por_nome(self) -> dict[str, str]:
        return self._meses

    def garantir_mes(self, ano: int, mes: int) -> tuple[str, bool]:
        label = formatar_mes_competencia(ano, mes)
        if label in self._meses:
            return self._meses[label], False
        mid = f"mes-{ano:04d}-{mes:02d}"
        self._meses[label] = mid
        return mid, True

    def id_mes(self, label: str) -> str:
        chave = label.strip()
        if chave not in self._meses:
            raise KeyError(f"Mês '{chave}' não cadastrado.")
        return self._meses[chave]

    def definir_resumo_mes(self, mes_label: str, resumo: dict[str, Decimal]) -> None:
        self._resumos[mes_label.strip()] = dict(resumo)

    def obter_resumo_mes(self, mes_label: str) -> dict[str, Decimal]:
        zero = Decimal("0.00")
        padrao = {
            "meus_gastos": zero,
            "saldo_livre": zero,
            "meta_mensal": zero,
            "receita": zero,
            "salario_base": zero,
            "bonus": zero,
            "fatura_santander": zero,
            "fatura_bradesco": zero,
            "fatura_inter": zero,
            "total_faturas_cartoes": zero,
            "total_parcelado_mes": zero,
            "aportes_mes": zero,
            "taxa_poupanca": zero,
        }
        padrao.update(self._resumos.get(mes_label.strip(), {}))
        return padrao


class InMemoryPessoasStore:
    """Cadastro em memória de terceiros (`Pessoas`)."""

    def __init__(self, pessoas: list[Pessoa] | None = None) -> None:
        self._pessoas: list[Pessoa] = list(pessoas or [])

    @property
    def pessoas_por_nome(self) -> dict[str, str]:
        return {p.nome: p.page_id or f"pessoa-{idx}" for idx, p in enumerate(self._pessoas, start=1)}

    def adicionar(self, pessoa: Pessoa) -> Pessoa:
        if not pessoa.page_id:
            pessoa = replace(pessoa, page_id=f"pessoa-{len(self._pessoas) + 1}")
        self._pessoas.append(pessoa)
        return pessoa

    def listar_todas(self) -> list[Pessoa]:
        return list(self._pessoas)

    def resolver_nome_pessoa(self, termo: str) -> str | None:
        alvo = normalizar_texto_chave(termo)
        if not alvo:
            return None
        for p in self._pessoas:
            if normalizar_texto_chave(p.nome) == alvo:
                return p.nome
        return None


class InMemoryGastosFixosStore:
    """Armazena os itens recorrentes (`Gastos Fixos`) em memória."""

    def __init__(self, gastos: list[GastoFixo] | None = None) -> None:
        self._gastos: list[GastoFixo] = []
        for g in gastos or []:
            self.adicionar(g)

    def adicionar(self, gasto: GastoFixo) -> GastoFixo:
        if not gasto.page_id:
            gasto = replace(gasto, page_id=f"gf-{len(self._gastos) + 1}")
        self._gastos.append(gasto)
        return gasto

    def listar_ativos(self) -> list[GastoFixo]:
        return [g for g in self._gastos if g.ativo]


class InMemoryParcelasStore:
    """Cria/reaproveita de forma idempotente registros mestres de compras parceladas."""

    def __init__(self) -> None:
        self._parcelas: dict[tuple[str, int, str], str] = {}

    @property
    def registros(self) -> dict[tuple[str, int, str], str]:
        return dict(self._parcelas)

    def garantir_parcela(self, lancamento: LancamentoTransacao) -> str | None:
        if not lancamento.eh_parcelado or not lancamento.total_parcelas:
            return None
        base = _descricao_base_parcela(lancamento.nome_fantasia or lancamento.descricao)
        chave = (
            normalizar_texto_chave(base),
            lancamento.total_parcelas,
            normalizar_texto_chave(lancamento.conta_ou_cartao),
        )
        if chave not in self._parcelas:
            self._parcelas[chave] = f"parc-{len(self._parcelas) + 1}"
        return self._parcelas[chave]


class InMemoryTransacoesStore:
    """Ledger stateful em memória para `Transações` com suporte real a conciliação e idempotência."""

    def __init__(self) -> None:
        self.itens: dict[str, LancamentoTransacao] = {}
        self.arquivados: set[str] = set()
        self._orfas: set[str] = set()
        self._seq = 0

    def _ativos(self) -> dict[str, LancamentoTransacao]:
        return {pid: it for pid, it in self.itens.items() if pid not in self.arquivados}

    def criar_lancamento(self, lancamento: LancamentoTransacao) -> str:
        self._seq += 1
        page_id = f"tx-{self._seq}"
        self.itens[page_id] = lancamento
        return page_id

    def adicionar_orfa(self, lancamento: LancamentoTransacao) -> str:
        page_id = self.criar_lancamento(lancamento)
        self._orfas.add(page_id)
        return page_id

    def chaves_existentes_no_mes(
        self, mes_competencia: str
    ) -> dict[ChaveIdempotencia, str]:
        alvo = mes_competencia.strip()
        chaves: dict[ChaveIdempotencia, str] = {}
        for pid, it in self._ativos().items():
            if pid in self._orfas:
                continue
            if it.mes_competencia.strip() == alvo:
                chaves[it.chave_idempotencia] = pid
        return chaves

    def vincular_gasto_fixo_existente(
        self, transacao_page_id: str, item: LancamentoTransacao
    ) -> None:
        atual = self.itens[transacao_page_id]
        self.itens[transacao_page_id] = replace(
            atual,
            descricao=item.descricao,
            recorrencia=item.recorrencia,
            status=item.status,
            gasto_fixo_id=item.gasto_fixo_id or atual.gasto_fixo_id,
            categoria=item.categoria or atual.categoria,
            uso_dinheiro=item.uso_dinheiro or atual.uso_dinheiro,
            valor_a_receber=(
                item.valor_a_receber
                if item.valor_a_receber is not None
                else atual.valor_a_receber
            ),
            pessoa=item.pessoa or atual.pessoa,
        )

    def buscar_orfas_sem_mes(self) -> dict[ChaveParcialTransacao, str]:
        return {
            _chave_parcial_lancamento(it): pid
            for pid, it in self._ativos().items()
            if pid in self._orfas
        }

    def buscar_parceladas_por_chave_parcial(self) -> dict[ChaveParcialTransacao, str]:
        return {
            _chave_parcial_lancamento(it): pid
            for pid, it in self._ativos().items()
            if "- Parc " in it.descricao_com_parcela
        }

    def vincular_mes(self, page_id: str, mes_competencia: str) -> None:
        self._orfas.discard(page_id)
        self.itens[page_id] = replace(self.itens[page_id], mes_competencia=mes_competencia.strip())

    def buscar_vinculos_gasto_fixo_no_mes(
        self, mes_competencia: str
    ) -> dict[str, VinculoGastoFixo]:
        alvo = mes_competencia.strip()
        vinculos: dict[str, VinculoGastoFixo] = {}
        for pid, it in self._ativos().items():
            if pid in self._orfas:
                continue
            if it.mes_competencia.strip() == alvo and it.gasto_fixo_id:
                vinculos[it.gasto_fixo_id] = VinculoGastoFixo(
                    pid,
                    it.status.value,
                    it.data_compra.isoformat(),
                )
        return vinculos

    def atualizar_data_previsto(self, transacao_page_id: str, nova_data: date) -> None:
        self.itens[transacao_page_id] = replace(
            self.itens[transacao_page_id], data_compra=nova_data
        )

    def marcar_como_realizado(self, transacao_page_id: str) -> None:
        self.itens[transacao_page_id] = replace(
            self.itens[transacao_page_id], status=StatusTransacao.REALIZADO
        )

    def excluir_lancamento(self, transacao_page_id: str) -> None:
        self.arquivados.add(transacao_page_id)

    def preencher_nome_fatura(self, transacao_page_id: str, nome_fatura: str) -> None:
        self.itens[transacao_page_id] = replace(
            self.itens[transacao_page_id], descricao=nome_fatura.strip()
        )

    def buscar_previsto_por_nome(self, termo: str) -> dict[str, Any] | None:
        alvo = normalizar_texto_chave(termo)
        for pid, it in self._ativos().items():
            if it.status != StatusTransacao.PREVISTO:
                continue
            titulo = it.descricao_com_parcela or (it.nome_fantasia or "")
            if alvo in normalizar_texto_chave(titulo):
                return {"page_id": pid, "descricao": titulo, "valor": it.valor}
        return None

    def conciliar_previsto_para_realizado(
        self,
        transacao_page_id: str,
        valor_real: Decimal,
        data_real: date,
        valor_a_receber: Decimal | None = None,
        pessoa: str | None = None,
    ) -> None:
        atual = self.itens[transacao_page_id]
        self.itens[transacao_page_id] = replace(
            atual,
            status=StatusTransacao.REALIZADO,
            valor=valor_real,
            data_compra=data_real,
            valor_a_receber=(
                valor_a_receber if valor_a_receber is not None else atual.valor_a_receber
            ),
            pessoa=pessoa or atual.pessoa,
        )

    def atualizar_metadados_terceiro(
        self,
        transacao_page_id: str,
        pessoa: str,
        valor_a_receber: Decimal,
        categoria: str | None = None,
        uso_dinheiro: str | None = None,
        mes_competencia: str | None = None,
    ) -> None:
        atual = self.itens[transacao_page_id]
        if mes_competencia:
            self._orfas.discard(transacao_page_id)
        self.itens[transacao_page_id] = replace(
            atual,
            pessoa=pessoa,
            valor_a_receber=valor_a_receber,
            categoria=categoria or atual.categoria,
            uso_dinheiro=uso_dinheiro or atual.uso_dinheiro,
            mes_competencia=mes_competencia or atual.mes_competencia,
        )

    def listar_ativos(self) -> list[tuple[str, LancamentoTransacao]]:
        return list(self._ativos().items())

    def listar_por_tipo(self, tipo: TipoTransacao) -> list[LancamentoTransacao]:
        return [it for it in self._ativos().values() if it.tipo == tipo]


class InMemoryLedgerStore:
    """Bundle em memória que satisfaz o protocolo `LedgerStore`."""

    def __init__(
        self,
        *,
        categorias: dict[str, str] | None = None,
        cartoes: dict[str, CartaoConfig] | None = None,
        pessoas: list[Pessoa] | None = None,
        gastos_fixos: list[GastoFixo] | None = None,
        meses_iniciais: dict[str, str] | None = None,
    ) -> None:
        self.catalogo = InMemoryCatalogoStore(categorias=categorias, cartoes=cartoes)
        self.meses = InMemoryMesesStore(meses_iniciais=meses_iniciais)
        self.pessoas = InMemoryPessoasStore(pessoas=pessoas)
        self.gastos_fixos = InMemoryGastosFixosStore(gastos=gastos_fixos)
        self.transacoes = InMemoryTransacoesStore()
        self.parcelas = InMemoryParcelasStore()
