"""
Alertas de apartamento -> Telegram
Lê as buscas filtradas listadas em buscas.txt, encontra os anúncios
e envia no Telegram cada anúncio que ainda não foi visto.
Roda no GitHub Actions (ver .github/workflows/alertas.yml).
"""

import json
import os
import random
import re
import sys
import time
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

# ===================== CONFIGURAÇÃO (pode editar) =====================

# Sites que só mostram os anúncios com navegador de verdade (JavaScript)
SITES_COM_NAVEGADOR = [
    # quintoandar.com.br entrega a página pronta; se vier vazia, o bot usa o navegador sozinho
    "zapimoveis.com.br",
    "vivareal.com.br",
    "imovelweb.com.br",
]

# Palavras que, se aparecerem no link ou no card, fazem o anúncio ser ignorado
IGNORAR = ["lançamento", "lancamento", "comercial", "sala-comercial", "galpao", "terreno"]

# Metragem mínima em m² (0 = sem filtro). Vale para todos os sites.
AREA_MINIMA = 70

# Se o anúncio não mostrar a metragem: True = avisa mesmo assim (com observação); False = descarta
AVISAR_SEM_METRAGEM = True

# Ignora anúncios de VENDA (link com "venda" sem "alug"/"loca") e imóveis
# que também têm preço de venda no card (só interessa quem é exclusivamente aluguel)
IGNORAR_VENDA = True

# Máximo de mensagens por execução (evita enxurrada)
MAX_MENSAGENS = 30

# Avisa que um site está bloqueando só se NENHUMA busca dele abrir por este número de horas.
# (O VivaReal bloqueia e libera o tempo todo; com isso o aviso não fica piscando.)
AVISAR_APOS_HORAS = 12

# ======================================================================

ARQ_BUSCAS = "buscas.txt"
ARQ_VISTOS = "vistos.json"

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
MODO_TESTE = os.environ.get("MODO_TESTE", "false").lower() == "true"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# Trechos de caminho que indicam página de anúncio
PADRAO_ANUNCIO = re.compile(
    r"(imovel|imoveis|propriedade|apartamento|anuncio|detalhe|codigo|ficha|ref)",
    re.I,
)
# Trechos de caminho que indicam página de busca/listagem (não é anúncio)
PADRAO_NAO_ANUNCIO = re.compile(
    r"(busca|buscar|search|/mapa|favorit|selecionados|login|cadastr|contato|blog|"
    r"quantidade-|ordem-|resultado-|valor-max|valor-min)",
    re.I,
)
PADRAO_PRECO = re.compile(r"R\$\s?[\d\.]+(?:,\d{2})?")
PADRAO_AREA = r"(\d{2,4}(?:[.,]\d{1,2})?)\s?(?:m²|m2|m\^2|metros)"


def reais(txt):
    return float(re.sub(r"[^\d,]", "", txt).split(",")[0] or 0)


def valores_card(card):
    return [reais(x) for x in PADRAO_PRECO.findall(card)]


def tem_preco_de_venda(card):
    """Imóvel anunciado também para venda: palavra 'venda' no card ou valor >= R$ 100 mil."""
    if re.search(r"\bvenda\b|\bà venda\b|\bcomprar\b", card, re.I):
        return True
    return any(v >= 100000 for v in valores_card(card))


# Formato do QuintoAndar: "R$ 2.700 aluguel R$ 4.304 total"
PADRAO_ALUGUEL_TOTAL = re.compile(r"(R\$\s?[\d\.]+)\s*aluguel\s*(R\$\s?[\d\.]+)\s*total", re.I)


def aluguel_do_anuncio(card):
    m = PADRAO_ALUGUEL_TOTAL.search(card)
    if m:
        return reais(m.group(1))
    m = re.search(r"(?:aluguel|loca[çc][ãa]o)\D{0,12}(R\$\s?[\d\.]+)", card, re.I)
    if m:
        return reais(m.group(1))
    v = [x for x in valores_card(card) if 300 <= x < 100000]
    return v[0] if v else None


def total_do_anuncio(card):
    m = PADRAO_ALUGUEL_TOTAL.search(card)
    if m:
        return reais(m.group(2))
    m = re.search(r"total\D{0,12}(R\$\s?[\d\.]+)", card, re.I)
    if m:
        return reais(m.group(1))
    v = [x for x in valores_card(card) if x < 100000]
    return sum(dict.fromkeys(v)) if v else None


def numero_antes(padrao, card, link):
    m = re.search(r"(\d+)\s*(?:" + padrao + ")", card, re.I) or \
        re.search(r"(\d+)-?(?:" + padrao + ")", link.lower())
    return int(m.group(1)) if m else None


def quartos_do_anuncio(card, link):
    return numero_antes(r"quartos?|dormit\w*|dorms?\b|dormi\w*", card, link)


def vagas_do_anuncio(card, link):
    if re.search(r"sem vaga", card, re.I):
        return 0
    return numero_antes(r"vagas?", card, link)


def passa_filtros(card, link, filtros):
    """Valor desconhecido nunca reprova: na dúvida, o anúncio é enviado."""
    area_min = filtros.get("area_min", AREA_MINIMA)
    area = area_do_anuncio(card, link)
    if area_min and area is not None and area < area_min:
        return False
    if area_min and area is None and not AVISAR_SEM_METRAGEM:
        return False
    checagens = [
        ("aluguel_max", aluguel_do_anuncio(card), lambda v, lim: v <= lim),
        ("total_max", total_do_anuncio(card), lambda v, lim: v <= lim),
        ("quartos_min", quartos_do_anuncio(card, link), lambda v, lim: v >= lim),
        ("vagas_min", vagas_do_anuncio(card, link), lambda v, lim: v >= lim),
    ]
    if filtros.get("link_contem") and filtros["link_contem"] not in link.lower():
        return False
    for nome, valor, ok in checagens:
        if nome in filtros and valor is not None and not ok(valor, filtros[nome]):
            return False
    return True


def area_do_anuncio(card, link):
    """Retorna a metragem (m²) do anúncio, ou None se não achar.
    Prefere a área útil/privativa; senão usa a primeira que aparecer no card; senão a do link."""
    def num(x):
        return float(x.replace(".", "").replace(",", ".")) if "," in x else float(x)
    m = re.search(r"(?:útil|util|privativa)[^\d]{0,15}" + PADRAO_AREA, card, re.I) or \
        re.search(PADRAO_AREA + r"\s?(?:de\s)?(?:área\s)?(?:útil|util|privativa)", card, re.I)
    if m:
        return num(m.group(1))
    m = re.search(PADRAO_AREA, card, re.I)
    if m:
        return num(m.group(1))
    m = re.search(r"[-_/](\d{2,4})-?m2(?:[-_/]|$)", link.lower())
    if m:
        return float(m.group(1))
    return None


# ---------------------------------------------------------------- utilidades

def ler_buscas():
    """Cada linha: URL  |  filtro=valor  |  filtro=valor ...
    Filtros aceitos: aluguel_max, total_max, quartos_min, vagas_min, area_min,
    link_contem (ex.: apartamento), paginas (ex.: 3 -> lê também ?pagina=2 e ?pagina=3)
    e pagina_param (nome do parâmetro de página no site, ex.: page; padrão: pagina)"""
    if not os.path.exists(ARQ_BUSCAS):
        return []
    buscas, ja = [], set()
    with open(ARQ_BUSCAS, encoding="utf-8") as f:
        for linha in f:
            linha = linha.strip()
            if not linha or linha.startswith("#") or not linha.startswith("http"):
                continue
            partes = [x.strip() for x in linha.split("|")]
            url, filtros = partes[0], {}
            for item in partes[1:]:
                if "=" in item:
                    k, v = item.split("=", 1)
                    k, v = k.strip().lower(), v.strip()
                    if k in ("link_contem", "pagina_param"):
                        filtros[k] = v.lower()
                        continue
                    try:
                        filtros[k] = float(v.replace(".", "").replace(",", "."))
                    except ValueError:
                        print("Filtro inválido ignorado:", item)
            if url not in ja:
                ja.add(url)
                buscas.append((url, filtros))
    return buscas


def carregar_estado():
    if os.path.exists(ARQ_VISTOS):
        try:
            with open(ARQ_VISTOS, encoding="utf-8") as f:
                dados = json.load(f)
                dados.setdefault("vistos", [])
                dados.setdefault("buscas_iniciadas", [])
                dados.setdefault("falhas", {})
                dados.setdefault("avisados", [])
                dados.setdefault("ultimo_ok_site", {})
                dados.setdefault("sites_avisados", [])
                return dados
        except Exception:
            pass
    return {"vistos": [], "buscas_iniciadas": [], "falhas": {}, "avisados": [],
            "ultimo_ok_site": {}, "sites_avisados": []}


def salvar_estado(estado):
    estado["vistos"] = estado["vistos"][-20000:]
    with open(ARQ_VISTOS, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False, indent=1)


def enviar_telegram(texto, previa=True):
    if not TOKEN or not CHAT_ID:
        print("[sem token] " + texto)
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": CHAT_ID,
                "text": texto,
                "parse_mode": "HTML",
                "disable_web_page_preview": "false" if previa else "true",
            },
            timeout=20,
        )
        if r.status_code == 429:
            espera = r.json().get("parameters", {}).get("retry_after", 5)
            time.sleep(espera + 1)
            return enviar_telegram(texto, previa)
        if not r.ok:
            print("Erro Telegram:", r.text)
    except Exception as e:
        print("Erro Telegram:", e)
    time.sleep(1.2)


def esc(t):
    return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def nome_site(url):
    host = urlparse(url).netloc.lower()
    return host.replace("www.", "")


def dominio_base(url):
    """imob.jaime.com.br -> jaime.com.br ; www.quintoandar.com.br -> quintoandar.com.br"""
    partes = nome_site(url).split(":")[0].split(".")
    n = 3 if len(partes) >= 3 and partes[-2] in ("com", "net", "org", "imb") else 2
    return ".".join(partes[-n:])


def mesmo_site(a, b):
    return dominio_base(a) == dominio_base(b)


def normalizar(url):
    p = urlparse(url)
    caminho = p.path.rstrip("/")
    return urlunparse((p.scheme, p.netloc.lower().replace("www.", ""), caminho, "", "", ""))


def precisa_navegador(url):
    return any(s in url for s in SITES_COM_NAVEGADOR)


# ------------------------------------------------------------ baixar páginas

SINAIS_BLOQUEIO = re.compile(
    r"cf-chl|just a moment|challenge-platform|captcha|access denied|acesso negado|"
    r"request blocked|px-block|attention required|are you a robot|perimeterx",
    re.I,
)
_ultimo_acesso = {}


def esperar_vez(url):
    """Espera alguns segundos entre acessos ao mesmo site, para não parecer robô."""
    dom = dominio_base(url)
    falta = _ultimo_acesso.get(dom, 0) + random.uniform(3, 6) - time.time()
    if falta > 0:
        time.sleep(falta)
    _ultimo_acesso[dom] = time.time()


def parece_bloqueio(html):
    return (not html) or len(html) < 3000 or bool(SINAIS_BLOQUEIO.search(html[:20000]))


def baixar_simples(url):
    """Retorna (html ou None, motivo)."""
    for tentativa in range(2):
        esperar_vez(url)
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            if r.status_code in (403, 429, 503) or (r.status_code < 400 and parece_bloqueio(r.text)):
                print(f"  bloqueado (HTTP {r.status_code}), tentativa {tentativa + 1}")
                time.sleep(8)
                continue
            if r.status_code >= 400:
                print(f"  HTTP {r.status_code}")
                return None, f"HTTP {r.status_code}"
            return r.text, "ok"
        except Exception as e:
            print("  erro:", e)
            time.sleep(5)
    return None, "bloqueado"


_navegador = {"pw": None, "browser": None, "contextos": {}}


def baixar_navegador(url):
    """Retorna (html ou None, motivo)."""
    for tentativa in range(2):
        esperar_vez(url)
        html = _baixar_navegador(url)
        if html and not parece_bloqueio(html):
            return html, "ok"
        titulo = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
        print(f"  navegador sem conteúdo útil, tentativa {tentativa + 1} "
              f"({len(html or '')} caracteres, título: {(titulo.group(1).strip()[:60] if titulo else '-')})")
        time.sleep(random.uniform(10, 20))
    return None, "bloqueado"


def _baixar_navegador(url):
    try:
        if _navegador["browser"] is None:
            from playwright.sync_api import sync_playwright
            _navegador["pw"] = sync_playwright().start()
            _navegador["browser"] = _navegador["pw"].chromium.launch(
                headless=True, args=["--disable-blink-features=AutomationControlled"]
            )
        # Um navegador "aberto" por site durante a rodada inteira: guarda os cookies,
        # como uma pessoa navegando, em vez de chegar sempre como visitante novo.
        dom = dominio_base(url)
        ctx = _navegador["contextos"].get(dom)
        if ctx is None:
            ctx = _navegador["browser"].new_context(
                user_agent=HEADERS["User-Agent"],
                locale="pt-BR",
                timezone_id="America/Sao_Paulo",
                viewport={"width": 1366, "height": 900},
            )
            ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
            _navegador["contextos"][dom] = ctx
            # passa primeiro pela página inicial, como alguém que entra no site
            try:
                inicio = ctx.new_page()
                inicio.goto(f"https://www.{dom}/", wait_until="domcontentloaded", timeout=45000)
                inicio.wait_for_timeout(random.randint(3000, 6000))
                inicio.mouse.wheel(0, 1200)
                inicio.wait_for_timeout(1500)
                inicio.close()
            except Exception as e:
                print("  erro ao abrir a página inicial:", e)
        pagina = ctx.new_page()
        pagina.goto(url, wait_until="domcontentloaded", timeout=60000)
        try:
            pagina.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        # rola a página para carregar mais anúncios
        for _ in range(6):
            pagina.mouse.wheel(0, 2500)
            pagina.wait_for_timeout(1200)
        html = pagina.content()
        pagina.close()
        return html
    except Exception as e:
        print("  erro navegador:", e)
        return None


def fechar_navegador():
    try:
        for ctx in _navegador["contextos"].values():
            ctx.close()
        _navegador["contextos"] = {}
        if _navegador["browser"]:
            _navegador["browser"].close()
            _navegador["browser"] = None
        if _navegador["pw"]:
            _navegador["pw"].stop()
    except Exception:
        pass


# ------------------------------------------------------------ extrair anúncios

def parece_anuncio(link, url_busca):
    p = urlparse(link)
    caminho = p.path
    if not mesmo_site(link, url_busca):
        return False
    if normalizar(link) == normalizar(url_busca):
        return False
    if PADRAO_NAO_ANUNCIO.search(caminho):
        return False
    if not PADRAO_ANUNCIO.search(caminho):
        return False
    # precisa ter um código/ID (3+ dígitos) no caminho
    if not re.search(r"\d{3,}|id-[a-z]*\d+", caminho, re.I):
        return False
    return True


def outros_anuncios_no_bloco(no, chave, url_busca):
    for x in no.find_all("a", href=True):
        l = urljoin(url_busca, x["href"].strip())
        if l.startswith("http") and parece_anuncio(l, url_busca) and normalizar(l) != chave:
            return True
    return False


def texto_do_card(a, chave, url_busca):
    """Sobe na árvore até achar o bloco do anúncio (com preço), sem invadir outro anúncio."""
    no = a
    melhor = a.get_text(" ", strip=True)
    for _ in range(7):
        if no.parent is None:
            break
        no = no.parent
        if outros_anuncios_no_bloco(no, chave, url_busca):
            break
        t = no.get_text(" ", strip=True)
        if len(t) > 900:
            break
        melhor = t
        if "R$" in t:
            break
    return re.sub(r"\s+", " ", melhor)


def titulo_do_link(a, link):
    for attr in ("title", "aria-label"):
        if a.get(attr):
            return a.get(attr).strip()
    t = a.get_text(" ", strip=True)
    if t and len(t) > 8:
        return t[:120]
    img = a.find("img")
    if img and img.get("alt"):
        return img.get("alt").strip()[:120]
    # monta um título a partir do endereço
    partes = [x for x in urlparse(link).path.split("/") if x]
    slug = max(partes, key=len) if partes else link
    return re.sub(r"[-_]+", " ", slug).strip()[:120]


def extrair_anuncios(html, url_busca, filtros=None):
    """Retorna (anúncios que passaram nos filtros, quantidade de links de anúncio na página)."""
    filtros = filtros or {}
    soup = BeautifulSoup(html, "html.parser")
    achados = {}
    brutos = set()
    for a in soup.find_all("a", href=True):
        link = urljoin(url_busca, a["href"].strip())
        if not link.startswith("http"):
            continue
        if not parece_anuncio(link, url_busca):
            continue
        chave = normalizar(link)
        brutos.add(chave)
        card = texto_do_card(a, chave, url_busca)
        alvo = (link + " " + card).lower()
        if any(p in alvo for p in IGNORAR):
            continue
        if IGNORAR_VENDA and "venda" in link.lower() and not re.search(r"alug|loca", link.lower()) \
                and not re.search(r"aluguel|loca[çc][ãa]o|alugar", card, re.I):
            continue
        if IGNORAR_VENDA and tem_preco_de_venda(card):
            continue
        if not passa_filtros(card, link, filtros):
            continue
        preco = PADRAO_PRECO.findall(card)
        info = achados.get(chave) or {"link": link, "titulo": "", "card": "", "precos": []}
        tit = titulo_do_link(a, link)
        if len(tit) < 15 and len(card) > len(tit):
            tit = card[:90]
        if len(tit) > len(info["titulo"]):
            info["titulo"] = tit
        if len(card) > len(info["card"]):
            info["card"] = card
            info["precos"] = preco
        achados[chave] = info
    return achados, len(brutos)


def resumo_card(card):
    partes = []
    for padrao in (r"\d+(?:[.,]\d+)?\s?(?:m²|m2)", r"\d+\s?(?:quartos?|dorm\w*)", r"\d+\s?(?:vagas?)", r"\d+\s?(?:banheiros?)"):
        m = re.search(padrao, card, re.I)
        if m:
            partes.append(m.group(0))
    return " · ".join(partes)


def montar_mensagem(site, info):
    linhas = [f"🏠 <b>{esc(info['titulo'])}</b>"]
    if info["precos"]:
        linhas.append("💰 " + esc(" + ".join(dict.fromkeys(info["precos"][:3]))))
    detalhes = resumo_card(info["card"])
    if detalhes:
        linhas.append("📐 " + esc(detalhes))
    if AREA_MINIMA and area_do_anuncio(info["card"], info["link"]) is None:
        linhas.append("⚠️ Metragem não informada no card, confira no anúncio")
    linhas.append(f"🌐 {esc(site)}")
    linhas.append(f'🔗 <a href="{esc(info["link"])}">Ver anúncio</a>')
    return "\n".join(linhas)


# ------------------------------------------------------------------ principal

def main():
    if MODO_TESTE:
        enviar_telegram("✅ Teste do bot de apartamentos: está tudo conectado!")
        return

    buscas = ler_buscas()
    if not buscas:
        print("Nenhuma busca em buscas.txt")
        return

    estado = carregar_estado()
    vistos = set(estado["vistos"])
    enviados = 0
    novos_total = []
    cadastradas = []  # (site, qtd) de buscas novas, enviadas num resumo só
    agora = time.time()
    abriu_site = {}  # site -> abriu alguma busca nesta rodada?

    # versão 3: aviso de bloqueio passa a ser por site e por tempo (não por busca).
    # Sites que já estavam avisados continuam avisados (sem mandar mensagem de novo).
    if estado.get("versao") != 3:
        estado["sites_avisados"] = sorted({nome_site(u) for u in estado.get("avisados", [])})
        estado["avisados"], estado["versao"] = [], 3
        estado["ultimo_ok_site"] = {}

    for url, filtros in buscas:
        site = nome_site(url)
        print(f"\n>> {site}: {url}")
        anuncios, na_pagina, carregou = {}, 0, False
        for pag in range(1, int(filtros.get("paginas", 1)) + 1):
            url_pag = url if pag == 1 else url + ("&" if "?" in url else "?") + f"{filtros.get('pagina_param', 'pagina')}={pag}"
            html, motivo = None, ""
            if not precisa_navegador(url_pag):
                html, motivo = baixar_simples(url_pag)
                if html and extrair_anuncios(html, url_pag, filtros)[1] == 0:
                    carregou = True  # a página abriu; tenta o navegador caso os anúncios venham por JavaScript
                    html2, _ = baixar_navegador(url_pag)
                    html = html2 or html
            if html is None:
                html, motivo = baixar_navegador(url_pag)
            if not html:
                break
            carregou = True
            achados, n = extrair_anuncios(html, url_pag, filtros)
            if n == 0:
                break
            anuncios.update(achados)
            na_pagina += n
        print(f"  {na_pagina} anúncios na página, {len(anuncios)} passaram nos filtros"
              + ("" if carregou else " (BLOQUEADO / não abriu)"))

        # Página não abriu (bloqueio): conta falha. Página abriu sem anúncios: busca vazia, tudo bem.
        estado["ultimo_ok_site"].setdefault(site, agora)
        abriu_site[site] = abriu_site.get(site, False) or carregou
        if not carregou:
            estado["falhas"][url] = estado["falhas"].get(url, 0) + 1
            continue
        estado["falhas"][url] = 0
        estado["ultimo_ok_site"][site] = agora

        primeira_vez = url not in estado["buscas_iniciadas"]
        novos = [(k, v) for k, v in anuncios.items() if k not in vistos]
        for k, _ in novos:
            vistos.add(k)
            estado["vistos"].append(k)

        if primeira_vez:
            estado["buscas_iniciadas"].append(url)
            cadastradas.append((site, len(anuncios)))
            continue

        for _, info in novos:
            novos_total.append((site, info))

    if cadastradas:
        por_site = {}
        for site, qtd in cadastradas:
            b, q = por_site.get(site, (0, 0))
            por_site[site] = (b + 1, q + qtd)
        linhas = [f"• {esc(s)}: {b} busca(s), {q} anúncios atuais" for s, (b, q) in sorted(por_site.items())]
        enviar_telegram(
            "📋 <b>Buscas cadastradas</b>\n" + "\n".join(linhas) +
            "\n\nEsses anúncios já existentes foram registrados. A partir de agora aviso só os novos.",
            previa=False,
        )

    # Aviso por site: só se nenhuma busca do site abriu nas últimas AVISAR_APOS_HORAS horas
    novos_avisos, voltaram = [], []
    for site, abriu in sorted(abriu_site.items()):
        if abriu and site in estado["sites_avisados"]:
            voltaram.append(site)
            estado["sites_avisados"].remove(site)
        elif not abriu and site not in estado["sites_avisados"] \
                and agora - estado["ultimo_ok_site"].get(site, agora) >= AVISAR_APOS_HORAS * 3600:
            novos_avisos.append(site)
            estado["sites_avisados"].append(site)

    if novos_avisos:
        enviar_telegram(
            f"⚠️ <b>Sites bloqueando o robô</b> (nenhuma busca abriu nas últimas {AVISAR_APOS_HORAS} h):\n"
            + "\n".join(f"• {esc(s_)}" for s_ in novos_avisos)
            + "\n\nAs outras buscas seguem normais. Aviso de novo só se esses voltarem.",
            previa=False,
        )
    if voltaram:
        enviar_telegram("✅ <b>Voltaram a funcionar:</b>\n" + "\n".join(f"• {esc(s_)}" for s_ in voltaram),
                        previa=False)

    for site, info in novos_total[:MAX_MENSAGENS]:
        enviar_telegram(montar_mensagem(site, info))
        enviados += 1
    if len(novos_total) > MAX_MENSAGENS:
        enviar_telegram(f"… e mais {len(novos_total) - MAX_MENSAGENS} anúncios novos nesta rodada.", previa=False)

    fechar_navegador()
    salvar_estado(estado)
    print(f"\nEnviados: {enviados}")


if __name__ == "__main__":
    try:
        main()
    finally:
        fechar_navegador()
