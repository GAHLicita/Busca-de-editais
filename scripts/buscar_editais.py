#!/usr/bin/env python3
"""Busca diária de editais no PNCP (Portal Nacional de Contratações Públicas).

Consulta as contratações publicadas nos últimos dias, filtra as que tratam de
licenças/assinaturas de plataformas de software (ChatGPT, Claude, Gemini,
Google Workspace, Zoom etc.), descarta as que já foram informadas em
relatórios anteriores e gera um relatório em Markdown e HTML.

Usa apenas a biblioteca padrão do Python.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import smtplib
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
CONFIG = RAIZ / "config"
DADOS = RAIZ / "dados"
RELATORIOS = RAIZ / "relatorios"
ARQUIVO_VISTOS = DADOS / "editais_vistos.json"

API_PNCP = "https://pncp.gov.br/api/consulta/v1/contratacoes/publicacao"
# Contratações com período de recebimento de propostas em aberto
API_PNCP_ABERTOS = "https://pncp.gov.br/api/consulta/v1/contratacoes/proposta"
ABERTOS = "abertos"
TAMANHO_PAGINA = 50
DIAS_MEMORIA = 90  # por quanto tempo lembrar de um edital já informado
FUSO_BRASILIA = timezone(timedelta(hours=-3))
LIMITE_CORPO_ISSUE = 60000


# ---------------------------------------------------------------------------
# Configuração e filtros
# ---------------------------------------------------------------------------

def normalizar(texto: str) -> str:
    """Minúsculas, sem acentos, sem pontuação e com espaços simples."""
    texto = unicodedata.normalize("NFKD", texto or "")
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", texto.lower()).strip()


def ler_termos(nome_arquivo: str) -> list[str]:
    caminho = CONFIG / nome_arquivo
    if not caminho.exists():
        return []
    termos = []
    for linha in caminho.read_text(encoding="utf-8").splitlines():
        linha = linha.strip()
        if linha and not linha.startswith("#") and normalizar(linha):
            termos.append(normalizar(linha))
    return termos


def compilar(termos: list[str]) -> list[tuple[str, re.Pattern]]:
    return [(t, re.compile(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])")) for t in termos]


# Para editais que citam uma plataforma da lista principal, além das palavras
# de licenciamento também valem estas, pois o objeto costuma descrever a
# contratação como "solução", "plataforma", "renovação" etc.
CONTEXTO_EXTRA_MARCAS = [
    "software", "softwares", "plataforma", "solucao", "ferramenta", "saas", "nuvem",
    "renovacao", "ambiente", "business", "enterprise", "workplace", "usuarios",
]


RE_WHATSAPP = re.compile(r"(?<![a-z0-9])(whats ?app|wpp|zap)(?![a-z0-9])")


@dataclass
class Filtro:
    principais: list[tuple[str, re.Pattern]]
    gerais: list[tuple[str, re.Pattern]]
    contexto: list[tuple[str, re.Pattern]]
    contexto_marcas: list[tuple[str, re.Pattern]]
    exclusao: list[tuple[str, re.Pattern]]
    exclusao_media: list[tuple[str, re.Pattern]]
    whatsapp_contexto: list[tuple[str, re.Pattern]]
    candidatos: list[tuple[str, re.Pattern]]
    incluir_media: bool = True

    @classmethod
    def carregar(cls, incluir_media: bool = True) -> "Filtro":
        contexto = ler_termos("termos_contexto.txt")
        return cls(
            compilar(ler_termos("termos_principais.txt")),
            compilar(ler_termos("termos_gerais.txt")),
            compilar(contexto),
            compilar(contexto + CONTEXTO_EXTRA_MARCAS),
            compilar(ler_termos("termos_exclusao.txt")),
            compilar(ler_termos("termos_exclusao_media.txt")),
            compilar(ler_termos("termos_whatsapp.txt")),
            compilar(ler_termos("termos_candidatos.txt")),
            incluir_media,
        )

    @staticmethod
    def _tem(padroes, texto: str) -> bool:
        return any(p.search(texto) for _, p in padroes)

    def avaliar(self, texto: str, candidatos: bool = False) -> tuple[str | None, list[str]]:
        """Retorna (prioridade, termos encontrados). Prioridade None = descartar.

        Com candidatos=True, editais de software/plataforma que não se encaixam nas
        listas de termos voltam como "CANDIDATO", para a análise por IA decidir."""
        texto = normalizar(texto)
        if self._tem(self.exclusao, texto):
            return None, []
        achados = [t for t, p in self.principais if p.search(texto)]
        if achados and self._tem(self.contexto_marcas, texto):
            return "ALTA", achados
        if RE_WHATSAPP.search(texto):
            # A empresa não fornece WhatsApp/WhatsApp Business: editais centrados
            # nele ficam de fora (os de plataformas da lista principal já saíram acima).
            return None, []
        if self.incluir_media and not self._tem(self.exclusao_media, texto):
            achados = [t for t, p in self.gerais if p.search(texto)]
            if achados and self._tem(self.contexto, texto):
                return "MÉDIA", achados
        if candidatos and self._tem(self.candidatos, texto):
            return "CANDIDATO", []
        return None, []


# ---------------------------------------------------------------------------
# Consulta ao PNCP
# ---------------------------------------------------------------------------

def requisitar(params: dict, tentativas: int = 6, api: str = API_PNCP) -> dict:
    url = f"{api}?{urllib.parse.urlencode(params)}"
    espera = 3
    for tentativa in range(1, tentativas + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={"Accept": "application/json", "User-Agent": "busca-de-editais/1.0"},
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                if resp.status == 204:
                    return {"data": [], "totalPaginas": 0}
                corpo = resp.read()
                return json.loads(corpo) if corpo.strip() else {"data": [], "totalPaginas": 0}
        except urllib.error.HTTPError as erro:
            if erro.code == 204:
                return {"data": [], "totalPaginas": 0}
            if erro.code not in (429, 500, 502, 503, 504) or tentativa == tentativas:
                raise
            if erro.code == 429 and (erro.headers.get("Retry-After") or "").isdigit():
                espera = max(espera, int(erro.headers["Retry-After"]))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ConnectionError):
            if tentativa == tentativas:
                raise
        time.sleep(espera)
        espera = min(espera * 2, 60)
    raise RuntimeError("inalcançável")


def _consulta(codigo: str, chave: str, pagina: int) -> tuple[dict, str]:
    """Parâmetros e endereço da consulta. chave = dia (AAAAMMDD) ou ABERTOS."""
    if chave == ABERTOS:
        limite = (datetime.now(FUSO_BRASILIA) + timedelta(days=365)).strftime("%Y%m%d")
        params = {"dataFinal": limite, "codigoModalidadeContratacao": codigo}
        api = API_PNCP_ABERTOS
    else:
        params = {"dataInicial": chave, "dataFinal": chave, "codigoModalidadeContratacao": codigo}
        api = API_PNCP
    params.update(pagina=pagina, tamanhoPagina=TAMANHO_PAGINA)
    return params, api


def buscar_todas(modalidades: dict, dias: list[str], prazo: float,
                 trabalhadores: int = 4) -> tuple[dict[str, list[dict]], list[str]]:
    """Baixa, em paralelo, todas as páginas de cada modalidade em cada dia
    (ou, com dias=[ABERTOS], todas as contratações com proposta em aberto).

    Divide a consulta por dia para que cada busca tenha poucas páginas e para
    que as páginas possam ser baixadas simultaneamente. Para quando o tempo
    limite (prazo, em time.monotonic) é atingido, devolvendo o que já obteve.
    Retorna (itens por modalidade, lista de avisos de erro).
    """
    itens: dict[str, list[dict]] = {c: [] for c in modalidades}
    falhas: list[tuple[str, str, int]] = []
    puladas: dict[str, int] = {c: 0 for c in modalidades}

    def baixar(codigo: str, dia: str, pagina: int):
        if time.monotonic() > prazo:
            return codigo, dia, pagina, None, "tempo"
        try:
            params, api = _consulta(codigo, dia, pagina)
            return codigo, dia, pagina, requisitar(params, api=api), None
        except Exception as erro:  # noqa: BLE001
            return codigo, dia, pagina, None, str(erro)

    def registrar(resultado) -> None:
        codigo, dia, pagina, resposta, erro = resultado
        if erro == "tempo":
            puladas[codigo] += 1
        elif erro:
            falhas.append((codigo, dia, pagina))
            print(f"  [falha] {modalidades[codigo]} {dia} pág. {pagina}: {erro}", flush=True)
        else:
            itens[codigo].extend(resposta.get("data") or [])

    with ThreadPoolExecutor(max_workers=trabalhadores) as pool:
        # 1ª fase: primeira página de cada (modalidade, dia) — revela o total de páginas.
        restantes = []
        futuros = [pool.submit(baixar, c, d, 1) for c in modalidades for d in dias]
        for futuro in as_completed(futuros):
            resultado = futuro.result()
            registrar(resultado)
            codigo, dia, _, resposta, _ = resultado
            if resposta:
                total = resposta.get("totalPaginas") or 0
                restantes += [(codigo, dia, p) for p in range(2, total + 1)]
        print(f"Primeiras páginas concluídas; faltam {len(restantes)} páginas.", flush=True)

        # 2ª fase: demais páginas.
        futuros = [pool.submit(baixar, *t) for t in restantes]
        for n, futuro in enumerate(as_completed(futuros), 1):
            registrar(futuro.result())
            if n % 200 == 0:
                print(f"  {n}/{len(futuros)} páginas baixadas", flush=True)

    # 3ª fase: nova tentativa, mais devagar, das páginas que falharam (ex.: limite de
    # requisições do PNCP). Páginas 1 que falharem aqui não revelam páginas seguintes.
    if falhas:
        pendentes, falhas[:] = list(falhas), []
        print(f"Tentando novamente {len(pendentes)} página(s) que falharam...", flush=True)
        time.sleep(30)
        with ThreadPoolExecutor(max_workers=2) as pool:
            for resultado in pool.map(lambda t: baixar(*t), pendentes):
                registrar(resultado)
                codigo, dia, pagina, resposta, _ = resultado
                if resposta and pagina == 1:
                    total = resposta.get("totalPaginas") or 0
                    for extra in pool.map(lambda p: baixar(codigo, dia, p), range(2, total + 1)):
                        registrar(extra)

    avisos = []
    for codigo, nome in modalidades.items():
        n_falhas = sum(1 for c, _, _ in falhas if c == codigo)
        if n_falhas:
            avisos.append(f"{nome}: {n_falhas} página(s) não puderam ser baixadas")
        if puladas[codigo]:
            avisos.append(f"{nome}: {puladas[codigo]} página(s) não consultadas por limite de tempo "
                          f"(consulte um período menor)")
    return itens, avisos


# ---------------------------------------------------------------------------
# Montagem dos resultados
# ---------------------------------------------------------------------------

@dataclass
class Edital:
    id: str
    prioridade: str
    termos: list[str]
    orgao: str
    unidade: str
    uf: str
    municipio: str
    modalidade: str
    objeto: str
    informacao: str
    valor: float | None
    publicacao: str
    abertura: str
    encerramento: str
    link_pncp: str
    link_origem: str
    extras: dict = field(default_factory=dict)


def extrair(item: dict, prioridade: str, termos: list[str]) -> Edital:
    orgao = item.get("orgaoEntidade") or {}
    unidade = item.get("unidadeOrgao") or {}
    cnpj = orgao.get("cnpj", "")
    ano = item.get("anoCompra", "")
    seq = item.get("sequencialCompra", "")
    return Edital(
        id=item.get("numeroControlePNCP") or f"{cnpj}-{ano}-{seq}",
        prioridade=prioridade,
        termos=termos,
        orgao=orgao.get("razaoSocial", "").strip(),
        unidade=(unidade.get("nomeUnidade") or "").strip(),
        uf=unidade.get("ufSigla", ""),
        municipio=unidade.get("municipioNome", ""),
        modalidade=item.get("modalidadeNome", ""),
        objeto=(item.get("objetoCompra") or "").strip(),
        informacao=(item.get("informacaoComplementar") or "").strip(),
        valor=item.get("valorTotalEstimado"),
        publicacao=item.get("dataPublicacaoPncp") or "",
        abertura=item.get("dataAberturaProposta") or "",
        encerramento=item.get("dataEncerramentoProposta") or "",
        link_pncp=f"https://pncp.gov.br/app/editais/{cnpj}/{ano}/{seq}" if cnpj else "",
        link_origem=item.get("linkSistemaOrigem") or "",
    )


def fmt_data(valor: str) -> str:
    if not valor:
        return "—"
    try:
        return datetime.fromisoformat(valor.replace("Z", "")).strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return valor


def fmt_valor(valor) -> str:
    if valor in (None, "", 0):
        return "não informado / sigiloso"
    texto = f"{float(valor):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {texto}"


def ordenar(editais: list[Edital]) -> list[Edital]:
    return sorted(editais, key=lambda e: (e.prioridade != "ALTA", e.encerramento or "9999"))


def encerrado(edital: Edital, agora: datetime) -> bool:
    """True se o prazo de propostas já passou (datas do PNCP são de Brasília)."""
    if not edital.encerramento:
        return False
    try:
        fim = datetime.fromisoformat(edital.encerramento.replace("Z", ""))
    except ValueError:
        return False
    return fim < agora.replace(tzinfo=None)


def agrupar(editais: list[Edital]):
    """Separa em (seções com prazo aberto, contratações diretas, descartados pela análise)."""
    editais = ordenar(editais)
    secoes = {chave: [] for chave, _, _ in SECOES}
    diretas, descartados = [], []
    for e in editais:
        if e.extras.get("descartado"):
            descartados.append(e)
        elif not e.encerramento:
            diretas.append(e)
        elif e.prioridade in secoes:
            secoes[e.prioridade].append(e)
    return secoes, diretas, descartados


SECOES = [
    ("ALTA", "🔴 Prioridade alta — plataformas que já fornecemos", "#c0392b"),
    ("WHATSAPP", "🟢 WhatsApp — automação, robôs e IA para WhatsApp", "#1e9e57"),
    ("OUTRAS", "🔵 Outras plataformas e softwares identificados pela análise", "#2e6fd8"),
    ("MÉDIA", "🟡 Prioridade média — licenças de ferramentas da nossa área", "#d4a017"),
]
TITULO_DIRETAS = "⚪ Contratações diretas, sem prazo de proposta (acompanhamento de mercado)"
EXPLICA_DIRETAS = ("Dispensas/inexigibilidades publicadas sem disputa aberta: normalmente o órgão já "
                   "escolheu o fornecedor. Servem para saber quem compra o quê e a que preço.")
TITULO_DESCARTADOS = "⚫ Analisados e descartados (fora do perfil)"

ROTULO_AQUISICAO = {
    "compra_direta_online": "compra direta no site do fabricante",
    "exige_parceiro_ou_revenda": "só via parceiro/revenda autorizada",
    "sob_medida_ou_implantacao": "sistema sob medida / com implantação",
    "indefinido": "não identificado",
}
ROTULO_PAGAMENTO = {
    "integral_a_vista": "💰 à vista / valor integral",
    "mensal": "📅 mensal (parcelado)",
    "parcelado_outro": "parcelado (outra periodicidade)",
    "por_demanda": "conforme demanda / ativação",
    "nao_informado": "não informado no edital",
}


def texto_pagamento(e: Edital) -> str:
    """Forma de pagamento identificada na análise, para mostrar junto do prazo e do valor."""
    a = e.extras.get("analise")
    if not a:
        return "não verificado"
    if not a.get("ia") and a.get("detalhe_pagamento"):
        return a["detalhe_pagamento"][:400]
    texto = ROTULO_PAGAMENTO.get(a.get("forma_pagamento"), "não informado no edital")
    if a.get("detalhe_pagamento"):
        texto += f" — {a['detalhe_pagamento'][:300]}"
    return texto


ROTULO_AUTORIZADO = {
    "sim": "⚠️ EXIGIDO",
    "nao_mencionado": "não mencionado no edital",
    "nao_foi_possivel_ler": "não verificado (edital não pôde ser lido)",
}
ROTULO_RECOMENDACAO = {"disputar": "✅ DISPUTAR", "avaliar": "🔎 AVALIAR", "descartar": "❌ DESCARTAR"}


FONTES = "PNCP, Sebrae (Canal do Fornecedor) e diários oficiais municipais (Querido Diário)"
TITULO_AVISOS = "📰 Avisos de licitação em diários oficiais municipais (Querido Diário)"
EXPLICA_AVISOS = ("Avisos de disputa aberta, publicados no diário oficial de prefeituras, que citam "
                  "plataformas da nossa área. Podem ainda não estar no PNCP: confira prazo e valor no "
                  "diário.")
TITULO_MERCADO_DIARIOS = "📒 Contratações já feitas, publicadas em diários oficiais (acompanhamento de mercado)"
EXPLICA_MERCADO_DIARIOS = ("Extratos de contrato, atas e resultados que citam plataformas da nossa área: "
                           "mostram quem compra, de quem e por quanto.")
SECOES_DIARIOS = [("aviso", TITULO_AVISOS, EXPLICA_AVISOS),
                  ("mercado", TITULO_MERCADO_DIARIOS, EXPLICA_MERCADO_DIARIOS)]


def nome_fonte(e: Edital) -> str:
    return "Sebrae" if e.extras.get("fonte") == "sebrae" else "PNCP"


def link_edital(e: Edital) -> tuple[str, str]:
    """(rótulo, endereço) do edital na fonte de origem."""
    if e.link_pncp:
        return "PNCP", e.link_pncp
    if e.link_origem:
        return nome_fonte(e), e.link_origem
    return "", ""


def total_acionavel(secoes) -> int:
    return sum(len(g) for g in secoes.values())


def carregar_parceiros() -> list[tuple[str, list[re.Pattern]]]:
    """config/parceiros.txt -> [(fabricante, padrões dos termos)]."""
    caminho = CONFIG / "parceiros.txt"
    if not caminho.exists():
        return []
    parceiros = []
    for linha in caminho.read_text(encoding="utf-8").splitlines():
        if linha.strip().startswith("#") or ":" not in linha:
            continue
        nome, termos = linha.split(":", 1)
        termos = [normalizar(t) for t in termos.split(",") if normalizar(t)]
        parceiros.append((nome.strip(), [p for _, p in compilar(termos)]))
    return parceiros


PARCEIROS = carregar_parceiros()


def parceiro_do_edital(e: Edital) -> str:
    """Nome do fabricante parceiro cujo produto o edital pede ('' se nenhum)."""
    a = e.extras.get("analise") or {}
    texto = normalizar(" ".join([a.get("produto", ""), a.get("fabricante", ""),
                                 e.objeto, " ".join(e.termos)]))
    for nome, padroes in PARCEIROS:
        if any(p.search(texto) for p in padroes):
            return nome
    return ""


def linhas_analise(e: Edital) -> list[str]:
    """Linhas (texto simples, com **negrito** markdown) da análise de um edital."""
    a = e.extras.get("analise")
    if not a:
        return []
    linhas = []
    if a.get("ia"):
        produto = a.get("produto") or "não identificado"
        if a.get("fabricante"):
            produto += f" ({a['fabricante']})"
        linhas.append(f"**Análise:** {ROTULO_RECOMENDACAO.get(a.get('recomendacao'), '')} · "
                      f"Produto: {produto} · Aquisição: "
                      f"{ROTULO_AQUISICAO.get(a.get('modo_aquisicao'), 'não identificado')}")
    autorizado = ROTULO_AUTORIZADO.get(a.get("exige_fornecedor_autorizado"), "não verificado")
    parceiro = parceiro_do_edital(e)
    if a.get("exige_fornecedor_autorizado") == "sim" and parceiro:
        autorizado = f"exigido — ✅ somos parceiros {parceiro} (separar a comprovação da parceria)"
    linhas.append("**Fornecedor autorizado:** " + autorizado)
    if a.get("trecho_exigencia"):
        linhas.append(f"**Trecho do edital:** “{a['trecho_exigencia'][:400]}”")
    if a.get("servicos_exigidos"):
        linhas.append(f"**Serviços exigidos além da licença:** {a['servicos_exigidos']}")
    if a.get("justificativa"):
        linhas.append(f"**Observação:** {a['justificativa']}")
    return linhas


def resumo(secoes, diretas, total_analisado) -> str:
    partes = [f"{len(g)} {SECOES_CURTO[k]}" for k, g in secoes.items() if g]
    return (f"Contratações analisadas: **{total_analisado}** · Editais novos com proposta aberta: "
            f"**{total_acionavel(secoes)}**" + (f" ({', '.join(partes)})" if partes else "")
            + f" · Contratações diretas: **{len(diretas)}**")


SECOES_CURTO = {"ALTA": "prioridade alta", "WHATSAPP": "WhatsApp", "OUTRAS": "outras plataformas",
                "MÉDIA": "prioridade média"}


def relatorio_markdown(editais, hoje, periodo, erros, total_analisado, notas=(), avisos=()) -> str:
    secoes, diretas, descartados = agrupar(editais)
    linhas = [
        f"# Novos editais — {hoje:%d/%m/%Y}",
        "",
        f"Consulta: **{periodo}** · Fontes: {FONTES}  ",
        resumo(secoes, diretas, total_analisado),
        "",
    ]
    if erros:
        linhas += ["> ⚠️ **Atenção:** algumas consultas falharam e o relatório pode estar incompleto:"]
        linhas += [f"> - {erro}" for erro in erros]
        linhas.append("")
    for nota in notas:
        linhas += [f"> ℹ️ {nota}", ""]
    if not total_acionavel(secoes) and not any(a.get("tipo") == "aviso" for a in avisos):
        linhas += ["Nenhum edital novo com proposta aberta na nossa área foi encontrado hoje.", ""]
    for chave, titulo, _ in SECOES:
        grupo = secoes[chave]
        if not grupo:
            continue
        linhas += [f"## {titulo}", ""]
        for n, e in enumerate(grupo, 1):
            local = " / ".join(p for p in (e.municipio, e.uf) if p)
            linhas += [
                f"### {n}. {e.orgao} ({local})",
                "",
                f"**Objeto:** {e.objeto}",
                "",
            ]
            analise_md = linhas_analise(e)
            if analise_md:
                linhas += [f"- {l}" for l in analise_md]
            linhas += [
                f"- **Propostas até:** **{fmt_data(e.encerramento)}** (abertura {fmt_data(e.abertura)})",
                f"- **Modalidade:** {e.modalidade}",
                f"- **Unidade:** {e.unidade or '—'}",
                f"- **Valor estimado:** {fmt_valor(e.valor)}",
                f"- **Forma de pagamento:** {texto_pagamento(e)}",
                f"- **Publicado em:** {fmt_data(e.publicacao)}",
            ]
            if e.termos:
                linhas.append(f"- **Termos encontrados:** {', '.join(e.termos)}")
            if e.extras.get("fonte") == "sebrae":
                linhas += ["- **Fonte:** Sebrae (Canal do Fornecedor)",
                           f"- **Edital no portal do Sebrae:** {e.link_origem}",
                           f"- **Local da disputa:** {e.extras.get('local_disputa') or '—'}"]
            else:
                linhas.append(f"- **Nº PNCP:** `{e.id}`")
                if e.link_pncp:
                    linhas.append(f"- **Edital no PNCP:** {e.link_pncp}")
                if e.link_origem:
                    linhas.append(f"- **Portal de origem (onde se envia a proposta):** {e.link_origem}")
            linhas.append("")
    if diretas:
        linhas += [f"## {TITULO_DIRETAS}", "", EXPLICA_DIRETAS, ""]
        for e in diretas:
            local = " / ".join(p for p in (e.municipio, e.uf) if p)
            rotulo, url = link_edital(e)
            link = f" — [{rotulo}]({url})" if url else ""
            linhas.append(f"- **{e.orgao}** ({local}) · {e.modalidade} · {fmt_valor(e.valor)} · "
                          f"{e.objeto[:220]}{'…' if len(e.objeto) > 220 else ''}{link}")
        linhas.append("")
    if descartados:
        linhas += [f"## {TITULO_DESCARTADOS}", "",
                   "Editais de software/plataforma que a análise considerou fora do perfil. "
                   "Confira se algum deveria ter entrado.", ""]
        for e in descartados[:40]:
            motivo = e.extras.get("motivo_descarte", "")
            rotulo, url = link_edital(e)
            link = f" — [{rotulo}]({url})" if url else ""
            linhas.append(f"- **{e.orgao}** ({e.uf}) · {e.objeto[:160]}{'…' if len(e.objeto) > 160 else ''}"
                          f" · _{motivo}_{link}")
        if len(descartados) > 40:
            linhas.append(f"- … e mais {len(descartados) - 40}.")
        linhas.append("")
    for tipo, titulo, explica in SECOES_DIARIOS:
        grupo = [a for a in avisos if a.get("tipo", "aviso") == tipo]
        if not grupo:
            continue
        linhas += [f"## {titulo}", "", explica, ""]
        for a in grupo:
            linhas.append(f"- **{a['municipio']} / {a['uf']}** · diário de {fmt_data(a['data'])[:10]} · "
                          f"{', '.join(a['termos'])} · “{a['trecho'][:500]}” — [ver diário]({a['url']})")
        linhas.append("")
    return "\n".join(linhas).rstrip() + "\n"


def _md_inline_html(texto: str) -> str:
    texto = html.escape(texto)
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", texto)


def relatorio_html(editais, hoje, periodo, erros, total_analisado, notas=(), avisos=()) -> str:
    esc = html.escape
    secoes, diretas, descartados = agrupar(editais)
    resumo_html = _md_inline_html(resumo(secoes, diretas, total_analisado))
    partes = [
        "<html><body style=\"font-family:Arial,Helvetica,sans-serif;color:#222;max-width:820px\">",
        f"<h2>Novos editais — {hoje:%d/%m/%Y}</h2>",
        f"<p>Consulta: <b>{esc(periodo)}</b> · Fontes: {esc(FONTES)}<br>{resumo_html}</p>",
    ]
    if erros:
        partes.append("<p style=\"background:#fff4e5;padding:8px;border-left:4px solid #f0a020\">"
                      "<b>Atenção:</b> algumas consultas falharam e o relatório pode estar incompleto:<br>"
                      + "<br>".join(esc(e) for e in erros) + "</p>")
    for nota in notas:
        partes.append(f"<p style=\"background:#eef4ff;padding:8px;border-left:4px solid #2e6fd8;"
                      f"font-size:13px\">{esc(nota)}</p>")
    if not total_acionavel(secoes) and not any(a.get("tipo") == "aviso" for a in avisos):
        partes.append("<p>Nenhum edital novo com proposta aberta na nossa área foi encontrado hoje.</p>")
    for chave, titulo, cor in SECOES:
        grupo = secoes[chave]
        if not grupo:
            continue
        partes.append(f"<h3 style=\"margin-top:28px\">{esc(titulo)}</h3>")
        for e in grupo:
            local = " / ".join(p for p in (e.municipio, e.uf) if p)
            links = []
            if e.link_pncp:
                links.append(f"<a href=\"{esc(e.link_pncp)}\">Ver no PNCP</a>")
            if e.extras.get("fonte") == "sebrae":
                links.append(f"<a href=\"{esc(e.link_origem)}\">Edital no portal do Sebrae</a>")
            elif e.link_origem:
                links.append(f"<a href=\"{esc(e.link_origem)}\">Portal de origem (enviar proposta)</a>")
            analise_html = "".join(
                f"<div style=\"margin:3px 0\">{_md_inline_html(l)}</div>" for l in linhas_analise(e))
            if analise_html:
                analise_html = (f"<div style=\"background:#f6f8fb;padding:6px 10px;margin:6px 0;"
                                f"font-size:13px\">{analise_html}</div>")
            termos = (f"<tr><td><b>Termos</b></td><td>{esc(', '.join(e.termos))}</td></tr>"
                      if e.termos else "")
            partes.append(
                f"<div style=\"border:1px solid #ddd;border-left:5px solid {cor};padding:10px 14px;margin:14px 0\">"
                f"<div style=\"font-size:16px;font-weight:bold;margin:4px 0\">{esc(e.orgao)} ({esc(local)})</div>"
                f"<p style=\"margin:6px 0\"><b>Objeto:</b> {esc(e.objeto)}</p>"
                f"{analise_html}"
                f"<table style=\"font-size:14px\">"
                f"<tr><td><b>Propostas até</b></td><td><b style=\"color:{cor}\">{fmt_data(e.encerramento)}</b></td></tr>"
                f"<tr><td><b>Modalidade</b></td><td>{esc(e.modalidade)}</td></tr>"
                f"<tr><td><b>Valor estimado</b></td><td>{esc(fmt_valor(e.valor))}</td></tr>"
                f"<tr><td><b>Forma de pagamento</b></td><td>{esc(texto_pagamento(e))}</td></tr>"
                f"<tr><td><b>Publicado em</b></td><td>{fmt_data(e.publicacao)}</td></tr>"
                f"{termos}"
                + ("<tr><td><b>Fonte</b></td><td>Sebrae (Canal do Fornecedor)</td></tr>"
                   f"<tr><td><b>Local da disputa</b></td><td>{esc(e.extras.get('local_disputa') or '—')}</td></tr>"
                   if e.extras.get("fonte") == "sebrae" else
                   f"<tr><td><b>Nº PNCP</b></td><td>{esc(e.id)}</td></tr>") +
                f"</table><p style=\"margin:8px 0 0\">{' · '.join(links)}</p></div>"
            )
    if diretas:
        partes.append(f"<h3 style=\"margin-top:28px\">{esc(TITULO_DIRETAS)}</h3>"
                      f"<p style=\"font-size:13px;color:#555\">{esc(EXPLICA_DIRETAS)}</p><ul style=\"font-size:13px\">")
        for e in diretas:
            local = " / ".join(p for p in (e.municipio, e.uf) if p)
            rotulo, url = link_edital(e)
            link = f" — <a href=\"{esc(url)}\">{rotulo}</a>" if url else ""
            objeto = e.objeto[:220] + ("…" if len(e.objeto) > 220 else "")
            partes.append(f"<li><b>{esc(e.orgao)}</b> ({esc(local)}) · {esc(e.modalidade)} · "
                          f"{esc(fmt_valor(e.valor))} · {esc(objeto)}{link}</li>")
        partes.append("</ul>")
    if descartados:
        partes.append(f"<h3 style=\"margin-top:28px;color:#666\">{esc(TITULO_DESCARTADOS)}</h3>"
                      "<p style=\"font-size:13px;color:#555\">Editais de software/plataforma que a análise "
                      "considerou fora do perfil. Confira se algum deveria ter entrado.</p>"
                      "<ul style=\"font-size:12px;color:#555\">")
        for e in descartados[:40]:
            rotulo, url = link_edital(e)
            link = f" — <a href=\"{esc(url)}\">{rotulo}</a>" if url else ""
            objeto = e.objeto[:160] + ("…" if len(e.objeto) > 160 else "")
            partes.append(f"<li><b>{esc(e.orgao)}</b> ({esc(e.uf)}) · {esc(objeto)} · "
                          f"<i>{esc(e.extras.get('motivo_descarte', ''))}</i>{link}</li>")
        if len(descartados) > 40:
            partes.append(f"<li>… e mais {len(descartados) - 40}.</li>")
        partes.append("</ul>")
    for tipo, titulo, explica in SECOES_DIARIOS:
        grupo = [a for a in avisos if a.get("tipo", "aviso") == tipo]
        if not grupo:
            continue
        partes.append(f"<h3 style=\"margin-top:28px\">{esc(titulo)}</h3>"
                      f"<p style=\"font-size:13px;color:#555\">{esc(explica)}</p><ul style=\"font-size:13px\">")
        for a in grupo:
            partes.append(f"<li><b>{esc(a['municipio'])} / {esc(a['uf'])}</b> · diário de "
                          f"{fmt_data(a['data'])[:10]} · {esc(', '.join(a['termos']))} · "
                          f"“{esc(a['trecho'][:500])}” — <a href=\"{esc(a['url'])}\">ver diário</a></li>")
        partes.append("</ul>")
    partes.append(f"<p style=\"font-size:12px;color:#777\">Relatório gerado automaticamente. "
                  f"Fontes: {esc(FONTES)}.</p></body></html>")
    return "\n".join(partes)


def enviar_email(assunto: str, corpo_html: str, corpo_texto: str) -> bool:
    host = os.environ.get("SMTP_HOST")
    usuario = os.environ.get("SMTP_USUARIO")
    senha = os.environ.get("SMTP_SENHA")
    destino = os.environ.get("EMAIL_DESTINO")
    if not all((host, usuario, senha, destino)):
        print("E-mail não configurado (segredos SMTP ausentes) — envio ignorado.")
        return False
    porta = int(os.environ.get("SMTP_PORTA") or 465)
    msg = MIMEMultipart("alternative")
    msg["Subject"] = assunto
    msg["From"] = usuario
    destinatarios = [d.strip() for d in destino.split(",") if d.strip()]
    msg["To"] = ", ".join(destinatarios)
    msg.attach(MIMEText(corpo_texto, "plain", "utf-8"))
    msg.attach(MIMEText(corpo_html, "html", "utf-8"))
    # O Gmail às vezes derruba a conexão (ex.: "Connection unexpectedly closed"):
    # tenta algumas vezes, alternando entre SSL (465) e STARTTLS (587).
    portas = [porta, 587 if porta == 465 else 465]
    tentativas = 4
    for tentativa in range(1, tentativas + 1):
        porta_atual = portas[(tentativa - 1) % 2]
        etapa = "conexão"
        try:
            if porta_atual == 465:
                smtp = smtplib.SMTP_SSL(host, porta_atual, timeout=60)
            else:
                smtp = smtplib.SMTP(host, porta_atual, timeout=60)
            with smtp:
                if porta_atual != 465:
                    etapa = "starttls"
                    smtp.starttls()
                etapa = "login"
                smtp.login(usuario, senha)
                etapa = "envio"
                smtp.sendmail(usuario, destinatarios, msg.as_string())
            break
        except smtplib.SMTPAuthenticationError as erro:
            raise RuntimeError(
                "o Gmail recusou o usuário/senha de app (SMTP_USUARIO/SMTP_SENHA): "
                f"{erro}") from erro
        except (smtplib.SMTPException, OSError) as erro:
            print(f"  envio de e-mail falhou na etapa '{etapa}' (porta {porta_atual}): "
                  f"{type(erro).__name__}: {erro}", flush=True)
            if tentativa == tentativas:
                raise
            time.sleep(30 * tentativa)
    print(f"E-mail enviado para {msg['To']}.")
    return True


def markdown_para_html(md: str) -> str:
    """Conversão simples do relatório em Markdown para HTML (usada no reenvio)."""
    linhas = []
    for linha in md.splitlines():
        texto = html.escape(linha)
        texto = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", texto)
        texto = re.sub(r"`(.+?)`", r"\1", texto)
        texto = re.sub(r"\[(.+?)\]\((https?://[^)]+)\)", r'<a href="\2">\1</a>', texto)
        texto = re.sub(r"(?<![\"=>])(https?://\S+)", r'<a href="\1">\1</a>', texto)
        for nivel in (3, 2, 1):
            if linha.startswith("#" * nivel + " "):
                texto = f"<h{nivel + 1}>{texto[nivel + 1:]}</h{nivel + 1}>"
                break
        else:
            if linha.startswith("- "):
                texto = f"<li>{texto[2:]}</li>"
            elif linha.startswith("&gt; ") or texto.startswith("&gt; "):
                texto = f"<p style=\"color:#a05a00\">{texto[5:]}</p>"
            elif texto.strip():
                texto = f"<p>{texto}</p>"
        linhas.append(texto)
    return ("<html><body style=\"font-family:Arial,Helvetica,sans-serif;color:#222;max-width:820px\">"
            + "\n".join(linhas) + "</body></html>")


def reenviar(data: str) -> int:
    """Reenvia por e-mail o relatório salvo de uma data (AAAA-MM-DD)."""
    md_path = RELATORIOS / f"{data}.md"
    if not md_path.exists():
        print(f"[ERRO] relatório {md_path.name} não encontrado.", file=sys.stderr)
        return 1
    md = md_path.read_text(encoding="utf-8")
    html_path = RELATORIOS / f"{data}.html"
    htm = html_path.read_text(encoding="utf-8") if html_path.exists() else markdown_para_html(md)
    titulo = md.splitlines()[0].lstrip("# ").strip() if md else f"Editais {data}"
    try:
        enviar_email(f"{titulo} (reenvio)", htm, md)
    except Exception as erro:  # noqa: BLE001
        print(f"[ERRO] envio de e-mail: {erro}", file=sys.stderr)
        escrever_saida_github(email_falhou="true")
    return 0


# ---------------------------------------------------------------------------
# Execução
# ---------------------------------------------------------------------------

def carregar_vistos() -> dict:
    if ARQUIVO_VISTOS.exists():
        return json.loads(ARQUIVO_VISTOS.read_text(encoding="utf-8"))
    return {}


def salvar_vistos(vistos: dict, hoje: datetime) -> None:
    limite = (hoje - timedelta(days=DIAS_MEMORIA)).strftime("%Y-%m-%d")
    vistos = {k: v for k, v in vistos.items() if v >= limite}
    DADOS.mkdir(exist_ok=True)
    ARQUIVO_VISTOS.write_text(json.dumps(vistos, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
                              encoding="utf-8")


def escrever_saida_github(**valores) -> None:
    arquivo = os.environ.get("GITHUB_OUTPUT")
    if not arquivo:
        return
    with open(arquivo, "a", encoding="utf-8") as f:
        for chave, valor in valores.items():
            f.write(f"{chave}={valor}\n")


def analisar_editais(editais: list[Edital], conf: dict, usar_ia: bool,
                     abertos: bool) -> tuple[list[str], bool]:
    """Triagem por IA dos candidatos e análise detalhada (leitura do edital) dos
    editais com prazo aberto. Marca descartados/omitidos em extras e devolve
    (notas para o relatório, se a IA foi de fato usada)."""
    import analise

    notas: list[str] = []
    modelo = conf.get("modelo_ia", "claude-opus-5-5")
    limite = conf.get("max_analises_detalhadas_abertos" if abertos else "max_analises_detalhadas", 40)
    com_prazo = [e for e in editais if e.encerramento]

    # Candidatos sem prazo (contratações diretas) não entram no relatório.
    for e in editais:
        if e.prioridade == "CANDIDATO" and not e.encerramento:
            e.extras["omitir"] = True

    if usar_ia:
        triagem = [e for e in com_prazo if e.prioridade in ("CANDIDATO", "MÉDIA")]
        if triagem:
            print(f"Triagem por IA de {len(triagem)} edital(is)...", flush=True)
            relevantes = analise.triagem(
                [{"id": e.id, "objeto": f"{e.objeto} {e.informacao[:300]}"} for e in triagem],
                modelo, notas)
            if relevantes is None:
                usar_ia = False
            else:
                for e in triagem:
                    if e.id not in relevantes:
                        e.extras["omitir"] = True  # fora do perfil já na triagem
    if not usar_ia:
        for e in editais:
            if e.prioridade == "CANDIDATO":
                e.extras["omitir"] = True
        notas.append("Análise por IA desativada: cadastre o segredo ANTHROPIC_API_KEY no GitHub "
                     "para identificar outras plataformas e analisar cada edital. Por enquanto "
                     "a verificação de fornecedor autorizado é feita só por busca de termos.")

    ordem = {"ALTA": 0, "WHATSAPP": 1, "MÉDIA": 2, "CANDIDATO": 3}
    fila = sorted((e for e in com_prazo if not e.extras.get("omitir")),
                  key=lambda e: (ordem.get(e.prioridade, 9), e.encerramento))
    if len(fila) > limite:
        notas.append(f"{len(fila) - limite} edital(is) sem análise detalhada (limite diário de "
                     f"{limite}); aparecem sem o bloco de análise.")
    fila = fila[:limite]
    if fila:
        print(f"Analisando {len(fila)} edital(is) em detalhe...", flush=True)
        analise.analisar_varios(fila, modelo)

    for e in editais:
        a = e.extras.get("analise") or {}
        if a.get("ia") and a.get("recomendacao") == "descartar" and e.prioridade != "ALTA":
            e.extras["descartado"] = True
            e.extras["motivo_descarte"] = a.get("justificativa", "")
        elif e.prioridade == "CANDIDATO" or (e.prioridade == "MÉDIA" and a.get("ia")):
            e.prioridade = "OUTRAS"
    return notas, usar_ia


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dias", type=int, help="quantos dias para trás consultar")
    ap.add_argument("--sem-email", action="store_true", help="não enviar e-mail")
    ap.add_argument("--incluir-vistos", action="store_true",
                    help="incluir editais já informados em relatórios anteriores")
    ap.add_argument("--abertos", action="store_true",
                    help="buscar todos os editais com prazo de proposta ainda aberto, "
                         "independentemente da data de publicação (inclui já informados)")
    ap.add_argument("--reenviar", metavar="AAAA-MM-DD",
                    help="apenas reenviar por e-mail o relatório já salvo dessa data")
    ap.add_argument("--minutos", type=float,
                    help="tempo máximo de consulta ao PNCP, em minutos "
                         "(padrão: 40; 100 com --abertos)")
    args = ap.parse_args()
    if args.reenviar:
        return reenviar(args.reenviar)

    conf = json.loads((CONFIG / "configuracoes.json").read_text(encoding="utf-8"))
    filtro = Filtro.carregar(conf.get("incluir_prioridade_media", True))
    hoje = datetime.now(FUSO_BRASILIA)
    dias = args.dias if args.dias is not None else conf.get("dias_retroativos", 2)
    inicio = hoje - timedelta(days=dias)
    datas = [(inicio + timedelta(days=n)).strftime("%Y%m%d") for n in range(dias + 1)]
    periodo = f"publicados de {inicio:%d/%m/%Y} a {hoje:%d/%m/%Y}"
    if args.abertos:
        datas = [ABERTOS]
        periodo = f"todos os editais com proposta aberta em {hoje:%d/%m/%Y}"
        args.incluir_vistos = True
    print(f"Consultando: {periodo}...", flush=True)

    vistos = carregar_vistos()
    encontrados: dict[str, Edital] = {}
    usar_ia = bool(os.environ.get("ANTHROPIC_API_KEY"))
    minutos = args.minutos or (100 if args.abertos else 40)
    prazo = time.monotonic() + minutos * 60
    por_modalidade, erros = buscar_todas(conf["modalidades"], datas, prazo)
    total = 0
    for codigo, itens in por_modalidade.items():
        total += len(itens)
        print(f"{conf['modalidades'][codigo]}: {len(itens)} contratações publicadas", flush=True)
        for item in itens:
            texto = f"{item.get('objetoCompra') or ''} {item.get('informacaoComplementar') or ''}"
            prioridade, termos = filtro.avaliar(texto, candidatos=usar_ia)
            if not prioridade:
                continue
            edital = extrair(item, prioridade, termos)
            if encerrado(edital, hoje):
                continue
            if edital.id in vistos and not args.incluir_vistos:
                continue
            encontrados[edital.id] = edital
    falha_total = bool(erros) and total == 0

    # Outras fontes. Uma fonte fora do ar só gera aviso no relatório.
    import fontes
    falhas_fontes: list[str] = []
    itens_sebrae, erro = fontes.buscar_sebrae()
    if erro:
        falhas_fontes.append(erro)
    print(f"Sebrae: {len(itens_sebrae)} licitações em andamento", flush=True)
    total += len(itens_sebrae)
    for campos in itens_sebrae:
        prioridade, termos = filtro.avaliar(campos["objeto"], candidatos=usar_ia)
        if not prioridade:
            continue
        edital = Edital(prioridade=prioridade, termos=termos, **campos)
        if edital.id in vistos and not args.incluir_vistos:
            continue
        encontrados[edital.id] = edital

    avisos: list[dict] = []
    if not args.abertos:
        itens_qd, erro = fontes.buscar_querido_diario(
            ler_termos("termos_principais.txt"),
            inicio.strftime("%Y-%m-%d"), hoje.strftime("%Y-%m-%d"))
        if erro:
            falhas_fontes.append(erro)
        print(f"Querido Diário: {len(itens_qd)} trechos de avisos de licitação", flush=True)
        for a in itens_qd:
            prioridade, termos = filtro.avaliar(a["trecho"])
            if prioridade and a["id"] not in vistos:
                avisos.append({**a, "termos": termos})

    # O mesmo edital às vezes é publicado duas vezes no PNCP (números de controle
    # diferentes, mesmo órgão, objeto e prazo): mostra só um, mas registra ambos.
    unicos: dict[tuple, Edital] = {}
    duplicados: list[Edital] = []
    for e in encontrados.values():
        chave = (e.link_pncp.rsplit("/", 2)[0], normalizar(e.objeto), e.encerramento)
        if chave in unicos:
            duplicados.append(e)
        else:
            unicos[chave] = e
    editais = ordenar(list(unicos.values()))
    notas, usar_ia = analisar_editais(editais, conf, usar_ia, args.abertos)
    notas += [f"Fonte complementar não consultada hoje: {f}" for f in falhas_fontes]
    analisados_omitidos = [e for e in editais if e.extras.get("omitir")]
    editais = [e for e in editais if not e.extras.get("omitir")]
    md = relatorio_markdown(editais, hoje, periodo, erros, total, notas, avisos)
    htm = relatorio_html(editais, hoje, periodo, erros, total, notas, avisos)

    RELATORIOS.mkdir(exist_ok=True)
    # O levantamento de editais em aberto tem nome próprio para não sobrescrever o
    # relatório diário (cuja existência indica que a busca do dia já rodou).
    # Em falha total o relatório não recebe o nome do dia: assim os horários
    # reserva não consideram a busca de hoje como feita e tentam de novo.
    sufixo = "-abertos" if args.abertos else ("-falha" if falha_total else "")
    nome_relatorio = f"{hoje:%Y-%m-%d}{sufixo}.md"
    # Busca manual extra no mesmo dia: não sobrescreve o relatório já salvo.
    n = 2
    while (RELATORIOS / nome_relatorio).exists() and not args.abertos:
        nome_relatorio = f"{hoje:%Y-%m-%d}{sufixo}-{n}.md"
        n += 1
    (RELATORIOS / nome_relatorio).write_text(md, encoding="utf-8")
    (RELATORIOS / nome_relatorio.replace(".md", ".html")).write_text(htm, encoding="utf-8")
    corpo_issue = md if len(md) <= LIMITE_CORPO_ISSUE else (
        md[:LIMITE_CORPO_ISSUE] + f"\n\n… relatório truncado. Veja o arquivo completo em "
                                  f"`relatorios/{nome_relatorio}`.\n")
    (DADOS / "corpo_issue.md").parent.mkdir(exist_ok=True)
    (DADOS / "corpo_issue.md").write_text(corpo_issue, encoding="utf-8")

    secoes, _, _ = agrupar(editais)
    n_abertos = total_acionavel(secoes)
    detalhe = ", ".join(f"{len(g)} {SECOES_CURTO[k]}" for k, g in secoes.items() if g)
    assunto = (f"Editais {hoje:%d/%m/%Y}: {n_abertos} novo(s) com proposta aberta"
               + (f" ({detalhe})" if detalhe else ""))
    n_avisos = sum(1 for a in avisos if a.get("tipo") == "aviso")
    if n_avisos:
        assunto += f" + {n_avisos} aviso(s) de licitação em diários oficiais"
    if args.abertos:
        assunto = (f"Editais em aberto {hoje:%d/%m/%Y}: {n_abertos} com proposta aberta"
                   + (f" ({detalhe})" if detalhe else ""))
    if falha_total:
        assunto = f"Editais {hoje:%d/%m/%Y}: FALHA ao consultar o PNCP"

    tem_novidade = n_abertos > 0 or n_avisos > 0
    if not tem_novidade and not falha_total:
        # E-mail enviado mesmo assim, para confirmar que a busca rodou.
        assunto = (f"Editais {hoje:%d/%m/%Y}: nenhum edital novo hoje "
                   f"(busca concluída, {total} contratações analisadas)")
    if erros and not falha_total:
        assunto += " — ATENÇÃO: busca incompleta"
    email_falhou = False
    if not args.sem_email:
        try:
            enviar_email(assunto, htm, md)
        except Exception as erro:  # noqa: BLE001
            print(f"[ERRO] envio de e-mail: {erro}", file=sys.stderr)
            email_falhou = True

    # Candidatos descartados na triagem também ficam registrados (não são
    # reanalisados amanhã); os sem análise por falta de IA não.
    triados = [e for e in analisados_omitidos if usar_ia and e.encerramento]
    for e in editais + duplicados + triados:
        vistos.setdefault(e.id, hoje.strftime("%Y-%m-%d"))
    for a in avisos:
        vistos.setdefault(a["id"], hoje.strftime("%Y-%m-%d"))
    salvar_vistos(vistos, hoje)

    escrever_saida_github(email_falhou="true" if email_falhou else "false")
    escrever_saida_github(assunto=assunto, quantidade=n_abertos,
                          publicar="true" if tem_novidade or falha_total else "false")
    print(assunto)
    # Falha total na consulta: sinaliza erro para o GitHub avisar.
    return 1 if falha_total else 0


if __name__ == "__main__":
    sys.exit(main())
