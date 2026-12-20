"""Parsers para documentos do Santander (Extrato CSV, Fatura Fechada PDF e Fatura Aberta Vision/TXT)."""

from financas.parsers.santander.csv_extrato import SantanderExtratoCsvParser
from financas.parsers.santander.pdf_fatura import SantanderCartoesPdfParser
from financas.parsers.santander.vision_fatura import SantanderCartaoVisionParser

__all__ = [
    "SantanderCartaoVisionParser",
    "SantanderCartoesPdfParser",
    "SantanderExtratoCsvParser",
]
