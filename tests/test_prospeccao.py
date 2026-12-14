"""Prospecção: regras puras + API (importação, funil, interações, rota). Dados 100% fictícios."""
import gzip
import io
from datetime import date, timedelta

import pytest

import prospeccao_core as core

COLS = core.COLS_IMPORT


def _linha(basico, nome, faixa='A', nota=80, municipio='CACHOEIRO DE ITAPEMIRIM', endereco='RUA TESTE 1',
           cep='29300000', tel='(28) 99999-0000', ja_cliente='N'):
    d = {c: '' for c in COLS}
    d.update(cnpj=basico + '000100', cnpj_basico=basico, razao_social=nome, setor='Atacado/distribuição',
             cnae='4639701', cnae_descricao='Atacado de alimentos', municipio=municipio, municipios_es=municipio,
             bairro='CENTRO', endereco=endereco, cep=cep, telefone1=tel, porte='Demais', simples='N',
             capital_social='1000000.00', estab_brasil='3', estab_es='3', uf_matriz='ES', atacado_sec='N',
             abertura='2010-05-01', nota=str(nota), faixa=faixa, ja_cliente=ja_cliente)
    return ';'.join(d[c] for c in COLS)


def _arquivo(linhas, mes='2026-12'):
    txt = f"#base_mes;{mes}\n" + ';'.join(COLS) + "\n" + "\n".join(linhas) + "\n"
    return gzip.compress(txt.encode('utf-8'))


def _importar(client, linhas, mes='2026-12'):
    r = client.post('/api/prospeccao/importar', content_type='multipart/form-data',
                    data={'arquivo': (io.BytesIO(_arquivo(linhas, mes)), 'prospects.csv.gz')})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _id(server, basico):
    return server.scalar("SELECT id FROM prospects WHERE cnpj_basico = %s", (basico,))


# ── Regras puras ──────────────────────────────────────────────────────
def test_funil_avanca_sozinho_e_nao_volta():
    assert core.status_apos_interacao('novo', 'ligacao') == 'contatado'
    assert core.status_apos_interacao('novo', 'nota') == 'novo'
    assert core.status_apos_interacao('contatado', 'visita') == 'visitado'
    assert core.status_apos_interacao('proposta', 'visita') == 'proposta'   # não volta
    assert core.status_apos_interacao('descartado', 'ligacao') == 'descartado'
    assert core.status_apos_interacao('cliente', 'visita') == 'cliente'


def test_ordem_pela_matriz_acha_o_caminho_curto():
    # origem 0; paradas em linha: 1 a 10 min, 2 a 20, 3 a 30 (ida e volta simétrica)
    pos = [0, 10, 20, 30]
    m = [[abs(a - b) for b in pos] for a in pos]
    assert core.ordenar_por_matriz(m) == [1, 2, 3]
    m_bagunca = [[abs(a - b) for b in [0, 30, 10, 20]] for a in [0, 30, 10, 20]]
    assert core.ordenar_por_matriz(m_bagunca) == [2, 3, 1]
    assert core.chegadas(m, [1, 2, 3], 40) == [10, 60, 110]


def test_ordem_sem_caminho_vai_para_o_fim():
    m = [[0, 5, None], [5, 0, None], [None, None, 0]]
    assert core.ordenar_por_matriz(m) == [1, 2]


def test_ordenar_rota_por_linha_reta():
    origem = (-20.85, -41.11)
    pontos = [(30, -20.60, -41.20), (10, -20.84, -41.10), (20, -20.75, -41.15)]
    assert core.ordenar_rota(origem, pontos) == [10, 20, 30]


def test_links_maps_divididos_em_trechos():
    paradas = [{'lat': -20.8 - i * 0.01, 'lng': -41.1} for i in range(12)]
    links = core.links_google_maps(None, paradas)
    assert [(l['de'], l['ate']) for l in links] == [(1, 10), (11, 12)]
    assert 'origin' not in links[0]['url']                       # 1º trecho sai de onde o celular está
    assert 'origin=-20.890000,-41.100000' in links[1]['url']      # 2º sai da 10ª parada
    assert links[0]['url'].count('%7C') == 8                      # 9 intermediárias
    sem_geo = core.link_navegar({'endereco': 'RUA A 1', 'municipio': 'SERRA', 'lat': None})
    assert 'SERRA' in sem_geo['maps'] and 'waze.com' in sem_geo['waze']


def test_telefone_e_whatsapp():
    assert core.telefone_whatsapp('(27) 99999-1234') == '5527999991234'
    assert core.telefone_whatsapp('(28) 3522-1000') == '552835221000'
    assert core.telefone_whatsapp('123') is None
    assert core.eh_celular('(27) 99999-1234') and not core.eh_celular('(28) 3522-1000')
    txt = core.texto_whatsapp('Oi {empresa} de {cidade}', {'nome_fantasia': 'XPTO', 'municipio': 'SERRA'})
    assert txt == 'Oi XPTO de SERRA'
    assert core.link_whatsapp('(27) 99999-1234', 'a b').endswith('text=a%20b')


def test_importacao_recusa_arquivo_errado():
    with pytest.raises(core.ErroImportacao):
        core.ler_importacao(b'cnpj;nome\n1;2\n')
    with pytest.raises(core.ErroImportacao):
        core.ler_importacao(b'#base_mes;2026-12\ncnpj;outra\n')
    mes, linhas = core.ler_importacao(_arquivo([_linha('11111111', 'A LTDA')]))
    assert mes == '2026-12' and linhas[0]['cnpj_basico'] == '11111111' and linhas[0]['abertura'] == date(2010, 5, 1)


# ── API ───────────────────────────────────────────────────────────────
def test_importa_e_reimporta_sem_perder_o_funil(client, server):
    r = _importar(client, [_linha('11111111', 'ALFA LTDA'), _linha('22222222', 'BETA LTDA', faixa='B', nota=55),
                           _linha('33333333', 'CLIENTE LTDA', ja_cliente='S')])
    assert (r['inseridos'], r['atualizados'], r['sairam']) == (3, 0, 0)
    assert server.scalar("SELECT status FROM prospects WHERE cnpj_basico='33333333'") == 'cliente'
    pid = _id(server, '11111111')
    server.execute("UPDATE prospects SET status='proposta', erp='Winthor', lat=-20.85, lng=-41.11, "
                   "geo_precisao='endereco' WHERE id=%s", (pid,))
    # mês seguinte: ALFA mudou de endereço, BETA saiu da base, GAMA entrou
    r = _importar(client, [_linha('11111111', 'ALFA LTDA', endereco='RUA NOVA 2'), _linha('33333333', 'CLIENTE LTDA'),
                           _linha('44444444', 'GAMA LTDA')], mes='2027-01')
    assert (r['inseridos'], r['atualizados'], r['sairam']) == (1, 2, 1)
    alfa = server.q_one("SELECT status, erp, lat, endereco FROM prospects WHERE id=%s", (pid,))
    assert alfa == {'status': 'proposta', 'erp': 'Winthor', 'lat': None, 'endereco': 'RUA NOVA 2'}
    assert server.scalar("SELECT novo_em FROM prospects WHERE cnpj_basico='44444444'") == '2027-01'
    assert server.scalar("SELECT ativo_receita FROM prospects WHERE cnpj_basico='22222222'") is False


def test_lista_filtra_e_busca(client, server):
    _importar(client, [_linha('11111111', 'ALFA LTDA'), _linha('22222222', 'BETA LTDA', faixa='B', nota=55,
                                                                 municipio='SERRA')])
    j = client.get('/api/prospeccao/prospects?faixa=A').get_json()
    assert j['total'] == 1 and j['rows'][0]['razao_social'] == 'ALFA LTDA'
    assert client.get('/api/prospeccao/prospects?q=beta').get_json()['total'] == 1
    assert client.get('/api/prospeccao/prospects?municipio=SERRA').get_json()['rows'][0]['faixa'] == 'B'
    server.execute("UPDATE prospects SET lat=-20.85, lng=-41.11 WHERE cnpj_basico='11111111'")
    server.execute("UPDATE prospects SET lat=-20.20, lng=-40.25 WHERE cnpj_basico='22222222'")
    perto = client.get('/api/prospeccao/prospects?perto=-20.851,-41.112&raio=5').get_json()
    assert perto['total'] == 1 and perto['rows'][0]['distancia_km'] < 1
    mapa = client.get('/api/prospeccao/mapa').get_json()
    assert len(mapa['rows']) == 2 and mapa['sem_geo'] == 0
    csv = client.get('/api/prospeccao/export.csv?faixa=A').data.decode('utf-8-sig')
    assert 'ALFA LTDA' in csv and 'BETA LTDA' not in csv


def test_interacoes_movem_o_funil_e_a_fila_offline_nao_duplica(client, server):
    _importar(client, [_linha('11111111', 'ALFA LTDA')])
    pid = _id(server, '11111111')
    amanha = (date.today() + timedelta(days=1)).isoformat()
    r = client.post(f'/api/prospeccao/prospects/{pid}/interacoes', json={
        'tipo': 'ligacao', 'resultado': 'Pediu retorno', 'client_uuid': 'abc-1',
        'proximo_em': amanha, 'proximo_passo': 'Ligar para o dono'}).get_json()
    assert r['status'] == 'contatado'
    again = client.post(f'/api/prospeccao/prospects/{pid}/interacoes',
                        json={'tipo': 'ligacao', 'client_uuid': 'abc-1'}).get_json()
    assert again.get('duplicado') is True
    assert server.scalar("SELECT COUNT(*) FROM prospect_interacoes") == 1
    ficha = client.get(f'/api/prospeccao/prospects/{pid}').get_json()['prospect']
    assert ficha['proximo_em'] == amanha and ficha['proximo_passo'] == 'Ligar para o dono'
    assert ficha['telefones'][0]['whatsapp'].startswith('https://wa.me/55289999')
    # visita com a empresa na rota de hoje marca a parada como visitada
    client.post('/api/prospeccao/rota/paradas', json={'prospect_id': pid})
    r = client.post(f'/api/prospeccao/prospects/{pid}/interacoes',
                    json={'tipo': 'visita', 'lat': -20.85, 'lng': -41.11}).get_json()
    assert r['status'] == 'visitado'
    assert server.scalar("SELECT visitado_em IS NOT NULL FROM rota_paradas WHERE prospect_id=%s", (pid,))


def test_cliente_vira_contato_e_descarte_exige_motivo(client, server):
    _importar(client, [_linha('11111111', 'ALFA LTDA'), _linha('22222222', 'BETA LTDA')])
    pid = _id(server, '11111111')
    r = client.put(f'/api/prospeccao/prospects/{pid}', json={'status': 'cliente', 'contato_nome': 'Maria'})
    assert r.status_code == 200
    contato = server.q_one("SELECT nome, documento, tipo FROM contatos")
    assert contato == {'nome': 'ALFA LTDA', 'documento': '11111111000100', 'tipo': 'cliente'}
    outro = _id(server, '22222222')
    assert client.put(f'/api/prospeccao/prospects/{outro}', json={'status': 'descartado'}).status_code == 400
    assert client.put(f'/api/prospeccao/prospects/{outro}',
                      json={'status': 'descartado', 'motivo_descarte': 'Já tem BI'}).status_code == 200
    assert client.get('/api/prospeccao/prospects').get_json()['total'] == 1   # descartado some da lista padrão
    assert client.put(f'/api/prospeccao/prospects/{outro}', json={'lat': -10, 'lng': -50}).status_code == 400


def test_rota_do_dia_ordena_sem_ors(client, server):
    _importar(client, [_linha('11111111', 'PERTO LTDA'), _linha('22222222', 'LONGE LTDA'),
                       _linha('33333333', 'MEIO LTDA'), _linha('44444444', 'SEM LOCAL LTDA')])
    coords = {'11111111': (-20.845, -41.110), '22222222': (-20.60, -41.20), '33333333': (-20.75, -41.15)}
    for b, (lat, lng) in coords.items():
        server.execute("UPDATE prospects SET lat=%s, lng=%s WHERE cnpj_basico=%s", (lat, lng, b))
    ids = [_id(server, b) for b in ('22222222', '44444444', '11111111', '33333333')]
    r = client.post('/api/prospeccao/rota/paradas', json={'prospect_ids': ids}).get_json()
    assert len(r['paradas']) == 4
    r = client.post('/api/prospeccao/rota/otimizar', json={'origem': {'lat': -20.85, 'lng': -41.11}}).get_json()
    assert r['metodo'] == 'estimativa'
    assert [p['razao_social'] for p in r['paradas']] == ['PERTO LTDA', 'MEIO LTDA', 'LONGE LTDA', 'SEM LOCAL LTDA']
    assert r['paradas'][0]['eta_min'] is not None and r['paradas'][3]['eta_min'] is None
    assert r['avisos'] and len(r['links_maps']) == 1
    # ordem manual e remoção
    nova = [p['parada_id'] for p in reversed(r['paradas'])]
    r = client.put('/api/prospeccao/rota/ordem', json={'ids': nova}).get_json()
    assert r['paradas'][0]['razao_social'] == 'SEM LOCAL LTDA'
    r = client.delete(f"/api/prospeccao/rota/paradas/{r['paradas'][0]['parada_id']}").get_json()
    assert len(r['paradas']) == 3


def test_resumo_numeros_e_config(client, server):
    _importar(client, [_linha('11111111', 'ALFA LTDA')])
    pid = _id(server, '11111111')
    client.post(f'/api/prospeccao/prospects/{pid}/interacoes', json={'tipo': 'whatsapp'})
    res = client.get('/api/prospeccao/resumo').get_json()
    assert res['total'] == 1 and res['semana']['contatos'] == 1 and res['google_ok'] is False
    num = client.get('/api/prospeccao/numeros').get_json()
    assert num['por_faixa'][0]['contatados'] == 1 and num['semanas'][-1]['whatsapp'] == 1
    cfg = client.put('/api/prospeccao/config', json={'pros_visita_min': 30, 'pros_inicio': '07:45',
                                                     'pros_msg_whatsapp': 'Oi {empresa}'}).get_json()
    assert cfg['pros_visita_min'] == 30 and cfg['pros_inicio'] == '07:45'
    assert client.put('/api/prospeccao/config', json={'pros_inicio': '7h'}).status_code == 400
    assert client.post('/api/prospeccao/geocodificar', json={}).status_code == 400   # sem chave do Google


def test_google_so_para_quem_esta_liberado(client, server, monkeypatch):
    import prospeccao
    monkeypatch.setattr(prospeccao, 'GOOGLE_KEY', 'chave-falsa')        # nada é chamado de verdade
    monkeypatch.setattr(prospeccao, 'GOOGLE_LIBERADO', {'outra.pessoa@local.test'})
    assert client.post('/api/prospeccao/geocodificar', json={}).status_code == 403
    cfg = client.get('/api/prospeccao/config').get_json()
    assert cfg['pode_google'] is False
    antes = cfg['pros_geocode_limite']
    client.put('/api/prospeccao/config', json={'pros_geocode_limite': 40000})   # ignorado sem liberação
    assert client.get('/api/prospeccao/config').get_json()['pros_geocode_limite'] == antes
    # parada sem localização não gasta Google para quem não está liberado
    _importar(client, [_linha('11111111', 'SEM LOCAL LTDA')])
    client.post('/api/prospeccao/rota/paradas', json={'prospect_id': _id(server, '11111111')})
    r = client.post('/api/prospeccao/rota/otimizar', json={}).get_json()
    assert 'administrador' in ' '.join(r['avisos'])
    assert server.scalar("SELECT COALESCE(SUM(qtd), 0) FROM geocode_uso") == 0
    # liberado: pode (sem empresas a localizar, não dispara nada)
    monkeypatch.setattr(prospeccao, 'GOOGLE_LIBERADO', {'teste@local.test'})
    server.execute("UPDATE prospects SET geo_precisao = 'falhou'")
    r = client.post('/api/prospeccao/geocodificar', json={'faixas': ['A']}).get_json()
    assert r['ok'] and r['total'] == 0


def test_google_erro_momentaneo_tenta_de_novo(client, server, monkeypatch):
    import prospeccao
    monkeypatch.setattr(prospeccao, 'GOOGLE_KEY', 'chave-falsa')
    monkeypatch.setattr(prospeccao, 'GOOGLE_LIBERADO', {'teste@local.test'})
    monkeypatch.setattr(prospeccao.time, 'sleep', lambda s: None)
    respostas = iter([{'status': 'UNKNOWN_ERROR'}, {'status': 'OK', 'results': [{
        'geometry': {'location': {'lat': -20.85, 'lng': -41.11}, 'location_type': 'ROOFTOP'}, 'types': []}]}])

    class R:
        def __init__(self, j): self._j = j
        def json(self): return self._j
    monkeypatch.setattr(prospeccao.requests, 'get', lambda *a, **k: R(next(respostas)))
    _importar(client, [_linha('11111111', 'ALFA LTDA')])
    pid = _id(server, '11111111')
    client.post('/api/prospeccao/rota/paradas', json={'prospect_id': pid})
    r = client.post('/api/prospeccao/rota/otimizar', json={}).get_json()
    assert r['paradas'][0]['lat'] == -20.85 and not r['avisos']
    assert server.scalar("SELECT SUM(qtd) FROM geocode_uso") == 2   # a tentativa que falhou também conta


def test_coordenadas_do_ibge_so_melhoram_a_localizacao(client, server):
    _importar(client, [_linha('11111111', 'SEM LOCAL'), _linha('22222222', 'CIDADE'),
                       _linha('33333333', 'NUMERO GOOGLE'), _linha('44444444', 'MANUAL')])
    server.execute("UPDATE prospects SET lat=-20.0, lng=-40.5, geo_precisao='municipio' WHERE cnpj_basico='22222222'")
    server.execute("UPDATE prospects SET lat=-20.1, lng=-40.6, geo_precisao='endereco' WHERE cnpj_basico='33333333'")
    server.execute("UPDATE prospects SET lat=-20.2, lng=-40.7, geo_precisao='manual' WHERE cnpj_basico='44444444'")
    txt = ("#coordenadas;cnefe2022\ncnpj_basico;lat;lng;precisao\n"
           "11111111;-20.85;-41.11;rua\n22222222;-20.86;-41.12;endereco\n"
           "33333333;-20.87;-41.13;cep\n44444444;-20.88;-41.14;endereco\n"
           "55555555;-20.89;-41.15;endereco\n99999999;-10.0;-50.0;endereco\n")
    r = client.post('/api/prospeccao/importar', content_type='multipart/form-data',
                    data={'arquivo': (io.BytesIO(gzip.compress(txt.encode())), 'coords.csv.gz')}).get_json()
    assert r['coordenadas'] and r['linhas'] == 5 and r['atualizadas'] == 2   # fora do ES é descartada
    geo = {x['cnpj_basico']: (x['lat'], x['geo_precisao']) for x in
           server.q_all("SELECT cnpj_basico, lat, geo_precisao FROM prospects")}
    assert geo['11111111'] == (-20.85, 'rua')         # não tinha: ganhou
    assert geo['22222222'] == (-20.86, 'endereco')    # cidade → número: melhorou
    assert geo['33333333'] == (-20.1, 'endereco')     # Google no número não é trocado por CEP
    assert geo['44444444'] == (-20.2, 'manual')       # corrigida à mão nunca muda


def test_supermercado_vira_setor_proprio_mesmo_com_arquivo_antigo(client, server):
    l = _linha('11111111', 'MERCADO LTDA').replace('Atacado/distribuição', 'Varejo').replace('4639701', '4711302')
    _importar(client, [l, _linha('22222222', 'ATACADO LTDA')])
    setores = {x['cnpj_basico']: x['setor'] for x in server.q_all("SELECT cnpj_basico, setor FROM prospects")}
    assert setores == {'11111111': 'Supermercados', '22222222': 'Atacado/distribuição'}
    j = client.get('/api/prospeccao/filtros').get_json()
    assert 'Supermercados' in [s['v'] for s in j['setores']]
