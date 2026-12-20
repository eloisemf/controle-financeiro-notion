"""Utilitários internos compartilhados pelos parsers do Santander."""

from __future__ import annotations

from financas.domain.models import CartaoConfig


def obter_cartao_config(
    cartoes: dict[str, CartaoConfig], nome_cartao: str
) -> CartaoConfig:
    if nome_cartao in cartoes:
        return cartoes[nome_cartao]
    alternativo = (
        nome_cartao.replace("Santander", "Santader")
        if "Santander" in nome_cartao
        else nome_cartao.replace("Santader", "Santander")
    )
    if alternativo in cartoes:
        return cartoes[alternativo]
    raise KeyError(f"Cartão não configurado: '{nome_cartao}'")
