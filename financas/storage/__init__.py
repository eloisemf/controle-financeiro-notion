"""Seam de armazenamento (`LedgerStore`) e adapters in-memory para testes."""

from financas.storage.memory import (
    InMemoryCatalogoStore,
    InMemoryGastosFixosStore,
    InMemoryLedgerStore,
    InMemoryMesesStore,
    InMemoryParcelasStore,
    InMemoryPessoasStore,
    InMemoryTransacoesStore,
)
from financas.storage.protocols import (
    CatalogoStore,
    GastosFixosStore,
    LedgerStore,
    MesesStore,
    ParcelasStore,
    PessoasStore,
    TransacoesStore,
)

__all__ = [
    "CatalogoStore",
    "GastosFixosStore",
    "InMemoryCatalogoStore",
    "InMemoryGastosFixosStore",
    "InMemoryLedgerStore",
    "InMemoryMesesStore",
    "InMemoryParcelasStore",
    "InMemoryPessoasStore",
    "InMemoryTransacoesStore",
    "LedgerStore",
    "MesesStore",
    "ParcelasStore",
    "PessoasStore",
    "TransacoesStore",
]
