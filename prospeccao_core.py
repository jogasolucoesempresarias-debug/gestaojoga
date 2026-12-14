"""Prospecção — regras puras (sem banco, sem rede): testáveis direto.

- funil: ordem dos status e avanço automático por interação
- distância/rota: ordem por vizinho mais próximo + 2-opt (quando o ORS não está disponível)
- links: Google Maps (rota em trechos), Waze, WhatsApp
- importação: leitura do arquivo gerado por JOGA-Prospeccao/scripts/exportar_gestao.py
"""
import csv
import gzip
import io
import math
import re
from datetime import date
from urllib.parse import quote

# ── Segmentos ─────────────────────────────────────────────────────────
# Hipermercado, supermercado, minimercado/mercearia: setor próprio, separado do resto do varejo
CNAES_SUPERMERCADO = ('4711301', '4711302', '4712100')
SQL_SETOR_SUPERMERCADO = ("UPDATE prospects SET setor = 'Supermercados' "
                          f"WHERE cnae IN {CNAES_SUPERMERCADO} AND setor IS DISTINCT FROM 'Supermercados'")

# ── Funil ─────────────────────────────────────────────────────────────
STATUS = ['novo', 'contatado', 'visita_marcada', 'visitado', 'proposta', 'cliente', 'descartado']
STATUS_ROTULO = {
    'novo': 'Novo', 'contatado': 'Contatado', 'visita_marcada': 'Visita marcada', 'visitado': 'Visitado',
    'proposta': 'Proposta', 'cliente': 'Cliente', 'descartado': 'Descartado',
}
TIPOS = ['ligacao', 'whatsapp', 'email', 'visita', 'nota']
_RANK = {s: i for i, s in enumerate(STATUS)}


def status_apos_interacao(atual, tipo):
    """Avança o funil sozinho, nunca volta: contato tira de 'novo'; visita leva a 'visitado'.

    'cliente' e 'descartado' só mudam à mão.
    """
    if atual in ('cliente', 'descartado'):
        return atual
    if tipo == 'visita' and _RANK[atual] < _RANK['visitado']:
        return 'visitado'
    if tipo in ('ligacao', 'whatsapp', 'email') and atual == 'novo':
        return 'contatado'
    return atual


# ── Geografia ─────────────────────────────────────────────────────────
# Caixa do Espírito Santo (com folga): geocodificação fora disso é descartada
ES_LAT = (-21.40, -17.80)
ES_LNG = (-41.95, -39.55)
CACHOEIRO = (-20.8489, -41.1129)  # centro de Cachoeiro de Itapemirim (fallback da origem)
FATOR_ESTRADA = 1.3               # linha reta → estrada (estimativa sem ORS)
VELOCIDADE_KMH = 45.0


def dentro_do_es(lat, lng):
    return lat is not None and lng is not None and ES_LAT[0] <= lat <= ES_LAT[1] and ES_LNG[0] <= lng <= ES_LNG[1]


def km_entre(a, b):
    """Distância em linha reta (km) entre (lat, lng) e (lat, lng)."""
    lat1, lng1 = map(math.radians, a)
    lat2, lng2 = map(math.radians, b)
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(min(1.0, h)))


def ordenar_por_matriz(custo):
    """Melhor ordem de visita numa matriz de custo (tempo ou distância).

    custo[i][j] = custo de ir de i a j; o índice 0 é a origem, 1..n são as paradas.
    Rota aberta (não volta à origem), que é como o vendedor anda no dia: vizinho mais
    próximo e depois melhoria 2-opt. Devolve os índices 1..n na ordem de visita.
    Célula sem caminho (None) conta como muito longe.
    """
    n = len(custo) - 1
    if n <= 0:
        return []
    inf = 10 ** 9

    def c(i, j):
        v = custo[i][j]
        return inf if v is None else v

    restantes = set(range(1, n + 1))
    atual, ordem = 0, []
    while restantes:
        prox = min(restantes, key=lambda j: (c(atual, j), j))
        ordem.append(prox)
        restantes.remove(prox)
        atual = prox

    def total(seq):
        pts = [0] + seq
        return sum(c(pts[k], pts[k + 1]) for k in range(len(pts) - 1))

    base = total(ordem)
    melhorou = True
    while melhorou and n > 2:
        melhorou = False
        for i in range(n - 1):
            for j in range(i + 1, n):
                nova = ordem[:i] + ordem[i:j + 1][::-1] + ordem[j + 1:]
                t = total(nova)
                if t < base - 1e-9:
                    ordem, base, melhorou = nova, t, True
    return ordem


def matriz_estimada_min(origem, pontos):
    """Matriz de minutos estimada por linha reta × fator de estrada (quando o ORS não responde)."""
    locais = [origem] + [(lat, lng) for _, lat, lng in pontos]
    return [[km_entre(a, b) * FATOR_ESTRADA / VELOCIDADE_KMH * 60 for b in locais] for a in locais]


def chegadas(minutos, ordem, visita_min):
    """Minutos desde a saída até chegar em cada parada, na ordem dada (índices da matriz)."""
    t, atual, etas = 0.0, 0, []
    for j in ordem:
        v = minutos[atual][j]
        t += v if v is not None else 0
        etas.append(round(t))
        t += visita_min
        atual = j
    return etas


def ordenar_rota(origem, pontos):
    """Atalho sem serviço externo: pontos = [(id, lat, lng)] → ids na ordem (linha reta)."""
    ordem = ordenar_por_matriz(matriz_estimada_min(origem, pontos))
    return [pontos[j - 1][0] for j in ordem]


ORS_MATRIZ_MAX_LOCAIS = 58  # o plano grátis aceita até ~3.500 células por matriz (58² ≈ 3.364)


def ors_corpo_matriz(origem, pontos):
    """Corpo do POST /v2/matrix/driving-car do openrouteservice. Coordenadas são [lng, lat]."""
    return {'locations': [[origem[1], origem[0]]] + [[lng, lat] for _, lat, lng in pontos],
            'metrics': ['duration']}


def ors_ler_matriz_min(resposta):
    """Durações do ORS (segundos) → minutos; None continua None (sem caminho)."""
    return [[None if v is None else v / 60 for v in linha] for linha in resposta['durations']]


# ── Links ─────────────────────────────────────────────────────────────
MAPS_MAX_PARADAS_INTERMEDIARIAS = 9  # limite do link do Google Maps (no navegador do celular é menor)


def _ponto_maps(p):
    if p.get('lat') is not None and p.get('lng') is not None:
        return f"{p['lat']:.6f},{p['lng']:.6f}"
    return endereco_busca(p)


def endereco_busca(p):
    partes = [p.get('endereco'), p.get('bairro'), p.get('municipio') and f"{p['municipio']} - ES",
              p.get('cep') and f"{p['cep'][:5]}-{p['cep'][5:]}"]
    return ', '.join(x for x in partes if x)


def links_google_maps(origem, paradas, max_intermediarias=MAPS_MAX_PARADAS_INTERMEDIARIAS):
    """Divide a rota em trechos que cabem num link do Google Maps.

    origem: dict com lat/lng (ou None = o Maps usa a localização do celular).
    Cada trecho começa onde o anterior terminou. Devolve [{'de': i, 'ate': j, 'url': ...}] (paradas 1-based).
    """
    if not paradas:
        return []
    links = []
    tam = max_intermediarias + 1  # paradas por trecho (intermediárias + destino)
    for ini in range(0, len(paradas), tam):
        trecho = paradas[ini:ini + tam]
        partida = origem if ini == 0 else paradas[ini - 1]
        q = ['api=1', 'travelmode=driving', 'destination=' + quote(_ponto_maps(trecho[-1]), safe=',')]
        if partida and (partida.get('lat') is not None or partida.get('endereco')):
            q.append('origin=' + quote(_ponto_maps(partida), safe=','))
        if len(trecho) > 1:
            q.append('waypoints=' + quote('|'.join(_ponto_maps(p) for p in trecho[:-1]), safe=','))
        links.append({'de': ini + 1, 'ate': ini + len(trecho),
                      'url': 'https://www.google.com/maps/dir/?' + '&'.join(q)})
    return links


def link_navegar(p):
    """Navegação até uma parada: Google Maps e Waze."""
    destino = _ponto_maps(p)
    g = 'https://www.google.com/maps/dir/?api=1&travelmode=driving&destination=' + quote(destino, safe=',')
    if p.get('lat') is not None:
        w = f"https://waze.com/ul?ll={p['lat']:.6f},{p['lng']:.6f}&navigate=yes"
    else:
        w = 'https://waze.com/ul?q=' + quote(destino) + '&navigate=yes'
    return {'maps': g, 'waze': w}


def so_digitos(s):
    return re.sub(r'\D', '', s or '')


def telefone_whatsapp(tel):
    """'(27) 99999-1234' → '5527999991234'. Fixo também (WhatsApp Business usa fixo)."""
    d = so_digitos(tel)
    if d.startswith('55') and len(d) in (12, 13):
        d = d[2:]
    if len(d) not in (10, 11):
        return None
    return '55' + d


def eh_celular(tel):
    d = so_digitos(tel)
    if d.startswith('55') and len(d) in (12, 13):
        d = d[2:]
    return len(d) == 11 and d[2] == '9'


MSG_WHATSAPP_PADRAO = (
    "Olá! Aqui é o João, da JOGA Soluções, de Cachoeiro de Itapemirim. "
    "Ajudamos empresas do ES a enxergar vendas, estoque e carteira de clientes num painel só, "
    "ligado ao sistema que vocês já usam. Posso passar aí para uma conversa rápida esta semana? "
    "Se preferir começar sem compromisso, tem um diagnóstico gratuito de 5 minutos: "
    "https://jogasolucoes.com.br/diagnostico/"
)


def texto_whatsapp(modelo, p):
    nome = (p.get('nome_fantasia') or p.get('razao_social') or '').strip()
    return (modelo or MSG_WHATSAPP_PADRAO).replace('{empresa}', nome).replace('{cidade}', p.get('municipio') or '')


def link_whatsapp(tel, texto):
    n = telefone_whatsapp(tel)
    if not n:
        return None
    return f"https://wa.me/{n}?text={quote(texto)}"


# ── Importação ────────────────────────────────────────────────────────
COLS_IMPORT = ["cnpj", "cnpj_basico", "razao_social", "nome_fantasia", "setor", "cnae", "cnae_descricao",
               "municipio", "municipios_es", "bairro", "endereco", "cep", "telefone1", "telefone2", "email",
               "porte", "simples", "capital_social", "estab_brasil", "estab_es", "uf_matriz", "atacado_sec",
               "abertura", "nota", "faixa", "ja_cliente"]


class ErroImportacao(ValueError):
    pass


def ler_importacao(conteudo: bytes):
    """Lê o .csv ou .csv.gz do exportar_gestao.py. Devolve (base_mes, linhas normalizadas)."""
    if conteudo[:2] == b'\x1f\x8b':
        try:
            conteudo = gzip.decompress(conteudo)
        except OSError:
            raise ErroImportacao('Arquivo .gz corrompido')
    texto = conteudo.decode('utf-8-sig', errors='replace')
    leitor = csv.reader(io.StringIO(texto), delimiter=';')
    try:
        primeira = next(leitor)
    except StopIteration:
        raise ErroImportacao('Arquivo vazio')
    if not primeira or primeira[0] != '#base_mes' or not re.fullmatch(r'\d{4}-\d{2}', (primeira + [''])[1]):
        raise ErroImportacao('Arquivo não é o da prospecção (falta a linha #base_mes;AAAA-MM)')
    base_mes = primeira[1]
    cab = next(leitor, [])
    if cab != COLS_IMPORT:
        raise ErroImportacao('Colunas diferentes do esperado — gere o arquivo de novo com exportar_gestao.py')

    def num(v, tipo=int):
        try:
            return tipo(v) if v not in ('', None) else None
        except ValueError:
            return None

    linhas = []
    for r in leitor:
        if len(r) != len(COLS_IMPORT):
            continue
        d = dict(zip(COLS_IMPORT, r))
        if not re.fullmatch(r'\d{8}', d['cnpj_basico']):
            continue
        try:
            abertura = date.fromisoformat(d['abertura']) if d['abertura'] else None
        except ValueError:
            abertura = None
        linhas.append({
            **{k: (d[k] or None) for k in ('cnpj', 'razao_social', 'nome_fantasia', 'setor', 'cnae', 'cnae_descricao',
                                         'municipio', 'municipios_es', 'bairro', 'endereco', 'cep', 'telefone1',
                                         'telefone2', 'email', 'porte', 'uf_matriz')},
            'cnpj_basico': d['cnpj_basico'],
            'simples': d['simples'] == 'S',
            'capital_social': num(d['capital_social'], float),
            'estab_brasil': num(d['estab_brasil']),
            'estab_es': num(d['estab_es']),
            'atacado_sec': d['atacado_sec'] == 'S',
            'abertura': abertura,
            'nota': num(d['nota']),
            'faixa': d['faixa'] if d['faixa'] in ('A', 'B', 'C', 'G') else None,
            'ja_cliente': d['ja_cliente'] == 'S',
        })
    if not linhas:
        raise ErroImportacao('Nenhuma empresa válida no arquivo')
    return base_mes, linhas


# ── Coordenadas de fora (ex.: CNEFE/IBGE) ──────────────────────────────
# Precisão em ordem: uma coordenada só substitui outra de precisão menor.
PRECISAO_RANK = {'manual': 6, 'endereco': 5, 'rua': 4, 'cep': 3, 'bairro': 2, 'municipio': 1}


def eh_arquivo_coordenadas(conteudo: bytes) -> bool:
    if conteudo[:2] == b'\x1f\x8b':
        try:
            conteudo = gzip.decompress(conteudo)
        except OSError:
            return False
    return conteudo.lstrip(b'\xef\xbb\xbf')[:12] == b'#coordenadas'


def ler_coordenadas(conteudo: bytes):
    """Arquivo '#coordenadas;FONTE' + 'cnpj_basico;lat;lng;precisao'. Devolve (fonte, linhas)."""
    if conteudo[:2] == b'\x1f\x8b':
        conteudo = gzip.decompress(conteudo)
    leitor = csv.reader(io.StringIO(conteudo.decode('utf-8-sig', errors='replace')), delimiter=';')
    primeira = next(leitor, [])
    if not primeira or primeira[0] != '#coordenadas':
        raise ErroImportacao('Arquivo de coordenadas sem a linha #coordenadas;FONTE')
    fonte = (primeira + [''])[1][:20] or 'externa'
    if next(leitor, []) != ['cnpj_basico', 'lat', 'lng', 'precisao']:
        raise ErroImportacao('Colunas esperadas: cnpj_basico;lat;lng;precisao')
    linhas = []
    for r in leitor:
        if len(r) != 4 or not re.fullmatch(r'\d{8}', r[0]) or r[3] not in PRECISAO_RANK or r[3] == 'manual':
            continue
        try:
            lat, lng = float(r[1]), float(r[2])
        except ValueError:
            continue
        if dentro_do_es(lat, lng):
            linhas.append((r[0], lat, lng, r[3]))
    if not linhas:
        raise ErroImportacao('Nenhuma coordenada válida no arquivo')
    return fonte, linhas
