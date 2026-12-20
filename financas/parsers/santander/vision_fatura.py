"""Extrator para fatura aberta de cartão Santander (print via Gemini Vision ou `.txt` sidecar)."""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import date
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
from typing import Any

import requests

from financas.domain.billing import CalculadoraFatura, adicionar_meses, formatar_mes_competencia
from financas.domain.classification import ClassificadorCategoria
from financas.domain.models import (
    DEFAULT_CARTOES,
    CartaoConfig,
    LancamentoTransacao,
    UsoDinheiro,
    formatar_brl,
    normalizar_texto_chave,
)
from financas.http import HttpTransportError, ResilientHttpClient
from financas.parsers.base import BaseDocumentoParser, exigir_decimal
from financas.parsers.sanitization import MascaradorDadosSensiveis
from financas.parsers.santander._common import obter_cartao_config

logger = logging.getLogger(__name__)


class SantanderCartaoVisionParser(BaseDocumentoParser):
    """Extrator para fatura aberta de cartão (via print `.png`/`.jpg` com Gemini Flash ou `.txt`)."""

    _MODELS_FALLBACK_DEFAULT = (
        "gemini-flash-latest",
        "gemini-flash-lite-latest",
    )
    _EXTENSOES_IMAGEM = (".png", ".jpg", ".jpeg", ".webp")
    _RE_TXT_LINHA = re.compile(
        r"^(\d{2})/(\d{2})(?:/(\d{4}))?\s+(.+?)\s+(?:R\$\s*)?([\d\.]+,\d{2})$"
    )
    _RE_PARC = re.compile(r"(?:\s*-\s*parc\.?\s*)?\b(\d{1,2})/(\d{1,2})\b", re.IGNORECASE)

    def __init__(
        self,
        gemini_api_key: str | None = None,
        nome_cartao: str = "Santander Credito",
        calculadora: CalculadoraFatura | None = None,
        cartoes: dict[str, CartaoConfig] | None = None,
        models_fallback: tuple[str, ...] | None = None,
        classificador: ClassificadorCategoria | None = None,
        http_client: ResilientHttpClient | None = None,
    ) -> None:
        self._api_key = gemini_api_key
        self._nome_cartao = nome_cartao
        self._calc = calculadora or CalculadoraFatura()
        self._cartoes = cartoes if cartoes is not None else DEFAULT_CARTOES
        self._classificador = classificador or ClassificadorCategoria()
        self._http_client = http_client
        env_models = os.getenv("GEMINI_MODELS", "").strip()
        if models_fallback:
            self._models_fallback = models_fallback
        elif env_models:
            self._models_fallback = tuple(m.strip() for m in env_models.split(",") if m.strip())
        else:
            self._models_fallback = self._MODELS_FALLBACK_DEFAULT

    def pode_processar(self, arquivo: Path, texto: str = "") -> bool:
        return arquivo.suffix.lower() in (".txt", *self._EXTENSOES_IMAGEM)

    def parse_arquivo(
        self,
        path: Path,
        texto_pre_extraido: str = "",
        ano_referencia: int | None = None,
    ) -> list[LancamentoTransacao]:
        sufixo = path.suffix.lower()
        if sufixo == ".txt":
            texto = MascaradorDadosSensiveis.mascarar(path.read_text(encoding="utf-8"))
            return self.parse_texto_colado(texto, ano_referencia=ano_referencia)
        if sufixo in self._EXTENSOES_IMAGEM:
            sidecar_txt = path.with_suffix(".txt")
            if sidecar_txt.is_file():
                logger.info("Usando transcrição local sidecar: %s", sidecar_txt.name)
                texto = MascaradorDadosSensiveis.mascarar(sidecar_txt.read_text(encoding="utf-8"))
                return self.parse_texto_colado(texto, ano_referencia=ano_referencia)
            return self.parse_imagem_gemini(path, ano_referencia=ano_referencia)
        raise ValueError(f"Formato não suportado para fatura aberta: {sufixo}")

    @staticmethod
    def _normalizar_uso_override(texto_uso: str) -> str | None:
        chave = normalizar_texto_chave(texto_uso)
        if not chave:
            return None
        if chave.startswith("ess"):
            return UsoDinheiro.ESSENCIAL.value
        if chave.startswith("nao"):
            return UsoDinheiro.NAO_ESSENCIAL.value
        if chave.startswith("emp"):
            return UsoDinheiro.EMPRESTIMO.value
        if chave.startswith("inv"):
            return UsoDinheiro.INVESTIMENTO.value
        return texto_uso.strip()

    def parse_texto_colado(
        self, texto: str, ano_referencia: int | None = None
    ) -> list[LancamentoTransacao]:
        ano_ref = ano_referencia if ano_referencia is not None else date.today().year
        cartao = obter_cartao_config(self._cartoes, self._nome_cartao)
        lancamentos: list[LancamentoTransacao] = []

        for ln in texto.splitlines():
            linha = ln.strip()
            if not linha or linha.startswith("#"):
                continue

            cat_override: str | None = None
            uso_override: str | None = None
            parte_principal = linha
            if "|" in linha:
                partes = [p.strip() for p in linha.split("|")]
                parte_principal = partes[0]
                if len(partes) >= 2 and partes[1]:
                    cat_override = partes[1]
                if len(partes) >= 3 and partes[2]:
                    uso_override = self._normalizar_uso_override(partes[2])

            m = self._RE_TXT_LINHA.match(parte_principal)
            if not m:
                continue
            d_s, m_s, a_s, desc_bruta, val_s = m.groups()
            ano = int(a_s) if a_s else ano_ref
            data_compra = date(ano, int(m_s), int(d_s))
            ano_comp, mes_comp = self._calc.competencia_fatura(cartao, data_compra)

            p_atual: int | None = None
            p_total: int | None = None
            m_parc = self._RE_PARC.search(desc_bruta)
            if m_parc:
                p1, p2 = int(m_parc.group(1)), int(m_parc.group(2))
                if 1 <= p1 <= p2 <= 48:
                    p_atual, p_total = p1, p2
                    desc_limpa = self._RE_PARC.sub("", desc_bruta).strip(" -")
                else:
                    desc_limpa = desc_bruta.strip()
            else:
                desc_limpa = desc_bruta.strip()

            valor = exigir_decimal(val_s, contexto=desc_limpa)
            if cat_override:
                cat, incerto = cat_override, False
            else:
                cat, incerto = self._classificador.classificar_descricao(desc_limpa)
            lancamentos.append(
                LancamentoTransacao.criar_saida_classificada(
                    descricao=desc_limpa,
                    valor=valor,
                    data_compra=data_compra,
                    mes_competencia=formatar_mes_competencia(ano_comp, mes_comp),
                    conta_ou_cartao=self._nome_cartao,
                    categoria=cat,
                    incerto=incerto,
                    parcela_atual=p_atual,
                    total_parcelas=p_total,
                    uso_dinheiro=uso_override,
                )
            )
        return self._ajustar_competencia_parcelas_fatura_aberta(lancamentos)

    def salvar_sidecar_txt(
        self, image_path: Path, lancamentos: list[LancamentoTransacao]
    ) -> Path | None:
        """Grava a transcrição editável `.txt` ao lado da imagem para revisão/reuso sem nova chamada à API."""
        sidecar_path = image_path.with_suffix(".txt")
        linhas = [
            "# Transcrição extraída automaticamente (edite data, valor, categoria, uso ou apague linhas antes de rodar sem --dry-run)",
            "# Formato: DD/MM/AAAA Descricao [XX/YY] R$ 0,00 | Categoria | Uso",
        ]
        for item in lancamentos:
            desc_base = re.sub(
                r"\s*-?\s*parc\.?\s*\d{1,2}/\d{1,2}\s*$",
                "",
                item.descricao,
                flags=re.IGNORECASE,
            ).strip()
            if item.eh_parcelado and item.parcela_atual and item.total_parcelas:
                desc_fmt = f"{desc_base} {item.parcela_atual:02d}/{item.total_parcelas:02d}"
            else:
                desc_fmt = desc_base
            uso = item.uso_dinheiro or UsoDinheiro.por_categoria(item.categoria)
            linhas.append(
                f"{item.data_compra.strftime('%d/%m/%Y')} {desc_fmt} {formatar_brl(item.valor)} | {item.categoria} | {uso}"
            )
        try:
            sidecar_path.write_text("\n".join(linhas) + "\n", encoding="utf-8")
            logger.info("Transcrição editável salva em: %s", sidecar_path)
            return sidecar_path
        except OSError as exc:
            logger.warning("Não foi possível salvar transcrição sidecar (%s): %s", sidecar_path, exc)
            return None

    def parse_imagem_gemini(
        self, image_path: Path, ano_referencia: int | None = None
    ) -> list[LancamentoTransacao]:
        if not self._api_key:
            raise RuntimeError(
                "GEMINI_API_KEY não configurada no .env para leitura de print de fatura."
            )
        ano_ref = ano_referencia if ano_referencia is not None else date.today().year
        logger.warning(
            "Enviando imagem '%s' para extração externa via API Gemini Flash Vision...",
            image_path.name,
        )
        mime_type = mimetypes.guess_type(image_path.name)[0] or "image/png"
        b64_img = base64.b64encode(image_path.read_bytes()).decode("ascii")
        prompt = (
            "Extraia apenas as compras válidas (Autorizadas ou Em processamento) desta fatura de cartão "
            "em JSON estrito (lista de objetos). "
            "Ignore compras com status 'Cancelada', valores riscados, pagamentos de fatura ou limites. "
            "Para cada item retorne: "
            '{"data": "DD/MM/YYYY", "descricao": "texto", "valor": "0.00", '
            '"parcela_atual": null ou int, "total_parcelas": null ou int}. '
            f"Se o ano não aparecer na imagem, use {ano_ref}."
        )
        payload: dict[str, Any] = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": mime_type, "data": b64_img}},
                    ]
                }
            ],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key,
        }

        itens_json: list[dict[str, Any]] | None = None
        last_error: Exception | None = None
        owns_http = self._http_client is None
        http = self._http_client or ResilientHttpClient(
            max_retries=3, backoff_s=2.0, timeout_s=45
        )
        try:
            for model in self._models_fallback:
                endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                try:
                    resp = http.post(endpoint, headers=headers, json=payload, label=f"Gemini/{model}")
                    if resp.status_code == 200:
                        body = resp.json()
                        raw_json = body["candidates"][0]["content"]["parts"][0]["text"]
                        itens_json = json.loads(raw_json)
                        break
                    else:
                        last_error = RuntimeError(f"Modelo {model} retornou HTTP {resp.status_code}: {resp.text[:200]}")
                        logger.warning("Modelo %s retornou HTTP %d. Tentando próximo...", model, resp.status_code)
                except (HttpTransportError, requests.RequestException, json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
                    last_error = e
                    logger.warning("Falha ao consultar ou decodificar resposta de %s: %s. Tentando próximo...", model, e)
        finally:
            if owns_http:
                http.close()

        if itens_json is None:
            raise last_error or RuntimeError("Nenhum modelo Gemini respondeu com sucesso.")

        cartao = obter_cartao_config(self._cartoes, self._nome_cartao)
        lancamentos: list[LancamentoTransacao] = []
        for obj in itens_json:
            parts = str(obj.get("data", "")).strip().split("/")
            if len(parts) == 3:
                d_s, m_s, a_s = parts
                ano = int(a_s) if len(a_s) == 4 else (2000 + int(a_s))
            elif len(parts) == 2:
                d_s, m_s = parts
                ano = ano_ref
            else:
                continue
            data_c = date(ano, int(m_s), int(d_s))
            ano_comp, mes_comp = self._calc.competencia_fatura(cartao, data_c)
            desc = MascaradorDadosSensiveis.mascarar(str(obj["descricao"]).strip())
            valor = exigir_decimal(str(obj["valor"]), contexto=desc)
            cat, incerto = self._classificador.classificar_descricao(desc)
            lancamentos.append(
                LancamentoTransacao.criar_saida_classificada(
                    descricao=desc,
                    valor=valor,
                    data_compra=data_c,
                    mes_competencia=formatar_mes_competencia(ano_comp, mes_comp),
                    conta_ou_cartao=self._nome_cartao,
                    categoria=cat,
                    incerto=incerto,
                    parcela_atual=obj.get("parcela_atual"),
                    total_parcelas=obj.get("total_parcelas"),
                )
            )
        ajustados = self._ajustar_competencia_parcelas_fatura_aberta(lancamentos)
        if ajustados:
            self.salvar_sidecar_txt(image_path, ajustados)
        return ajustados

    def _ajustar_competencia_parcelas_fatura_aberta(
        self, lancamentos: list[LancamentoTransacao]
    ) -> list[LancamentoTransacao]:
        """Desloca a competência e data das parcelas `p_atual > 1` em prints de fatura aberta."""
        if not lancamentos:
            return lancamentos

        cartao = obter_cartao_config(self._cartoes, self._nome_cartao)
        comp_base: tuple[int, int] | None = None
        for it in lancamentos:
            if not (it.eh_parcelado and (it.parcela_atual or 1) > 1):
                c = self._calc.competencia_fatura(cartao, it.data_compra)
                if comp_base is None or c > comp_base:
                    comp_base = c

        ajustados: list[LancamentoTransacao] = []
        for it in lancamentos:
            if it.eh_parcelado and it.parcela_atual and it.parcela_atual > 1:
                ano_orig, mes_orig = self._calc.competencia_fatura(cartao, it.data_compra)
                ano_p, mes_p = adicionar_meses(ano_orig, mes_orig, it.parcela_atual - 1)
                if comp_base is not None and (ano_p, mes_p) < comp_base:
                    ano_p, mes_p = comp_base
                mes_comp_novo = formatar_mes_competencia(ano_p, mes_p)
                nova_data = self._calc.data_parcela_na_competencia(
                    it.data_compra, mes_comp_novo
                )
                ajustados.append(
                    replace(
                        it,
                        data_compra=nova_data,
                        mes_competencia=mes_comp_novo,
                    )
                )
            else:
                ajustados.append(it)
        return ajustados
