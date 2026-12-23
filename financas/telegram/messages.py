"""Formatadores puros de mensagens Markdown e teclados inline/reply do Telegram.

Não mantém estado nem realiza chamadas de rede/Notion.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from financas.domain.models import LancamentoTransacao, formatar_brl
from financas.services.ingestion import IngestionReport
from financas.services.ledger import ResultadoDespesa
from financas.telegram.client import escapar_markdown


def teclado_excluir(
    page_id: str,
    texto: str = "🗑️ Desfazer / Excluir Lançamento",
) -> dict[str, Any]:
    """Cria teclado inline com botão único para desfazer/excluir um lançamento."""
    return {"inline_keyboard": [[{"text": texto, "callback_data": f"excluir:{page_id}"}]]}


def teclado_confirmar_previstos(previstos: list[dict[str, Any]]) -> dict[str, Any]:
    """Cria reply keyboard com atalhos `/confirmar <descricao>` para os previstos do dia."""
    return {
        "keyboard": [[{"text": f"/confirmar {it['descricao']}"}] for it in previstos],
        "resize_keyboard": True,
        "one_time_keyboard": len(previstos) == 1,
    }


def mensagem_ajuda() -> str:
    return (
        "👋 *Olá! Sou seu assistente do Controle Financeiro.*\n\n"
        "Para lançar sem erros, usamos *2 formatos combinados* (não precisa colocar acento!):\n\n"
        "1️⃣ *Atalho Rápido (separado por `;`):*\n"
        "`Item ; Valor ; Categoria`\n"
        "• `filtro de cafe ; 20 ; casa`\n"
        "• `almoco ; 35,90 ; alimentacao ; debito`\n"
        "• `remedio ; 45 ; saude ; inter ; essencial`\n"
        "• `tenis ; 549,99 ; vestuario ; 5x` *(divide em 5 parcelas)*\n\n"
        "2️⃣ *Modelo Copiar & Colar (digite /modelo):*\n"
        "```text\n"
        "Item: filtro de café\n"
        "Valor: 20\n"
        "Categoria: Casa\n"
        "Conta: Santander Credito\n"
        "```\n"
        "ℹ️ *Padrões automáticos:* Conta = `Santander Credito` | Uso = `Nao essencial`.\n\n"
        "💜 *Reembolso de Amigos/Pessoas (Pix recebido):*\n"
        "• `/reembolso amigo ; 150,00`\n"
        "• `/reembolso mae ; 200`\n\n"
        "📸 Você também pode mandar *prints de faturas ou PDFs*!\n\n"
        "📌 *Comandos disponíveis:*\n"
        "`/salario [valor]` — Registra entrada do salário na conta\n"
        "`/pagar_fatura [cartao] ; [valor]` — Registra pagamento da fatura\n"
        "`/investir [ativo] ; [valor]` — Registra aporte saindo da conta\n"
        "/reembolso [nome] ; [valor] — Registra Pix recebido de terceiro\n"
        "/categorias — Lista todas as categorias e contas aceitas\n"
        "/modelo — Envia o molde pronto para copiar e colar\n"
        "/resumo — Relatório de gastos, saldo livre e faturas\n"
        "/analise — Top categorias, essencial vs não essencial e poupança\n"
        "/parcelas — Compras parceladas ativas e total restante\n"
        "/investimentos — Atualiza cotações e mostra patrimônio\n"
        "/confirmar [nome] — Confirma gasto fixo previsto como Realizado\n"
        "/ajuda — Exibe esta mensagem"
    )


def mensagem_categorias(categorias: list[str]) -> str:
    linhas_cat = "\n".join(f"• `{c}`" for c in categorias)
    return (
        "📂 *CATEGORIAS DISPONÍVEIS NO NOTION*\n"
        "*(Você pode digitar sem acento e em minúsculas!)*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{linhas_cat}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "💳 *CONTAS / CARTÕES ACEITOS:*\n"
        "• `santander` *(padrão: Santander Credito)*\n"
        "• `debito` ou `pix` *(Santander Conta)*\n"
        "• `inter` *(Inter Credito)* | `inter conta`\n"
        "• `bradesco` *(Bradesco Credito)* | `bradesco conta`\n"
        "• `amazon` *(Amazon bradescard)*\n\n"
        "🎯 *USO DO DINHEIRO:*\n"
        "• Padrão automático: `Nao essencial`\n"
        "• Para forçar essencial, adicione `; essencial` no fim."
    )


def mensagem_modelo() -> str:
    return (
        "📋 *MODELO PARA COPIAR E COLAR:*\n\n"
        "`Item: `\n"
        "`Valor: `\n"
        "`Categoria: `\n"
        "`Conta/Cartão: Santander Credito`\n"
        "`Parcelas: ` *(opcional, ex: 5x ou 01/05)*\n\n"
        "⚡ *OU ATALHO DE 1 LINHA (com `;`):*\n"
        "`filtro de cafe ; 20 ; casa`\n"
        "`tenis ; 549,99 ; vestuario ; 5x`"
    )


def mensagem_painel_investimentos(
    patrimonio: Decimal,
    lucro: Decimal,
    total_ativos: int,
    cdi_mes: Decimal | None = None,
) -> str:
    sinal = "+" if lucro > 0 else ""
    cdi_linha = ""
    if cdi_mes is not None:
        cdi_pct = (cdi_mes * Decimal("100")).quantize(Decimal("0.01"))
        cdi_linha = f"• CDI Acumulado no Mês: *{str(cdi_pct).replace('.', ',')}%*\n"
    return (
        "📈 *PAINEL DE INVESTIMENTOS*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• Patrimônio Total: *{formatar_brl(patrimonio)}*\n"
        f"• Rentabilidade: *{sinal}{formatar_brl(lucro)}*\n"
        f"• Total de Ativos: *{total_ativos} ativos*\n"
        f"{cdi_linha}"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )


def mensagem_gasto_confirmado(descricao: str, valor: Decimal) -> str:
    return (
        "✅ *Gasto Confirmado com Sucesso!*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Item:* {escapar_markdown(descricao)}\n"
        f"• *Valor:* *{formatar_brl(valor)}*\n"
        "• *Novo Status:* *Realizado* 🟢\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "O saldo livre e as fórmulas do Notion já foram atualizados!"
    )


def _bloco_pessoas(pessoas: list[str]) -> str:
    if pessoas:
        return "\n".join(f"• `{p}`" for p in pessoas)
    return "• *(Consulte a tabela Pessoas no Notion)*"


def mensagem_instrucoes_reembolso(pessoas: list[str]) -> str:
    return (
        "💜 *COMO REGISTRAR UM REEMBOLSO (PIX RECEBIDO):*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Envie no formato:\n"
        "`/reembolso Nome ; Valor`\n\n"
        "💡 *Exemplos:*\n"
        "• `/reembolso amigo ; 150,00`\n"
        "• `/reembolso mae ; 200`\n"
        "• `/reembolso amigo ; 50 ; inter`\n\n"
        "👥 *Pessoas cadastradas no Notion:*\n"
        f"{_bloco_pessoas(pessoas)}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "ℹ️ *Padrões:* Tipo = `Reembolso` | Entrada em = `Santander Conta` | Mês = Mês atual."
    )


def mensagem_pessoa_nao_encontrada(pessoa_informada: str, pessoas: list[str]) -> str:
    return (
        f"⚠️ Não encontrei `'{pessoa_informada}'` na tabela *Pessoas* do Notion.\n\n"
        "👥 *Pessoas cadastradas:*\n"
        f"{_bloco_pessoas(pessoas)}\n\n"
        "💡 *Exemplo:* `/reembolso nome ; valor`"
    )


def mensagem_reembolso_registrado(
    lancamento: LancamentoTransacao,
    nome_oficial: str,
) -> str:
    nome_oficial_md = escapar_markdown(nome_oficial, dentro_entidade=True)
    return (
        "💜 *Reembolso Registrado no Notion!*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Descrição:* {escapar_markdown(lancamento.descricao)}\n"
        f"• *Pessoa:* *{nome_oficial_md}*\n"
        f"• *Valor Recebido:* *{formatar_brl(lancamento.valor)}*\n"
        f"• *Tipo Transação:* `Reembolso` 🟣\n"
        f"• *Entrada em:* {escapar_markdown(lancamento.conta_ou_cartao)}\n"
        f"• *Categoria:* {escapar_markdown(lancamento.categoria)}\n"
        f"• *Mês Competência:* {lancamento.mes_competencia}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "✅ O saldo devedor de *" + nome_oficial_md + "* já foi abatido!"
    )


def mensagem_instrucoes_aporte() -> str:
    return (
        "📈 *COMO REGISTRAR UM INVESTIMENTO (SAÍDA DA CONTA + APORTE):*\n\n"
        "Envie no formato:\n"
        "`/investir Ativo ; Valor [; Conta] [; dd/mm]`\n\n"
        "💡 *Exemplos:*\n"
        "• `/investir IPCA+ ; 375,13`\n"
        "• `/investir IPCA+ ; 375,13 ; santander conta ; 08/11`\n"
        "• `/investir BBAS3F ; 180,00 ; inter conta ; 10 cotas`\n\n"
        "ℹ️ *Padrões:* Sai de `Santander Conta` (`Movimentação Interna`) e atualiza `📦 Aportes` + `Meus Investimentos`."
    )


def mensagem_aporte_registrado(
    lancamento: LancamentoTransacao,
    ativo_nome: str,
) -> str:
    dt_fmt = lancamento.data_compra.strftime("%d/%m/%Y")
    return (
        "📈 *Investimento Registrado no Notion!*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Ativo:* *{escapar_markdown(ativo_nome, dentro_entidade=True)}*\n"
        f"• *Valor Aportado:* *{formatar_brl(lancamento.valor)}*\n"
        f"• *Data:* {dt_fmt} ({lancamento.mes_competencia})\n"
        f"• *Saída da Conta:* {escapar_markdown(lancamento.conta_ou_cartao)} (`Movimentação Interna`)\n"
        "• *Atualizado:* `Transações` + `📦 Aportes` + `Meus Investimentos`\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )


def mensagem_formato_gasto_invalido() -> str:
    return (
        "⚠️ *Formato não reconhecido.*\n\n"
        "Para evitar erros no nome do item, envie em um dos *2 formatos combinados*:\n\n"
        "1️⃣ *Separado por ponto-e-vírgula (`;`):*\n"
        "• `filtro de cafe ; 20 ; casa`\n"
        "• `almoco ; 35,90 ; alimentacao ; debito`\n\n"
        "2️⃣ *Modelo Dicionário (ou digite /modelo):*\n"
        "`Item: filtro de cafe`\n"
        "`Valor: 20`\n"
        "`Categoria: casa`"
    )


def mensagem_categoria_obrigatoria(
    descricao: str,
    valor: Decimal,
    categoria_informada: str | None,
) -> str:
    detalhe = (
        f"Não reconheci a categoria `'{categoria_informada}'`.\n\n"
        if categoria_informada
        else "Você esqueceu de informar a categoria!\n\n"
    )
    return (
        "⚠️ *Categoria obrigatória!*\n\n"
        f"{detalhe}"
        "💡 *Exemplo correto:*\n"
        f"• `{descricao} ; {valor} ; casa`\n\n"
        "👉 Digite /categorias para ver a lista completa (não precisa usar acentos)."
    )


def mensagem_despesa_registrada(
    resultado: ResultadoDespesa,
    bloco_comprometimento: str = "",
) -> str:
    lancamento = resultado.lancamento
    val_fmt = formatar_brl(lancamento.valor)
    nome_exibicao = lancamento.nome_fantasia or lancamento.descricao
    bloco_parcelas = ""
    if lancamento.eh_parcelado and lancamento.parcela_atual and lancamento.total_parcelas:
        extra_fut = (
            f" (+{len(resultado.parcelas_futuras)} futura(s) projetada(s))"
            if resultado.parcelas_futuras
            else ""
        )
        extra_base = " • vinculado em 📦 Parcelas" if resultado.vinculado_parcelas else ""
        bloco_parcelas = (
            f"• *Parcelamento:* {lancamento.parcela_atual:02d}/{lancamento.total_parcelas:02d}{extra_fut}{extra_base}\n"
        )
    msg = (
        "✅ *Despesa Registrada no Notion!*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Item (Nome Fantasia):* {escapar_markdown(nome_exibicao)}\n"
        f"• *Valor:* *{val_fmt}*\n"
        f"{bloco_parcelas}"
        f"• *Conta/Cartão:* {escapar_markdown(lancamento.conta_ou_cartao)}\n"
        f"• *Categoria:* {escapar_markdown(lancamento.categoria)} ({escapar_markdown(lancamento.uso_dinheiro)})\n"
        f"• *Mês Competência:* {lancamento.mes_competencia}\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    if bloco_comprometimento:
        msg += f"\n\n{bloco_comprometimento}"
    return msg


def mensagem_importacao_concluida(relatorio: IngestionReport) -> str:
    resumo_txt = (
        "🧾 *Importação Concluída!*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• Itens extraídos: *{relatorio.extraidos_da_fatura}*\n"
        f"• Parcelas projetadas: *{relatorio.parcelas_futuras_projetadas}*\n"
        f"• Lançamentos criados: *{len(relatorio.gravados)}*\n"
        f"• Gastos fixos conciliados: *{len(relatorio.conciliados_previsto_para_realizado)}*\n"
        f"• Já existentes (ignorados): *{len(relatorio.ignorados_por_idempotencia)}*\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    if relatorio.alertas_variacao_fixos:
        alertas_fmt = "\n".join(
            f"  • {escapar_markdown(a)}" for a in relatorio.alertas_variacao_fixos
        )
        resumo_txt += f"\n\n⚠️ *Variação acima de 15% em Gastos Fixos:*\n{alertas_fmt}"
    return resumo_txt


def mensagem_lembrete_previsto(
    descricao: str,
    valor: Decimal,
    conta: str,
    data_ref: date,
) -> str:
    desc_cmd = descricao.replace("`", "'")
    return (
        "🔔 *Lembrete de Gasto Fixo Previsto Hoje:*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Item:* {escapar_markdown(descricao)}\n"
        f"• *Valor:* *{formatar_brl(valor)}*\n"
        f"• *Meio de Pagamento:* {escapar_markdown(conta)}\n"
        f"• *Data Prevista:* {data_ref.strftime('%d/%m/%Y')}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "👉 Esse valor caiu certinho na conta/cartão?\n\n"
        f"💡 Toque no botão rápido abaixo para confirmar (ou envie `/confirmar {desc_cmd}`)."
    )


def mensagem_instrucoes_salario() -> str:
    return (
        "💰 *COMO REGISTRAR SEU SALÁRIO:*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Envie: `/salario Valor` *(ou `/salario Valor ; Conta`)*\n\n"
        "💡 *Exemplos:*\n"
        "• `/salario 5500`\n"
        "• `/salario 5500,50 ; santander conta`"
    )


def mensagem_salario_registrado(
    valor: Decimal,
    conta: str,
    mes_competencia: str,
) -> str:
    return (
        "💰 *Salário Registrado no Notion!*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Valor:* *{formatar_brl(valor)}*\n"
        f"• *Entrada em:* {conta}\n"
        f"• *Mês Competência:* {mes_competencia}\n"
        "• *Status:* *Realizado* 🟢\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )


def mensagem_instrucoes_pagar_fatura() -> str:
    return (
        "💳 *COMO REGISTRAR PAGAMENTO DE FATURA:*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Envie: `/pagar_fatura Cartao ; Valor [; Conta Origem]`\n\n"
        "💡 *Exemplos:*\n"
        "• `/pagar_fatura santander ; 1469,23`\n"
        "• `/pagar_fatura bradesco ; 449,05 ; santander conta`"
    )


def mensagem_pagamento_fatura_registrado(
    cartao: str,
    valor: Decimal,
    conta_origem: str,
    mes_competencia: str,
) -> str:
    return (
        "💳 *Pagamento de Fatura Registrado!*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Cartão:* {cartao}\n"
        f"• *Valor Pago:* *{formatar_brl(valor)}*\n"
        f"• *Saída de:* {conta_origem}\n"
        f"• *Competência:* {mes_competencia}\n"
        "• *Status:* *Realizado* 🟢\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "O saldo da conta e o limite do cartão já foram atualizados no Notion!\n\n"
        "💡 _Lembrete: atualize manualmente a `Parcela Atual` desse cartão em `📦 Parcelas` (use `0` nas que terminaram)._"
    )


def mensagem_lembrete_salario(
    mes_comp: str,
    salario_padrao: Decimal | None,
) -> tuple[str, dict[str, Any] | None]:
    if isinstance(salario_padrao, Decimal) and salario_padrao > 0:
        val_fmt = formatar_brl(salario_padrao)
        val_cmd = f"{salario_padrao:.2f}".replace(".", ",")
        msg = (
            "💰 *Bom dia! Hoje é dia 25 — seu salário já caiu na conta?*\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• *Valor habitual:* *{val_fmt}*\n\n"
            f"👉 Toque no botão abaixo para enviar `/salario {val_cmd}`, ou digite outro valor:\n"
            f"`/salario {val_cmd}` *(altere o valor se caiu diferente este mês)*\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"ℹ️ A entrada será registrada na competência *{mes_comp}* (Santander Conta por padrão)."
        )
        teclado: dict[str, Any] = {
            "keyboard": [[{"text": f"/salario {val_cmd}"}]],
            "resize_keyboard": True,
            "one_time_keyboard": True,
        }
        return msg, teclado

    msg = (
        "💰 *Bom dia! Hoje é dia 25 — seu salário já caiu na conta?*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Para registrar a entrada no Notion, responda com:\n"
        "`/salario [valor]`\n\n"
        "💡 *Exemplos:*\n"
        "• `/salario 5000`\n"
        "• `/salario 5000,50 ; santander conta`\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"ℹ️ A entrada será registrada na competência *{mes_comp}* (Santander Conta por padrão)."
    )
    return msg, None


def mensagem_lembrete_cartoes(
    mes_comp: str,
    faturas_ativas: list[tuple[str, Decimal]],
) -> tuple[str, dict[str, Any] | None]:
    if not faturas_ativas:
        msg = (
            f"💳 *Fechamento do Dia 25 ({mes_comp})*\n"
            "Você já pagou seus cartões de crédito hoje?\n\n"
            "💡 Caso queira registrar manualmente, use:\n"
            "`/pagar_fatura santander ; valor`"
        )
        return msg, None

    linhas_faturas = "\n".join(
        f"• *{cartao}:* *{formatar_brl(valor)}*" for cartao, valor in faturas_ativas
    )
    botoes_rows = [
        [{"text": f"/pagar_fatura {cartao} ; {f'{valor:.2f}'.replace('.', ',')} ; {mes_comp}"}]
        for cartao, valor in faturas_ativas
    ]
    teclado: dict[str, Any] = {
        "keyboard": botoes_rows,
        "resize_keyboard": True,
        "one_time_keyboard": len(faturas_ativas) == 1,
    }
    msg = (
        f"💳 *Boa noite! Dia 25 — você já pagou os cartões de crédito ({mes_comp})?*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{linhas_faturas}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "👉 Toque nos botões rápidos abaixo para registrar o pagamento (saindo da `Santander Conta`) "
        "ou envie `/pagar_fatura cartao ; valor` se pagou outro valor.\n\n"
        "💡 _Depois de pagar, lembre de atualizar `Parcela Atual` em `📦 Parcelas` (ou zerar as quitadas)._"
    )
    return msg, teclado
