"""Prospecção — painel de visitas do comercial (API).

Registrado pelo server.py com `registrar(app, h)`, onde `h` traz os helpers do servidor
(db, q_all, q_one, execute, login_required, ...). Assim este módulo não importa o server.py
(que roda como __main__ em produção e seria carregado duas vezes).

Serviços externos (opcionais; sem eles o painel funciona com menos recursos):
- GOOGLE_MAPS_API_KEY: geocodificação dos endereços (teto mensal em parametros.pros_geocode_limite)
- ORS_API_KEY (+ ORS_BASE_URL): matriz de tempo real de estrada (openrouteservice); a ordem é calculada aqui
"""
import logging
import math
import os
import threading
import time
from datetime import date, datetime, timedelta

import requests
from dotenv import load_dotenv
from flask import jsonify, request, session, Response
from psycopg2.extras import RealDictCursor, execute_values

import prospeccao_core as core

log = logging.getLogger('gestao-joga.prospeccao')
load_dotenv()  # o server.py carrega o .env depois de importar este módulo

GOOGLE_KEY = os.getenv('GOOGLE_MAPS_API_KEY', '').strip()
ORS_KEY = os.getenv('ORS_API_KEY', '').strip()
ORS_BASE = os.getenv('ORS_BASE_URL', 'https://api.heigit.org/openrouteservice').rstrip('/')
GEOCODE_URL = 'https://maps.googleapis.com/maps/api/geocode/json'
# Quem pode gastar cota do Google (localizar endereços, mudar o teto). Os demais usam o que já
# está localizado; parada sem localização vai para o fim da rota. E-mails separados por vírgula.
GOOGLE_LIBERADO = {e.strip().lower() for e in
                   os.getenv('PROS_GOOGLE_EMAILS', 'ggabriel.milho@gmail.com').split(',') if e.strip()}

CAMPOS_RECEITA = ['cnpj', 'razao_social', 'nome_fantasia', 'setor', 'cnae', 'cnae_descricao', 'municipio',
                  'municipios_es', 'bairro', 'endereco', 'cep', 'telefone1', 'telefone2', 'email', 'porte',
                  'simples', 'capital_social', 'estab_brasil', 'estab_es', 'uf_matriz', 'atacado_sec',
                  'abertura', 'nota', 'faixa']

LISTA_CAMPOS = """p.id, p.razao_social, p.nome_fantasia, p.setor, p.municipio, p.bairro, p.faixa, p.nota,
                  p.status, p.proximo_em, p.proximo_passo, p.telefone1, p.lat, p.lng, p.ultimo_contato_em,
                  p.ativo_receita, p.porte, p.capital_social, p.estab_brasil, p.erp"""

_geo = {'rodando': False, 'feitos': 0, 'total': 0, 'sem_resultado': 0, 'erro': None, 'inicio': None}
_geo_lock = threading.Lock()


def registrar(app, h):  # noqa: C901 — um registro de rotas, lido de cima para baixo
    login_required, ErroApi = h.login_required, h.ErroApi

    # ── utilidades ────────────────────────────────────────────────────
    def _lista(nome):
        v = request.args.get(nome, '')
        return [x for x in v.split(',') if x]

    def _pode_google():
        if not GOOGLE_KEY:
            return False
        email = h.scalar("SELECT lower(email) FROM usuarios WHERE id = %s", (session.get('user_id'),))
        return email in GOOGLE_LIBERADO

    def _exigir_google():
        if not GOOGLE_KEY:
            raise ErroApi('Falta a chave do Google (GOOGLE_MAPS_API_KEY) no servidor')
        if not _pode_google():
            raise ErroApi('Localizar endereços gasta cota do Google: só o administrador libera', 403)

    def _config():
        c = h.q_one("""SELECT pros_msg_whatsapp, pros_origem_nome, pros_origem_lat, pros_origem_lng,
                              COALESCE(pros_visita_min, 40) AS pros_visita_min,
                              COALESCE(pros_inicio, '08:30') AS pros_inicio,
                              COALESCE(pros_geocode_limite, 5000) AS pros_geocode_limite
                       FROM parametros WHERE id = 1""") or {}
        return c

    def _filtros_sql(args=None):
        """WHERE comum da lista, do mapa e do export. Devolve (sql, params, ponto_perto)."""
        w, prm = [], []
        q = (request.args.get('q') or '').strip()
        if q:
            dig = core.so_digitos(q)
            if len(dig) >= 5:
                w.append("(p.cnpj LIKE %s OR p.razao_social ILIKE %s OR p.nome_fantasia ILIKE %s)")
                prm += [dig + '%', f'%{q}%', f'%{q}%']
            else:
                w.append("(p.razao_social ILIKE %s OR p.nome_fantasia ILIKE %s OR p.bairro ILIKE %s)")
                prm += [f'%{q}%'] * 3
        for nome, col in (('faixa', 'p.faixa'), ('setor', 'p.setor'), ('municipio', 'p.municipio'),
                          ('status', 'p.status')):
            vals = _lista(nome)
            if vals:
                w.append(f"{col} = ANY(%s)")
                prm.append(vals)
        ret = request.args.get('retorno')
        if ret == 'hoje':
            w.append("p.proximo_em <= CURRENT_DATE AND p.status NOT IN ('cliente','descartado')")
        elif ret == 'semana':
            w.append("p.proximo_em <= CURRENT_DATE + 7 AND p.status NOT IN ('cliente','descartado')")
        if request.args.get('nunca') == '1':
            w.append("p.ultimo_contato_em IS NULL AND p.status = 'novo'")
        if request.args.get('com_geo') == '1':
            w.append("p.lat IS NOT NULL")
        if request.args.get('inativos') != '1':
            w.append("(p.ativo_receita OR p.status <> 'novo')")
        if request.args.get('descartados') != '1' and 'descartado' not in _lista('status'):
            w.append("p.status <> 'descartado'")
        perto = None
        if request.args.get('perto'):
            try:
                lat, lng = (float(x) for x in request.args['perto'].split(','))
                raio = min(max(float(request.args.get('raio', 5)), 0.5), 100)
            except ValueError:
                raise ErroApi('Localização inválida')
            dlat, dlng = raio / 111.0, raio / (111.0 * max(0.2, abs(math.cos(math.radians(lat)))))
            w.append("p.lat BETWEEN %s AND %s AND p.lng BETWEEN %s AND %s")
            prm += [lat - dlat, lat + dlat, lng - dlng, lng + dlng]
            perto = (lat, lng, raio)
        return (' AND '.join(w) or 'TRUE'), prm, perto

    def _dist_sql(perto):
        if not perto:
            return 'NULL::float', []
        lat, lng, _ = perto
        return ("""(6371 * 2 * ASIN(SQRT(POWER(SIN(RADIANS(p.lat - %s) / 2), 2)
                    + COS(RADIANS(%s)) * COS(RADIANS(p.lat)) * POWER(SIN(RADIANS(p.lng - %s) / 2), 2))))""",
                [lat, lat, lng])

    def _texto(v, maximo):
        if v is None:
            return None
        s = str(v).strip()
        return s[:maximo] or None

    def _int_opt(nome):
        def f(v):
            if v in (None, ''):
                return None
            try:
                n = int(v)
            except (TypeError, ValueError):
                raise ErroApi(f'{nome} inválido')
            if n < 0 or n > 1_000_000:
                raise ErroApi(f'{nome} fora do esperado')
            return n
        return f

    # ── Resumo / filtros ──────────────────────────────────────────────
    @app.route('/api/prospeccao/resumo')
    @login_required
    def pros_resumo():
        r = h.q_one("""
            SELECT COUNT(*) FILTER (WHERE ativo_receita OR status <> 'novo') AS total,
                   COUNT(*) FILTER (WHERE faixa = 'A' AND status = 'novo' AND ativo_receita) AS a_novos,
                   COUNT(*) FILTER (WHERE proximo_em = CURRENT_DATE AND status NOT IN ('cliente','descartado')) AS retorno_hoje,
                   COUNT(*) FILTER (WHERE proximo_em < CURRENT_DATE AND status NOT IN ('cliente','descartado')) AS retorno_atrasado,
                   COUNT(*) FILTER (WHERE lat IS NOT NULL) AS geocodificados,
                   MAX(base_mes) AS base_mes
            FROM prospects""") or {}
        r['por_status'] = {x['status']: x['n'] for x in h.q_all(
            "SELECT status, COUNT(*) AS n FROM prospects WHERE ativo_receita OR status <> 'novo' GROUP BY status")}
        r['por_faixa'] = {x['faixa']: x['n'] for x in h.q_all(
            "SELECT faixa, COUNT(*) AS n FROM prospects WHERE ativo_receita GROUP BY faixa")}
        r['rota_hoje'] = h.scalar("SELECT COUNT(*) FROM rota_paradas WHERE usuario_id = %s AND data = CURRENT_DATE",
                                  (session['user_id'],))
        r['semana'] = h.q_one("""
            SELECT COUNT(*) FILTER (WHERE tipo IN ('ligacao','whatsapp','email')) AS contatos,
                   COUNT(*) FILTER (WHERE tipo = 'visita') AS visitas
            FROM prospect_interacoes WHERE criado_em >= date_trunc('week', NOW())""")
        cfg = _config()
        r['geocode_mes'] = h.scalar("SELECT qtd FROM geocode_uso WHERE mes = %s", (date.today().strftime('%Y-%m'),)) or 0
        r['geocode_limite'] = cfg.get('pros_geocode_limite')
        r['google_ok'], r['ors_ok'] = bool(GOOGLE_KEY), bool(ORS_KEY)
        return jsonify({'ok': True, **r})

    @app.route('/api/prospeccao/filtros')
    @login_required
    def pros_filtros():
        setores = h.q_all("SELECT setor AS v, COUNT(*) AS n FROM prospects WHERE ativo_receita GROUP BY setor ORDER BY n DESC")
        munis = h.q_all("""SELECT municipio AS v, COUNT(*) AS n FROM prospects WHERE ativo_receita
                           GROUP BY municipio ORDER BY municipio""")
        return jsonify({'ok': True, 'setores': setores, 'municipios': munis, 'status': [
            {'v': s, 'rotulo': core.STATUS_ROTULO[s]} for s in core.STATUS]})

    # ── Lista / mapa / export ─────────────────────────────────────────
    @app.route('/api/prospeccao/prospects')
    @login_required
    def pros_lista():
        where, prm, perto = _filtros_sql()
        dist, dprm = _dist_sql(perto)
        ordem = request.args.get('ordem') or ('distancia' if perto else 'nota')
        order_by = {
            'distancia': 'distancia_km NULLS LAST, p.nota DESC',
            'retorno': 'p.proximo_em NULLS LAST, p.nota DESC',
            'recente': 'p.ultimo_contato_em DESC NULLS LAST',
            'nome': 'COALESCE(NULLIF(p.nome_fantasia, \'\'), p.razao_social)',
        }.get(ordem, "(p.faixa = 'G'), p.nota DESC, p.capital_social DESC")
        limite = min(max(int(request.args.get('limite', 50) or 50), 1), 500)
        offset = max(int(request.args.get('offset', 0) or 0), 0)
        filtro_raio = ''
        if perto:
            filtro_raio = f"WHERE distancia_km <= {float(perto[2])}"
        sql = f"""
            SELECT * FROM (
                SELECT {LISTA_CAMPOS}, {dist} AS distancia_km,
                       EXISTS (SELECT 1 FROM rota_paradas r WHERE r.prospect_id = p.id
                               AND r.usuario_id = %s AND r.data = CURRENT_DATE) AS na_rota_hoje,
                       COUNT(*) OVER () AS total
                FROM prospects p WHERE {where}
            ) x {filtro_raio}
            ORDER BY {order_by.replace('p.', 'x.').replace('distancia_km', 'x.distancia_km')}
            LIMIT %s OFFSET %s"""
        rows = h.q_all(sql, dprm + [session['user_id']] + prm + [limite, offset])
        total = rows[0]['total'] if rows else 0
        if perto:  # o COUNT(*) OVER veio antes do corte do raio: recontar
            total = h.scalar(f"SELECT COUNT(*) FROM (SELECT {dist} AS distancia_km FROM prospects p WHERE {where}) x "
                             f"{filtro_raio}", dprm + prm)
        for r in rows:
            r.pop('total', None)
        return jsonify({'ok': True, 'rows': rows, 'total': total})

    @app.route('/api/prospeccao/mapa')
    @login_required
    def pros_mapa():
        where, prm, perto = _filtros_sql()
        rows = h.q_all(f"""SELECT p.id, p.lat, p.lng, p.faixa, p.status,
                                  COALESCE(NULLIF(p.nome_fantasia, ''), p.razao_social) AS nome, p.municipio
                           FROM prospects p WHERE {where} AND p.lat IS NOT NULL
                           ORDER BY (p.faixa = 'G'), p.nota DESC LIMIT 4000""", prm)
        sem_geo = h.scalar(f"SELECT COUNT(*) FROM prospects p WHERE {where} AND p.lat IS NULL", prm)
        return jsonify({'ok': True, 'rows': rows, 'sem_geo': sem_geo})

    @app.route('/api/prospeccao/export.csv')
    @login_required
    def pros_export():
        import csv
        import io
        where, prm, _ = _filtros_sql()
        rows = h.q_all(f"""SELECT p.razao_social, p.nome_fantasia, p.cnpj, p.faixa, p.nota, p.setor, p.municipio,
                                  p.bairro, p.endereco, p.telefone1, p.telefone2, p.email, p.contato_nome,
                                  p.contato_telefone, p.status, p.proximo_em, p.proximo_passo
                           FROM prospects p WHERE {where}
                           ORDER BY (p.faixa = 'G'), p.nota DESC LIMIT 20000""", prm)
        buf = io.StringIO()
        buf.write('﻿')
        w = csv.writer(buf, delimiter=';')
        w.writerow(['Razao social', 'Fantasia', 'CNPJ', 'Faixa', 'Nota', 'Setor', 'Municipio', 'Bairro', 'Endereco',
                    'Telefone', 'Telefone 2', 'E-mail', 'Contato', 'Tel. contato', 'Status', 'Retorno', 'Proximo passo'])
        for r in rows:
            w.writerow([r['razao_social'], r['nome_fantasia'] or '', r['cnpj'], r['faixa'], r['nota'], r['setor'],
                        r['municipio'], r['bairro'] or '', r['endereco'] or '', r['telefone1'] or '',
                        r['telefone2'] or '', r['email'] or '', r['contato_nome'] or '', r['contato_telefone'] or '',
                        core.STATUS_ROTULO.get(r['status'], r['status']), r['proximo_em'] or '',
                        r['proximo_passo'] or ''])
        return Response(buf.getvalue(), mimetype='text/csv',
                        headers={'Content-Disposition': 'attachment; filename=prospects.csv'})

    # ── Ficha ─────────────────────────────────────────────────────────
    def _ficha(pid):
        p = h.q_one("SELECT * FROM prospects WHERE id = %s", (pid,))
        if not p:
            raise ErroApi('Empresa não encontrada', 404)
        cfg = _config()
        texto = core.texto_whatsapp(cfg.get('pros_msg_whatsapp'), p)
        tels = []
        for rot, t in (('Contato', p.get('contato_telefone')), ('Telefone', p.get('telefone1')),
                       ('Telefone 2', p.get('telefone2'))):
            if t and core.so_digitos(t) not in [core.so_digitos(x['numero']) for x in tels]:
                tels.append({'rotulo': rot, 'numero': t, 'tel': 'tel:+' + (core.telefone_whatsapp(t) or core.so_digitos(t)),
                             'whatsapp': core.link_whatsapp(t, texto), 'celular': core.eh_celular(t)})
        p['telefones'] = tels
        p['navegar'] = core.link_navegar(p)
        p['endereco_completo'] = core.endereco_busca(p)
        p['interacoes'] = h.q_all("""
            SELECT i.id, i.tipo, i.resultado, i.nota, i.criado_em, i.lat IS NOT NULL AS com_local,
                   u.nome AS usuario
            FROM prospect_interacoes i LEFT JOIN usuarios u ON u.id = i.usuario_id
            WHERE i.prospect_id = %s ORDER BY i.criado_em DESC, i.id DESC LIMIT 100""", (pid,))
        p['na_rota_hoje'] = bool(h.scalar(
            "SELECT 1 FROM rota_paradas WHERE prospect_id = %s AND usuario_id = %s AND data = CURRENT_DATE",
            (pid, session['user_id'])))
        return p

    @app.route('/api/prospeccao/prospects/<int:pid>')
    @login_required
    def pros_detalhe(pid):
        return jsonify({'ok': True, 'prospect': _ficha(pid)})

    def _status(v):
        if v not in core.STATUS:
            raise ErroApi('Status inválido')
        return v

    def _data_opt(v):
        if v in (None, ''):
            return None
        d = h.parse_date(v)
        if not d:
            raise ErroApi('Data inválida')
        return d

    REGRAS_PUT = {
        'status': _status,
        'motivo_descarte': lambda v: _texto(v, 255),
        'proximo_em': _data_opt,
        'proximo_passo': lambda v: _texto(v, 255),
        'contato_nome': lambda v: _texto(v, 120),
        'contato_cargo': lambda v: _texto(v, 80),
        'contato_telefone': lambda v: _texto(v, 30),
        'contato_email': lambda v: _texto(v, 255),
        'erp': lambda v: _texto(v, 60),
        'qtd_vendedores': _int_opt('Nº de vendedores'),
        'qtd_skus': _int_opt('Nº de produtos'),
        'dor': lambda v: _texto(v, 2000),
        'observacoes': lambda v: _texto(v, 4000),
    }

    @app.route('/api/prospeccao/prospects/<int:pid>', methods=['PUT'])
    @login_required
    def pros_atualizar(pid):
        d = h.corpo()
        campos = {k: f(d[k]) for k, f in REGRAS_PUT.items() if k in d}
        if 'lat' in d or 'lng' in d:  # local corrigido à mão (pino arrastado / "estou aqui")
            try:
                lat, lng = float(d.get('lat')), float(d.get('lng'))
            except (TypeError, ValueError):
                raise ErroApi('Local inválido')
            if not core.dentro_do_es(lat, lng):
                raise ErroApi('O local fica fora do ES')
            campos.update(lat=lat, lng=lng, geo_precisao='manual')
        if not campos:
            raise ErroApi('Nada para alterar')
        with h.db() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM prospects WHERE id = %s FOR UPDATE", (pid,))
            antes = cur.fetchone()
            if not antes:
                raise ErroApi('Empresa não encontrada', 404)
            novo_status = campos.get('status')
            if novo_status and novo_status != antes['status']:
                campos['status_em'] = datetime.now()
                if novo_status == 'descartado' and not (campos.get('motivo_descarte') or antes['motivo_descarte']):
                    raise ErroApi('Diga o motivo do descarte')
                if novo_status == 'cliente':
                    campos['cliente_em'] = date.today()
                    if not antes['contato_id']:
                        campos['contato_id'] = _criar_contato(cur, antes, campos)
            if 'geo_precisao' in campos:
                campos['geo_em'] = datetime.now()
            campos['atualizado_em'] = datetime.now()
            sets = ', '.join(f"{k} = %s" for k in campos)
            cur.execute(f"UPDATE prospects SET {sets} WHERE id = %s", (*campos.values(), pid))
            h.registrar(cur, 'editar', 'prospect', pid,
                        {k: str(antes.get(k)) for k in campos if k not in ('atualizado_em', 'status_em', 'geo_em')})
        return jsonify({'ok': True, 'prospect': _ficha(pid)})

    def _criar_contato(cur, p, campos):
        """Prospect virou cliente: cria (ou reaproveita) o contato do financeiro pelo CNPJ."""
        doc = p['cnpj']
        cur.execute("SELECT id FROM contatos WHERE documento = %s ORDER BY id LIMIT 1", (doc,))
        achou = cur.fetchone()
        if achou:
            return achou['id']
        nome = (p['nome_fantasia'] or p['razao_social'] or '')[:255]
        cur.execute("""INSERT INTO contatos (nome, tipo, documento, email, telefone)
                       VALUES (%s, 'cliente', %s, %s, %s) RETURNING id""",
                    (nome, doc, campos.get('contato_email') or p['contato_email'] or p['email'],
                     campos.get('contato_telefone') or p['contato_telefone'] or p['telefone1']))
        return cur.fetchone()['id']

    # ── Interações (CRM) ──────────────────────────────────────────────
    @app.route('/api/prospeccao/prospects/<int:pid>/interacoes', methods=['POST'])
    @login_required
    def pros_interacao(pid):
        d = h.corpo()
        tipo = d.get('tipo')
        if tipo not in core.TIPOS:
            raise ErroApi('Tipo de contato inválido')
        uuid = _texto(d.get('client_uuid'), 40)
        lat = lng = None
        if d.get('lat') is not None and d.get('lng') is not None:
            try:
                lat, lng = float(d['lat']), float(d['lng'])
            except (TypeError, ValueError):
                lat = lng = None
        status_pedido = d.get('status')
        if status_pedido is not None and status_pedido not in core.STATUS:
            raise ErroApi('Status inválido')
        with h.db() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, status FROM prospects WHERE id = %s FOR UPDATE", (pid,))
            p = cur.fetchone()
            if not p:
                raise ErroApi('Empresa não encontrada', 404)
            # A data vem do celular quando o registro ficou na fila sem sinal
            quando = None
            if d.get('quando'):
                try:
                    quando = datetime.fromisoformat(str(d['quando'])[:19])
                    if quando > datetime.now() + timedelta(minutes=5) or quando < datetime.now() - timedelta(days=30):
                        quando = None
                except ValueError:
                    quando = None
            cur.execute("""INSERT INTO prospect_interacoes
                               (prospect_id, usuario_id, tipo, resultado, nota, lat, lng, client_uuid, criado_em)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s, COALESCE(%s, NOW()))
                           ON CONFLICT (client_uuid) DO NOTHING RETURNING id""",
                        (pid, session['user_id'], tipo, _texto(d.get('resultado'), 40), _texto(d.get('nota'), 4000),
                         lat, lng, uuid, quando))
            novo = cur.fetchone()
            if not novo:  # mesmo registro reenviado pela fila offline
                return jsonify({'ok': True, 'duplicado': True})
            campos = {'atualizado_em': datetime.now()}
            if tipo != 'nota':
                campos['ultimo_contato_em'] = quando or datetime.now()
            novo_status = status_pedido or core.status_apos_interacao(p['status'], tipo)
            if novo_status != p['status']:
                campos['status'] = novo_status
                campos['status_em'] = datetime.now()
                if novo_status == 'cliente':
                    cur.execute("SELECT * FROM prospects WHERE id = %s", (pid,))
                    campos['cliente_em'] = date.today()
                    campos['contato_id'] = _criar_contato(cur, cur.fetchone(), {})
            if 'motivo_descarte' in d:
                campos['motivo_descarte'] = _texto(d.get('motivo_descarte'), 255)
            if campos.get('status') == 'descartado' and not campos.get('motivo_descarte'):
                campos['motivo_descarte'] = _texto(d.get('resultado'), 255) or 'Sem motivo informado'
            if 'proximo_em' in d:
                campos['proximo_em'] = _data_opt(d.get('proximo_em'))
                campos['proximo_passo'] = _texto(d.get('proximo_passo'), 255)
            sets = ', '.join(f"{k} = %s" for k in campos)
            cur.execute(f"UPDATE prospects SET {sets} WHERE id = %s", (*campos.values(), pid))
            if tipo == 'visita':
                cur.execute("""UPDATE rota_paradas SET visitado_em = COALESCE(visitado_em, NOW())
                               WHERE prospect_id = %s AND usuario_id = %s AND data = CURRENT_DATE""",
                            (pid, session['user_id']))
        return jsonify({'ok': True, 'id': novo['id'], 'status': novo_status})

    @app.route('/api/prospeccao/interacoes/<int:iid>', methods=['DELETE'])
    @login_required
    def pros_interacao_excluir(iid):
        with h.db() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("DELETE FROM prospect_interacoes WHERE id = %s RETURNING prospect_id, tipo, resultado, nota",
                        (iid,))
            r = cur.fetchone()
            if not r:
                raise ErroApi('Registro não encontrado', 404)
            h.registrar(cur, 'excluir', 'prospect_interacao', iid, r)
        return jsonify({'ok': True})

    # ── Importação da base ────────────────────────────────────────────
    @app.route('/api/prospeccao/importar', methods=['POST'])
    @login_required
    def pros_importar():
        arq = request.files.get('arquivo')
        if not arq:
            raise ErroApi('Envie o arquivo prospects_es_AAAA-MM.csv.gz')
        conteudo = arq.read()
        if core.eh_arquivo_coordenadas(conteudo):
            return _importar_coordenadas(conteudo)
        try:
            base_mes, linhas = core.ler_importacao(conteudo)
        except core.ErroImportacao as e:
            raise ErroApi(str(e))
        cols = ['cnpj_basico'] + CAMPOS_RECEITA
        atualiza = ', '.join(f"{c} = EXCLUDED.{c}" for c in CAMPOS_RECEITA)
        # endereço mudou → a coordenada antiga não vale mais (exceto a corrigida à mão)
        geo_reset = """, lat = CASE WHEN prospects.geo_precisao = 'manual' THEN prospects.lat
                                    WHEN prospects.endereco IS DISTINCT FROM EXCLUDED.endereco
                                      OR prospects.cep IS DISTINCT FROM EXCLUDED.cep THEN NULL ELSE prospects.lat END,
                          lng = CASE WHEN prospects.geo_precisao = 'manual' THEN prospects.lng
                                    WHEN prospects.endereco IS DISTINCT FROM EXCLUDED.endereco
                                      OR prospects.cep IS DISTINCT FROM EXCLUDED.cep THEN NULL ELSE prospects.lng END"""
        sql = f"""INSERT INTO prospects ({', '.join(cols)}, base_mes, novo_em, status, ativo_receita)
                  VALUES %s
                  ON CONFLICT (cnpj_basico) DO UPDATE SET {atualiza}, base_mes = EXCLUDED.base_mes,
                       ativo_receita = true, atualizado_em = NOW() {geo_reset}
                  RETURNING (xmax = 0) AS inserido"""
        valores = [tuple(l[c] for c in cols) + (base_mes, base_mes, 'cliente' if l['ja_cliente'] else 'novo', True)
                   for l in linhas]
        inseridos = 0
        with h.db() as conn, conn.cursor() as cur:
            primeira = h.scalar("SELECT COUNT(*) FROM prospects") == 0
            for i in range(0, len(valores), 2000):
                res = execute_values(cur, sql, valores[i:i + 2000], page_size=2000, fetch=True)
                inseridos += sum(1 for r in res if r[0])
            cur.execute("""UPDATE prospects SET ativo_receita = false
                           WHERE ativo_receita AND base_mes IS DISTINCT FROM %s""", (base_mes,))
            sairam = cur.rowcount
            cur.execute(core.SQL_SETOR_SUPERMERCADO)  # vale até para arquivo gerado antes da separação
            if primeira:  # na 1ª carga ninguém é "novo na base"
                cur.execute("UPDATE prospects SET novo_em = NULL")
            h.registrar(cur, 'importar', 'prospects', None,
                        {'base_mes': base_mes, 'linhas': len(linhas), 'inseridos': inseridos, 'sairam': sairam})
        return jsonify({'ok': True, 'base_mes': base_mes, 'linhas': len(linhas), 'inseridos': inseridos,
                        'atualizados': len(linhas) - inseridos, 'sairam': sairam})

    def _importar_coordenadas(conteudo):
        """Coordenadas vindas de fora (CNEFE/IBGE): só melhora, nunca piora a precisão atual."""
        try:
            fonte, linhas = core.ler_coordenadas(conteudo)
        except core.ErroImportacao as e:
            raise ErroApi(str(e))
        rank = "CASE {} " + ' '.join(f"WHEN '{k}' THEN {v}" for k, v in core.PRECISAO_RANK.items()) + " ELSE 0 END"
        with h.db() as conn, conn.cursor() as cur:
            res = execute_values(cur, f"""
                UPDATE prospects p SET lat = v.lat, lng = v.lng, geo_precisao = v.prec, geo_em = NOW()
                FROM (VALUES %s) AS v(cnpj_basico, lat, lng, prec)
                WHERE p.cnpj_basico = v.cnpj_basico
                  AND {rank.format('v.prec')} > {rank.format('p.geo_precisao')}
                RETURNING p.id""", linhas, page_size=2000, fetch=True)
            atualizadas = len(res)
            h.registrar(cur, 'importar', 'prospects_coordenadas', None,
                        {'fonte': fonte, 'linhas': len(linhas), 'atualizadas': atualizadas})
        return jsonify({'ok': True, 'coordenadas': True, 'fonte': fonte, 'linhas': len(linhas),
                        'atualizadas': atualizadas})

    # ── Geocodificação (Google) ───────────────────────────────────────
    def _reservar_geocode(n=1):
        """Conta a chamada no mês; recusa se passar do teto."""
        mes = date.today().strftime('%Y-%m')
        limite = _config().get('pros_geocode_limite') or 5000
        with h.db() as conn, conn.cursor() as cur:
            cur.execute("""INSERT INTO geocode_uso (mes, qtd) VALUES (%s, 0) ON CONFLICT (mes) DO NOTHING""", (mes,))
            cur.execute("UPDATE geocode_uso SET qtd = qtd + %s WHERE mes = %s AND qtd + %s <= %s RETURNING qtd",
                        (n, mes, n, limite))
            return cur.fetchone() is not None

    # Falhas momentâneas do Google: tenta de novo com espera crescente antes de desistir do lote
    GOOGLE_TRANSITORIO = ('UNKNOWN_ERROR', 'OVER_QUERY_LIMIT')

    def _google(endereco, tentativas=4):
        for n in range(tentativas):
            if not _reservar_geocode():
                raise ErroApi('Teto mensal de geocodificação atingido (ajuste em ⚙ Base)', 429)
            try:
                r = requests.get(GEOCODE_URL, params={
                    'address': endereco, 'key': GOOGLE_KEY, 'region': 'br', 'language': 'pt-BR',
                    'components': 'country:BR|administrative_area:ES'}, timeout=15)
                j = r.json()
            except (requests.RequestException, ValueError) as e:
                j = {'status': 'UNKNOWN_ERROR', 'error_message': str(e)[:120]}
            status = j.get('status')
            if status == 'OK':
                res = j['results'][0]
                loc = res['geometry']['location']
                return loc['lat'], loc['lng'], res['geometry'].get('location_type'), res.get('types', [])
            if status == 'ZERO_RESULTS':
                return None
            if status in GOOGLE_TRANSITORIO and n < tentativas - 1:
                time.sleep(2 * (n + 1))
                continue
            raise RuntimeError(f"Google: {status} {j.get('error_message', '')}".strip())

    def geocodificar(p):
        """(lat, lng, precisão) do endereço; cai para CEP e depois para o município."""
        tentativas = []
        if p.get('endereco'):
            tentativas.append(('endereco', core.endereco_busca(p) + ', Brasil'))
        if p.get('cep'):
            tentativas.append(('cep', f"{p['cep'][:5]}-{p['cep'][5:]}, {p.get('municipio') or ''} - ES, Brasil"))
        if p.get('municipio'):
            tentativas.append(('municipio', f"{p['municipio']} - ES, Brasil"))
        for precisao, texto in tentativas:
            res = _google(texto)
            if not res:
                continue
            lat, lng, tipo, tipos = res
            if not core.dentro_do_es(lat, lng):
                continue
            if precisao == 'endereco' and tipo == 'APPROXIMATE':
                # Google só achou cidade/bairro: guarda como aproximado (melhor que nada)
                precisao = 'bairro' if 'sublocality' in ' '.join(tipos) or 'neighborhood' in tipos else 'municipio'
            return lat, lng, precisao
        return None

    def _gravar_geo(pid, res):
        if res:
            h.execute("""UPDATE prospects SET lat = %s, lng = %s, geo_precisao = %s, geo_em = NOW()
                         WHERE id = %s AND COALESCE(geo_precisao, '') <> 'manual'""", (*res, pid))
        else:
            h.execute("UPDATE prospects SET geo_precisao = 'falhou', geo_em = NOW() WHERE id = %s", (pid,))

    def _rodar_geocode(ids):
        try:
            for pid in ids:
                p = h.q_one("SELECT id, endereco, bairro, municipio, cep FROM prospects WHERE id = %s", (pid,))
                if p:
                    res = geocodificar(p)
                    _gravar_geo(pid, res)
                    with _geo_lock:
                        _geo['feitos'] += 1
                        if not res:
                            _geo['sem_resultado'] += 1
                time.sleep(0.06)  # ~15/s, longe do limite do Google
        except ErroApi as e:
            _geo['erro'] = str(e)
        except Exception as e:  # noqa: BLE001 — registra e para o lote
            log.exception('Geocodificação parou')
            _geo['erro'] = str(e)[:300]
        finally:
            _geo['rodando'] = False

    @app.route('/api/prospeccao/geocodificar', methods=['POST'])
    @login_required
    def pros_geocodificar():
        _exigir_google()
        d = h.corpo()
        faixas = [f for f in (d.get('faixas') or ['A']) if f in ('A', 'B', 'C', 'G')]
        quantos = min(max(int(d.get('limite') or 500), 1), 5000)
        with _geo_lock:
            if _geo['rodando']:
                raise ErroApi('Já tem uma geocodificação rodando', 409)
            ids = [r['id'] for r in h.q_all("""
                SELECT id FROM prospects
                WHERE lat IS NULL AND geo_precisao IS NULL AND ativo_receita AND faixa = ANY(%s)
                  AND status <> 'descartado'
                ORDER BY faixa, nota DESC LIMIT %s""", (faixas, quantos))]
            _geo.update(rodando=bool(ids), feitos=0, total=len(ids), sem_resultado=0, erro=None,
                        inicio=datetime.now().isoformat(timespec='seconds'))
        if ids:
            threading.Thread(target=_rodar_geocode, args=(ids,), daemon=True).start()
        return jsonify({'ok': True, **_geo})

    @app.route('/api/prospeccao/geocodificar/status')
    @login_required
    def pros_geocodificar_status():
        return jsonify({'ok': True, **_geo})

    # ── Rota do dia ───────────────────────────────────────────────────
    def _data_rota(v):
        return h.parse_date(v, date.today())

    def _origem(cfg, corpo_origem=None):
        """Ponto de partida: o GPS do celular, senão o endereço configurado, senão Cachoeiro."""
        if corpo_origem and corpo_origem.get('lat') is not None:
            try:
                lat, lng = float(corpo_origem['lat']), float(corpo_origem['lng'])
                if core.dentro_do_es(lat, lng):
                    return {'lat': lat, 'lng': lng, 'nome': 'Minha localização'}
            except (TypeError, ValueError):
                pass
        if cfg.get('pros_origem_lat') is not None:
            return {'lat': cfg['pros_origem_lat'], 'lng': cfg['pros_origem_lng'],
                    'nome': cfg.get('pros_origem_nome') or 'Base'}
        if cfg.get('pros_origem_nome') and _pode_google():
            try:
                res = _google(cfg['pros_origem_nome'])
                if res and core.dentro_do_es(res[0], res[1]):
                    h.execute("UPDATE parametros SET pros_origem_lat = %s, pros_origem_lng = %s WHERE id = 1",
                              (res[0], res[1]))
                    return {'lat': res[0], 'lng': res[1], 'nome': cfg['pros_origem_nome']}
            except Exception:  # noqa: BLE001
                log.exception('Falha ao geocodificar a origem')
        return {'lat': core.CACHOEIRO[0], 'lng': core.CACHOEIRO[1], 'nome': 'Centro de Cachoeiro'}

    def _rota(dia, origem=None):
        cfg = _config()
        paradas = h.q_all("""
            SELECT r.id AS parada_id, r.ordem, r.eta_min, r.visitado_em, p.id, p.razao_social, p.nome_fantasia,
                   p.municipio, p.bairro, p.endereco, p.cep, p.lat, p.lng, p.geo_precisao, p.telefone1,
                   p.contato_telefone, p.faixa, p.status, p.proximo_passo
            FROM rota_paradas r JOIN prospects p ON p.id = r.prospect_id
            WHERE r.usuario_id = %s AND r.data = %s ORDER BY r.ordem, r.id""", (session['user_id'], dia))
        for p in paradas:
            p['navegar'] = core.link_navegar(p)
            tel = p.get('contato_telefone') or p.get('telefone1')
            p['tel'] = ('tel:+' + (core.telefone_whatsapp(tel) or core.so_digitos(tel))) if tel else None
        org = origem or ({'lat': cfg['pros_origem_lat'], 'lng': cfg['pros_origem_lng'],
                          'nome': cfg.get('pros_origem_nome')} if cfg.get('pros_origem_lat') is not None else None)
        pendentes = [p for p in paradas if not p['visitado_em']]
        return {'data': dia.isoformat(), 'paradas': paradas, 'origem': org,
                'inicio': cfg.get('pros_inicio'), 'visita_min': cfg.get('pros_visita_min'),
                'links_maps': core.links_google_maps(None, pendentes)}

    @app.route('/api/prospeccao/rota')
    @login_required
    def pros_rota():
        return jsonify({'ok': True, **_rota(_data_rota(request.args.get('data')))})

    @app.route('/api/prospeccao/rota/paradas', methods=['POST'])
    @login_required
    def pros_rota_add():
        d = h.corpo()
        dia = _data_rota(d.get('data'))
        ids = d.get('prospect_ids') or ([d['prospect_id']] if d.get('prospect_id') else [])
        try:
            ids = [int(x) for x in ids][:60]
        except (TypeError, ValueError):
            raise ErroApi('Empresa inválida')
        if not ids:
            raise ErroApi('Escolha ao menos uma empresa')
        with h.db() as conn, conn.cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(ordem), 0) FROM rota_paradas WHERE usuario_id = %s AND data = %s",
                        (session['user_id'], dia))
            ordem = cur.fetchone()[0]
            for pid in ids:
                ordem += 1
                cur.execute("""INSERT INTO rota_paradas (usuario_id, data, prospect_id, ordem)
                               SELECT %s, %s, id, %s FROM prospects WHERE id = %s
                               ON CONFLICT (usuario_id, data, prospect_id) DO NOTHING""",
                            (session['user_id'], dia, ordem, pid))
            cur.execute("UPDATE rota_paradas SET eta_min = NULL WHERE usuario_id = %s AND data = %s",
                        (session['user_id'], dia))
        return jsonify({'ok': True, **_rota(dia)})

    @app.route('/api/prospeccao/rota/paradas/<int:rid>', methods=['DELETE'])
    @login_required
    def pros_rota_del(rid):
        dia = h.scalar("DELETE FROM rota_paradas WHERE id = %s AND usuario_id = %s RETURNING data",
                       (rid, session['user_id']))
        if not dia:
            raise ErroApi('Parada não encontrada', 404)
        return jsonify({'ok': True, **_rota(dia)})

    @app.route('/api/prospeccao/rota/ordem', methods=['PUT'])
    @login_required
    def pros_rota_ordem():
        d = h.corpo()
        dia = _data_rota(d.get('data'))
        try:
            ids = [int(x) for x in d.get('ids') or []]
        except (TypeError, ValueError):
            raise ErroApi('Ordem inválida')
        with h.db() as conn, conn.cursor() as cur:
            for i, rid in enumerate(ids, 1):
                cur.execute("""UPDATE rota_paradas SET ordem = %s, eta_min = NULL
                               WHERE id = %s AND usuario_id = %s AND data = %s""", (i, rid, session['user_id'], dia))
        return jsonify({'ok': True, **_rota(dia)})

    @app.route('/api/prospeccao/rota/limpar', methods=['POST'])
    @login_required
    def pros_rota_limpar():
        dia = _data_rota(h.corpo().get('data'))
        h.execute("DELETE FROM rota_paradas WHERE usuario_id = %s AND data = %s", (session['user_id'], dia))
        return jsonify({'ok': True, **_rota(dia)})

    @app.route('/api/prospeccao/rota/otimizar', methods=['POST'])
    @login_required
    def pros_rota_otimizar():
        d = h.corpo()
        dia = _data_rota(d.get('data'))
        cfg = _config()
        origem = _origem(cfg, d.get('origem'))
        rota = _rota(dia)
        paradas = [p for p in rota['paradas'] if not p['visitado_em']]
        avisos = []
        # Paradas sem coordenada: tenta geocodificar agora (são poucas), só para quem pode gastar o Google
        pode_google = _pode_google()
        for p in paradas:
            if p['lat'] is None and pode_google and p.get('geo_precisao') != 'falhou':
                try:
                    res = geocodificar(p)
                    _gravar_geo(p['id'], res)
                    if res:
                        p['lat'], p['lng'] = res[0], res[1]
                except ErroApi as e:
                    avisos.append(str(e))
                    break
                except Exception:  # noqa: BLE001
                    log.exception('Geocodificação da parada falhou')
        com_geo = [(p['id'], p['lat'], p['lng']) for p in paradas if p['lat'] is not None]
        sem_geo = [p['id'] for p in paradas if p['lat'] is None]
        if sem_geo:
            avisos.append(f"{len(sem_geo)} parada(s) sem localização ficaram no fim da lista"
                          + ("" if pode_google else " (peça ao administrador para localizar)"))
        visita = cfg.get('pros_visita_min') or 40
        org = (origem['lat'], origem['lng'])
        # sem parada localizada não há o que ordenar (nem chamada ao ORS)
        metodo, minutos = ('estimativa' if com_geo else 'vazio'), None
        # Tempo real de estrada: matriz do ORS (1 chamada); a ordem é calculada aqui
        if ORS_KEY and com_geo and len(com_geo) + 1 <= core.ORS_MATRIZ_MAX_LOCAIS:
            try:
                r = requests.post(f"{ORS_BASE}/v2/matrix/driving-car", json=core.ors_corpo_matriz(org, com_geo),
                                  headers={'Authorization': ORS_KEY, 'Content-Type': 'application/json'}, timeout=40)
                if r.status_code == 200:
                    minutos, metodo = core.ors_ler_matriz_min(r.json()), 'ors'
                else:
                    log.warning('ORS matriz HTTP %s: %s', r.status_code, r.text[:300])
                    avisos.append(f'ORS indisponível (HTTP {r.status_code}); usei a estimativa por distância')
            except (requests.RequestException, ValueError, KeyError) as e:
                log.warning('ORS matriz falhou: %s', e)
                avisos.append('ORS não respondeu; usei a estimativa por distância')
        if minutos is None:
            minutos = core.matriz_estimada_min(org, com_geo)
        seq = core.ordenar_por_matriz(minutos)
        etas = core.chegadas(minutos, seq, visita)
        ordem_eta = [(com_geo[j - 1][0], eta) for j, eta in zip(seq, etas)]
        ordem_eta += [(pid, None) for pid in sem_geo]
        visitadas = [p for p in rota['paradas'] if p['visitado_em']]
        with h.db() as conn, conn.cursor() as cur:
            n = 0
            for p in visitadas:  # as já visitadas ficam no topo, na ordem em que estavam
                n += 1
                cur.execute("UPDATE rota_paradas SET ordem = %s WHERE id = %s", (n, p['parada_id']))
            por_pid = {p['id']: p['parada_id'] for p in paradas}
            for pid, eta in ordem_eta:
                n += 1
                cur.execute("UPDATE rota_paradas SET ordem = %s, eta_min = %s WHERE id = %s",
                            (n, eta, por_pid[pid]))
        out = _rota(dia, origem)
        out['links_maps'] = core.links_google_maps(origem if d.get('origem') is None else None,
                                                   [p for p in out['paradas'] if not p['visitado_em']])
        return jsonify({'ok': True, 'metodo': metodo, 'avisos': avisos, **out})

    # ── Números ───────────────────────────────────────────────────────
    @app.route('/api/prospeccao/numeros')
    @login_required
    def pros_numeros():
        semanas = h.q_all("""
            SELECT to_char(date_trunc('week', criado_em), 'YYYY-MM-DD') AS semana,
                   COUNT(*) FILTER (WHERE tipo = 'ligacao') AS ligacoes,
                   COUNT(*) FILTER (WHERE tipo = 'whatsapp') AS whatsapp,
                   COUNT(*) FILTER (WHERE tipo = 'email') AS emails,
                   COUNT(*) FILTER (WHERE tipo = 'visita') AS visitas
            FROM prospect_interacoes WHERE criado_em >= date_trunc('week', NOW()) - INTERVAL '7 weeks'
            GROUP BY 1 ORDER BY 1""")
        conv = """COUNT(*) AS total,
                  COUNT(*) FILTER (WHERE status <> 'novo') AS contatados,
                  COUNT(*) FILTER (WHERE status IN ('visitado','proposta','cliente')) AS visitados,
                  COUNT(*) FILTER (WHERE status IN ('proposta','cliente')) AS propostas,
                  COUNT(*) FILTER (WHERE status = 'cliente') AS clientes"""
        # quem já era cliente antes da prospecção (marcado na importação) não entra na conversão
        base = "FROM prospects WHERE NOT (status = 'cliente' AND status_em IS NULL)"
        por_faixa = h.q_all(f"SELECT faixa AS grupo, {conv} {base} GROUP BY faixa ORDER BY faixa")
        por_setor = h.q_all(f"""SELECT setor AS grupo, {conv} {base} GROUP BY setor
                                HAVING COUNT(*) FILTER (WHERE status <> 'novo') > 0 ORDER BY contatados DESC""")
        motivos = h.q_all("""SELECT motivo_descarte AS motivo, COUNT(*) AS n FROM prospects
                             WHERE status = 'descartado' GROUP BY 1 ORDER BY n DESC LIMIT 8""")
        erps = h.q_all("""SELECT erp, COUNT(*) AS n FROM prospects WHERE erp IS NOT NULL
                          GROUP BY erp ORDER BY n DESC LIMIT 12""")
        tempo = h.scalar("""
            SELECT AVG(p.cliente_em - f.primeiro)::float FROM prospects p
            JOIN (SELECT prospect_id, MIN(criado_em)::date AS primeiro FROM prospect_interacoes GROUP BY 1) f
              ON f.prospect_id = p.id
            WHERE p.status = 'cliente' AND p.cliente_em IS NOT NULL""")
        return jsonify({'ok': True, 'semanas': semanas, 'por_faixa': por_faixa, 'por_setor': por_setor,
                        'motivos': motivos, 'erps': erps, 'dias_ate_cliente': tempo})

    # ── Ajustes ───────────────────────────────────────────────────────
    @app.route('/api/prospeccao/config')
    @login_required
    def pros_config():
        c = _config()
        c['msg_padrao'] = core.MSG_WHATSAPP_PADRAO
        c['google_ok'], c['ors_ok'] = bool(GOOGLE_KEY), bool(ORS_KEY)
        c['pode_google'] = _pode_google()
        return jsonify({'ok': True, **c})

    @app.route('/api/prospeccao/config', methods=['PUT'])
    @login_required
    def pros_config_salvar():
        d = h.corpo()
        campos = {}
        if 'pros_msg_whatsapp' in d:
            campos['pros_msg_whatsapp'] = _texto(d['pros_msg_whatsapp'], 1500)
        if 'pros_origem_nome' in d:
            nome = _texto(d['pros_origem_nome'], 200)
            if nome != _config().get('pros_origem_nome'):
                campos.update(pros_origem_nome=nome, pros_origem_lat=None, pros_origem_lng=None)
        if 'pros_visita_min' in d:
            campos['pros_visita_min'] = h.int_faixa('Tempo de visita', 5, 240)(d['pros_visita_min'])
        if 'pros_inicio' in d:
            v = str(d['pros_inicio'] or '')[:5]
            if not (len(v) == 5 and v[2] == ':' and v[:2].isdigit() and v[3:].isdigit()):
                raise ErroApi('Horário inválido (use HH:MM)')
            campos['pros_inicio'] = v
        if 'pros_geocode_limite' in d and _pode_google():
            campos['pros_geocode_limite'] = h.int_faixa('Teto mensal', 0, 40000)(d['pros_geocode_limite'])
        if campos:
            sets = ', '.join(f"{k} = %s" for k in campos)
            h.execute(f"UPDATE parametros SET {sets} WHERE id = 1", tuple(campos.values()))
        return pros_config()
