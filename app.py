# -*- coding: utf-8 -*-
import os
import re
import sys
import json
import socket
import calendar
from datetime import datetime, timedelta, date
from functools import wraps, lru_cache

# ─── Converter Supabase direct URL para pooler URL (IPv4, melhor para serverless) ──
def _supabase_pooler_url(url):
    """
    Converte qualquer URL Supabase (direta ou pooler antigo) para o pooler correto.
    Pooler correto: aws-1-us-west-2 com projeto bxzwvvxhmknmgilcyqub
    """
    import re

    # Extrair senha de qualquer URL Supabase
    m = re.match(r'postgresql://[^:]+:(.+?)@', url)
    if not m:
        return url

    password = m.group(1)

    # Sempre usar o pooler correto (bxzwvvxhmknmgilcyqub / aws-1-us-west-2)
    # independente do URL original configurado
    if 'supabase.co' in url or 'supabase.com' in url:
        return (
            f'postgresql://postgres.bxzwvvxhmknmgilcyqub:{password}'
            f'@aws-1-us-west-2.pooler.supabase.com:6543/postgres?sslmode=require'
        )

    return url

from dotenv import load_dotenv
load_dotenv()

from dateutil.relativedelta import relativedelta
from flask import (Flask, render_template, request, redirect,
                   url_for, jsonify, flash, send_file, g, session)
from flask_login import (LoginManager, login_user, logout_user,
                         login_required, current_user)
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
import io
from io import BytesIO

from models import Colaborador, Ferias
from database import db, User, ColaboradorDB, FeriasDB, ERPProjetoDB, ERPModuloDB, ERPUnidadeDB, ERPAtividadeDB, ERPRepasseDB, ERPDespesaDB, ComissionamentoDB, PermissaoPerfil, VisitaDB, AppConfig, AgendaGestao
from validators import FeriasValidator
from analytics import FeriasAnalytics
from erp_models import Projeto, Modulo, Unidade, Atividade
from erp_validators import ProjetoValidator
from erp_analytics import ProjetoAnalytics

# ─── App & config ─────────────────────────────────────────────────────────────

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'dev-key-change-in-production')

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')

# Determinar qual banco usar
# Se DATABASE_URL estiver definido, usar sempre (Supabase/PostgreSQL)
# Caso contrário, usar SQLite local ou /tmp no Vercel
os.makedirs(DATA_DIR, exist_ok=True)

db_url = os.environ.get('DATABASE_URL', '')

if db_url:
    # Converter postgres:// para postgresql:// se necessário
    if db_url.startswith('postgres://'):
        db_url = db_url.replace('postgres://', 'postgresql://', 1)
    # Adicionar sslmode=require se não tiver
    if 'postgresql://' in db_url and 'sslmode' not in db_url:
        db_url += '?sslmode=require'
    # Converter Supabase direct → pooler (resolve problema IPv6 no Vercel)
    db_url = _supabase_pooler_url(db_url)
    # Driver explícito: SQLAlchemy 2.1+ passou a usar 'psycopg' (v3) como padrão
    # para postgresql://, mas o projeto instala psycopg2-binary. Sem isto, um build
    # novo no Vercel falha no import com "No module named 'psycopg'".
    if db_url.startswith('postgresql://'):
        db_url = 'postgresql+psycopg2://' + db_url[len('postgresql://'):]
else:
    # Usar SQLite (local ou /tmp no Vercel)
    is_vercel = os.environ.get('VERCEL') == '1'
    if is_vercel:
        db_url = 'sqlite:////tmp/ferias_data.db'
    else:
        db_url = f'sqlite:///{os.path.join(DATA_DIR, "ferias_data.db")}'

app.config['SQLALCHEMY_DATABASE_URI']        = db_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# ── Connection-pool tuning (Supabase pgBouncer + Vercel serverless) ───────────
if db_url.startswith('postgresql'):
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'pool_pre_ping':  True,
        'pool_recycle':   280,
        'pool_size':      3,        # slight increase for concurrent requests
        'max_overflow':   6,
        'pool_timeout':   15,
        'connect_args':   {'connect_timeout': 10, 'options': '-c statement_timeout=8000'},
    }

# ── Application-level cache (SimpleCache = in-process, no Redis needed) ───────
from flask_caching import Cache
app.config['CACHE_TYPE']             = 'SimpleCache'
app.config['CACHE_DEFAULT_TIMEOUT']  = 60   # 60 s default TTL

db.init_app(app)

# ── Cache init (after app config is set) ──────────────────────────────────────
cache = Cache(app)

# ─── Flask-Login ──────────────────────────────────────────────────────────────

login_manager = LoginManager(app)
login_manager.login_view         = 'login'
login_manager.login_message      = 'Faça login para acessar o sistema.'
login_manager.login_message_category = 'warning'

@login_manager.user_loader
def load_user(uid):
    try:
        return db.session.get(User, int(uid))
    except Exception:
        return None

# ─── Verificação de banco inicializado ────────────────────────────────────────

# ─── Inicialização do banco ───────────────────────────────────────────────────
# Comentado para permitir inicialização via endpoint
# with app.app_context():
#     db.create_all()
#     if User.query.count() == 0:
#         admin = User(
#             username=os.environ.get('ADMIN_USER', 'admin'),
#             nome='Gestor',
#             perfil='gestor',
#         )
#         admin.set_senha(os.environ.get('ADMIN_PASSWORD', 'admin123'))
#         db.session.add(admin)
#         db.session.commit()
#         print('[OK] Usuario gestor criado (username: admin)')

# ─── Decorators ───────────────────────────────────────────────────────────────

def gestor_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_gestor:
            flash('Acesso restrito ao gestor.', 'danger')
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return decorated

def can_manage_required(f):
    """Permite acesso a gestor, master e coordenador."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.can_manage:
            flash('Acesso restrito. Solicite ao gestor.', 'danger')
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return decorated


# ─── Sistema de Permissões Granular ───────────────────────────────────────────

def tem_permissao(codigo: str) -> bool:
    """Verifica se o usuário atual tem uma permissão específica.
    Gestor/Master sempre retornam True.
    Outros perfis consultam a tabela DB (com fallback para defaults)."""
    if not current_user.is_authenticated:
        return False
    if current_user.is_gestor:        # gestor ou master → acesso total
        return True
    perfil = current_user.perfil
    cache_attr = f'_pc_{perfil}'      # cache por request via Flask g
    if not hasattr(g, cache_attr):
        try:
            rows = PermissaoPerfil.query.filter_by(perfil=perfil).all()
            if rows:
                setattr(g, cache_attr, {r.codigo for r in rows})
            else:
                # tabela vazia → usar defaults codificados
                setattr(g, cache_attr, set(PERMISSOES_DEFAULT.get(perfil, [])))
        except Exception:
            setattr(g, cache_attr, set(PERMISSOES_DEFAULT.get(perfil, [])))
    return codigo in getattr(g, cache_attr)


def permission_required(codigo: str):
    """Decorator: exige permissão específica (verifica DB/defaults)."""
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if not current_user.is_authenticated:
                return redirect(url_for('login', next=request.url))
            if not tem_permissao(codigo):
                flash('Seu perfil não tem acesso a esta funcionalidade.', 'danger')
                return redirect(url_for('index'))
            return f(*args, **kwargs)
        return decorated
    return decorator


@app.context_processor
def inject_permissions():
    """Injeta tem_perm em todos os templates."""
    return {'tem_perm': tem_permissao}


@app.context_processor
def inject_integracao_badge():
    """Conta de projetos aguardando revisão (badge no menu). Cacheado 60s,
    só consulta para usuários gestores."""
    try:
        if not current_user.is_authenticated or not current_user.is_gestor:
            return {'integracao_pendentes': 0}
        n = cache.get('integracao_pendentes')
        if n is None:
            from database import IntegracaoSyncPendente
            n = IntegracaoSyncPendente.query.filter_by(status='pendente').count()
            cache.set('integracao_pendentes', n, timeout=60)
        return {'integracao_pendentes': n}
    except Exception:
        return {'integracao_pendentes': 0}


@app.context_processor
def inject_atividades_pendentes():
    """Conta atividades pendentes atribuídas ao usuário logado (badge no menu).
    Cacheado 30s por colaborador — evita um COUNT no banco a cada página."""
    try:
        if not current_user.is_authenticated or not current_user.colaborador_id:
            return {'atividades_pendentes_count': 0}
        ck = f'atv_pend_{current_user.colaborador_id}'
        n = cache.get(ck)
        if n is None:
            n = ERPAtividadeDB.query.filter_by(
                responsavel_id=current_user.colaborador_id,
                status_atividade='Aberta'
            ).count()
            cache.set(ck, n, timeout=30)
        return {'atividades_pendentes_count': n}
    except Exception:
        return {'atividades_pendentes_count': 0}


def _invalida_badge_atividades(*colaborador_ids):
    """Invalida o cache do badge de atividades dos colaboradores informados."""
    for cid in colaborador_ids:
        if cid:
            cache.delete(f'atv_pend_{cid}')


def _ressincronizar_sequences():
    """Ressincroniza as sequences (auto-incremento) de todas as tabelas com o
    MAX(id) atual. Necessário após importações/migrações que inserem linhas com
    id explícito (via merge), o que deixa o contador para trás e causa
    UniqueViolation na chave primária em novos inserts. Só roda em PostgreSQL."""
    if not db.engine.url.get_backend_name().startswith('postgresql'):
        return
    from sqlalchemy import text
    with db.engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT table_name, column_name FROM information_schema.columns
            WHERE table_schema = 'public' AND column_default LIKE 'nextval%'
        """)).fetchall()
        for tbl, col in rows:
            seq = conn.execute(text("SELECT pg_get_serial_sequence(:t, :c)"),
                               {'t': tbl, 'c': col}).scalar()
            if not seq:
                continue
            maxid = conn.execute(text(f'SELECT COALESCE(MAX("{col}"), 0) FROM "{tbl}"')).scalar()
            conn.execute(text('SELECT setval(:s, :v)'), {'s': seq, 'v': max(maxid, 1)})
        conn.commit()

# ─── Constantes ───────────────────────────────────────────────────────────────

CORES = [
    '#1e88e5', '#43a047', '#e53935', '#8e24aa', '#f4511e',
    '#00897b', '#3949ab', '#d81b60', '#6d4c41', '#039be5',
    '#7cb342', '#ef6c00',
]
CARGO_ORDEM = {'gerencia': 0, 'coordenador': 1, 'consultor': 2, 'estagiario': 3, 'outro': 4}
CARGO_LABEL = {
    'gerencia': 'Gerência', 'coordenador': 'Coordenadores',
    'consultor': 'Consultores', 'estagiario': 'Estagiários', 'outro': 'Outros',
}

# ─── Catálogo de Permissões Configuráveis ─────────────────────────────────────
# (secao, label descritivo)  — Master/Gestor sempre têm tudo, não aparecem aqui
from collections import OrderedDict

PERMISSOES_CATALOG = OrderedDict([
    # ── Dashboard ────────────────────────────────────────────────
    ('ver_dashboard',            ('Dashboard',       'Acessar o Dashboard inicial (visão geral)')),
    # ── Projetos ─────────────────────────────────────────────────
    ('ver_projetos',             ('Projetos',        'Ver lista e detalhes de projetos')),
    ('criar_projeto',            ('Projetos',        'Criar novos projetos')),
    ('editar_projeto',           ('Projetos',        'Editar dados do projeto')),
    ('excluir_projeto',          ('Projetos',        'Excluir projetos permanentemente')),
    ('finalizar_projeto',        ('Projetos',        'Finalizar / Paralisar / Reativar projeto')),
    ('adicionar_modulo',         ('Projetos',        'Adicionar e editar módulos')),
    ('adicionar_unidade',        ('Projetos',        'Adicionar e editar unidades')),
    ('adicionar_atividade',      ('Projetos',        'Adicionar atividades e notas de reunião')),
    # ── Férias ───────────────────────────────────────────────────
    ('ver_timeline',             ('Férias',          'Ver timeline de férias')),
    ('ver_colaboradores',        ('Férias',          'Ver lista de colaboradores e saldos')),
    ('solicitar_ferias',         ('Férias',          'Solicitar próprias férias')),
    ('registrar_ferias',         ('Férias',          'Registrar férias para outros colaboradores')),
    ('aprovar_ferias',           ('Férias',          'Aprovar / rejeitar / cancelar férias')),
    # ── Comissionamento ──────────────────────────────────────────
    ('ver_comissionamentos',     ('Comissionamento', 'Ver registros de comissionamento')),
    ('criar_comissionamento',    ('Comissionamento', 'Registrar novo comissionamento')),
    ('editar_comissionamento',   ('Comissionamento', 'Editar e excluir comissionamentos')),
    ('exportar_comissionamentos',('Comissionamento', 'Exportar relatório Excel')),
    # ── Relatórios ───────────────────────────────────────────────
    ('ver_relatorios',           ('Relatórios',      'Acessar módulo de relatórios de comissão')),
    # ── Visitas ──────────────────────────────────────────────────
    ('ver_visitas',              ('Visitas',         'Ver lista e detalhes de visitas')),
    ('criar_visita',             ('Visitas',         'Registrar nova visita')),
    ('editar_visita',            ('Visitas',         'Editar e excluir visitas')),
    # ── Agenda de Gestão ─────────────────────────────────────────
    ('ver_agenda_gestao',        ('Agenda Gestão',   'Ver lista e detalhes da agenda de gestão')),
    ('criar_agenda_gestao',      ('Agenda Gestão',   'Criar novas entradas na agenda de gestão')),
    ('editar_agenda_gestao',     ('Agenda Gestão',   'Editar e excluir entradas da agenda de gestão')),
    # ── Integração API ───────────────────────────────────────────
    ('gerenciar_integracao',     ('Integração',      'Configurar e sincronizar projetos da API externa')),
])

# Permissões padrão por perfil (usadas enquanto a tabela DB estiver vazia)
PERMISSOES_DEFAULT: dict = {
    'colaborador': frozenset({
        'ver_dashboard',
        'ver_projetos', 'ver_timeline', 'ver_colaboradores', 'solicitar_ferias',
        'ver_visitas',  # Colaborador pode visualizar visitas
    }),
    'coordenador': frozenset({
        'ver_dashboard',
        'ver_projetos', 'criar_projeto', 'editar_projeto',
        'adicionar_modulo', 'adicionar_unidade', 'adicionar_atividade',
        'ver_timeline', 'ver_colaboradores', 'solicitar_ferias', 'registrar_ferias',
        'ver_comissionamentos', 'criar_comissionamento', 'exportar_comissionamentos',
        'ver_relatorios',
        'ver_visitas', 'criar_visita', 'editar_visita',
        'ver_agenda_gestao', 'criar_agenda_gestao', 'editar_agenda_gestao',
    }),
    # gestor / master → is_gestor == True → sempre permitido (sem verificação no DB)
}

# ─── Helpers gerais ───────────────────────────────────────────────────────────

def cor_colab(idx: int) -> str:
    return CORES[idx % len(CORES)]

@lru_cache(maxsize=256)
def parse_cargo_uf(time_str: str):
    """Parse 'Cargo - UF' string → (cargo_key, uf). Cached per unique string."""
    partes = [p.strip() for p in str(time_str or '').split('-', 1)]
    cargo_raw = partes[0].lower() if partes else ''
    uf = partes[1].upper() if len(partes) > 1 else ''
    if   'ger'    in cargo_raw: cargo = 'gerencia'
    elif 'coord'  in cargo_raw: cargo = 'coordenador'
    elif 'consul' in cargo_raw: cargo = 'consultor'
    elif 'estag'  in cargo_raw: cargo = 'estagiario'
    else:                       cargo = 'outro'
    return cargo, uf

def sort_key(colab):
    cargo, uf = parse_cargo_uf(colab.time)
    return (CARGO_ORDEM.get(cargo, 9), uf, colab.nome.lower())

def sort_colaboradores(colabs):
    return sorted(colabs, key=sort_key)

# ─── Converters DB → domínio ──────────────────────────────────────────────────

def db_to_colab(c: ColaboradorDB) -> Colaborador:
    return Colaborador(
        id=c.id,
        nome=c.nome,
        data_admissao=datetime.combine(c.data_admissao, datetime.min.time()),
        time=c.time or '',
        ativo=c.ativo,
        cidade=c.cidade or '',
        email=c.email or '',
        saldo_ajuste=c.saldo_ajuste or 0,
        saldo_ajuste_motivo=c.saldo_ajuste_motivo or '',
    )

def db_to_ferias(f: FeriasDB) -> Ferias:
    obj = Ferias(
        id=f.id,
        colaborador_id=f.colaborador_id,
        data_inicio=datetime.combine(f.data_inicio, datetime.min.time()),
        data_fim=datetime.combine(f.data_fim, datetime.min.time()),
        status=f.status,
    )
    obj.conflito_detectado = f.conflito_detectado or False
    obj.conflito_aprovado  = f.conflito_aprovado  or False
    return obj

def db_to_projeto(p: ERPProjetoDB, colabs_map: dict = None) -> Projeto:
    """colabs_map={id: nome} avoids an extra query when caller already has colabs loaded."""
    responsavel = None
    if p.responsavel_id:
        if colabs_map is not None:
            responsavel = colabs_map.get(p.responsavel_id)
        else:
            resp_colab = ColaboradorDB.query.get(p.responsavel_id)
            responsavel = resp_colab.nome if resp_colab else None

    proj = Projeto(
        id=p.id,
        nome=p.nome_projeto,
        data_aceite=p.data_aceite,
        data_conclusao=p.data_conclusao,
        status=p.status,
        valor_mensalidades=p.valor_mensalidades or 0,
        responsavel=responsavel,
        responsavel_id=p.responsavel_id,
        descricao=p.descricao or '',
        numero_unidades=p.numero_unidades or 1,
        potencial_cliente=p.potencial_cliente or '',
        tipo_projeto=p.tipo_projeto or 'Novo',
        modelo_projeto=p.modelo_projeto or 'Tradicional',
        ponto_atencao=bool(p.ponto_atencao),
        cidade=p.cidade,
        estado=p.estado,
        nome_cliente=p.nome_cliente,
        comentarios_repasse=p.comentarios_repasse,
    )

    # Adiciona módulos
    modulos_db = ERPModuloDB.query.filter_by(projeto_id=p.id).all()
    for m in modulos_db:
        mod = Modulo(
            id=m.id,
            projeto_id=m.projeto_id,
            nome=m.modulo,
            status=m.status_modulo,
            data_inicio=m.data_inicio_modulo,
            data_conclusao=m.data_conclusao_modulo,
            percentual_conclusao=m.percentual_conclusao or 0
        )
        proj.adicionar_modulo(mod)

    # Adiciona unidades
    unidades_db = ERPUnidadeDB.query.filter_by(projeto_id=p.id).all()
    for u in unidades_db:
        uni = Unidade(
            id=u.id,
            projeto_id=u.projeto_id,
            nome=u.unidade,
            status=u.status_unidade,
            data_inicio=u.data_inicio_unidade,
            data_conclusao=u.data_conclusao_unidade
        )
        proj.adicionar_unidade(uni)

    # Adiciona atividades
    atividades_db = ERPAtividadeDB.query.filter_by(projeto_id=p.id).order_by(ERPAtividadeDB.data_reuniao.desc()).all()
    for a in atividades_db:
        ativ = Atividade(
            id=a.id,
            projeto_id=a.projeto_id,
            titulo=a.titulo,
            data_reuniao=a.data_reuniao,
            descricao=a.descricao or '',
            responsavel_nota=a.responsavel_nota or '',
            status=a.status_atividade,
            concluida=a.concluida or False
        )
        proj.adicionar_atividade(ativ)

    return proj


def db_to_projeto_lite(p: ERPProjetoDB, responsaveis_map: dict = None) -> Projeto:
    """Converts ERPProjetoDB → Projeto WITHOUT sub-queries for modules/units/activities.
    Uses the stored percentual_conclusao for percentual_geral(). Safe for all list/summary views.
    Pass responsaveis_map={id: nome} to avoid extra queries (use db_to_projetos_batch_lite)."""
    if p.responsavel_id:
        if responsaveis_map is not None:
            resp_nome = responsaveis_map.get(p.responsavel_id)
        else:
            c = db.session.get(ColaboradorDB, p.responsavel_id)
            resp_nome = c.nome if c else None
    else:
        resp_nome = None

    return Projeto(
        id=p.id,
        nome=p.nome_projeto,
        data_aceite=p.data_aceite,
        data_conclusao=p.data_conclusao,
        status=p.status,
        valor_mensalidades=p.valor_mensalidades or 0,
        responsavel=resp_nome,
        responsavel_id=p.responsavel_id,
        descricao=p.descricao or '',
        numero_unidades=p.numero_unidades or 1,
        potencial_cliente=p.potencial_cliente or '',
        tipo_projeto=p.tipo_projeto or 'Novo',
        modelo_projeto=p.modelo_projeto or 'Tradicional',
        ponto_atencao=bool(p.ponto_atencao),
        percentual_conclusao_db=p.percentual_conclusao or 0,
        cidade=p.cidade,
        estado=p.estado,
        nome_cliente=p.nome_cliente,
    )


def db_to_projetos_batch_lite(projetos_db: list, resp_map: dict = None) -> list:
    """Batch-converts a list of ERPProjetoDB to Projeto domain objects.
    Pass resp_map={id: nome} to reuse an already-loaded colabs map and avoid extra query."""
    if not projetos_db:
        return []
    if resp_map is None:
        resp_ids = {p.responsavel_id for p in projetos_db if p.responsavel_id}
        if resp_ids:
            resp_map = {c.id: c.nome for c in
                        ColaboradorDB.query.filter(ColaboradorDB.id.in_(resp_ids)).all()}
        else:
            resp_map = {}
    return [db_to_projeto_lite(p, resp_map) for p in projetos_db]


@cache.cached(timeout=30, key_prefix='carregar_tudo')
def _carregar_colaboradores_cached():
    """Colaboradores cached 30s — they rarely change."""
    colabs_db = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()
    return [db_to_colab(c) for c in colabs_db]

def carregar_tudo():
    colaboradores = _carregar_colaboradores_cached()
    # Single query: all non-cancelled ferias, split in Python.
    # Ferias de colaborador inativo ficam de fora de todas as telas de ferias.
    ids_ativos = {c.id for c in colaboradores}
    ferias_todos = [f for f in FeriasDB.query.filter(FeriasDB.status != 'Cancelado').all()
                    if f.colaborador_id in ids_ativos]
    ferias_plan  = [db_to_ferias(f) for f in ferias_todos if f.status != 'Realizado']
    ferias_real  = [db_to_ferias(f) for f in ferias_todos if f.status == 'Realizado']
    return colaboradores, ferias_plan, ferias_real

@cache.cached(timeout=60, key_prefix='coordenadores')
def obter_coordenadores():
    """Coordenadores cached 60s."""
    colabs_db = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()
    coordenadores = [c for c in colabs_db if parse_cargo_uf(c.time)[0] in ('coordenador', 'gerencia')]
    return coordenadores if coordenadores else colabs_db

# ─── Helpers de saldo / datas ─────────────────────────────────────────────────

def saldo_colab(colab, ferias_real, ferias_plan=None):
    """Calculate vacation balance for a collaborator.
    Accepts either the full ferias list or a pre-filtered per-collaborator list.
    When pre-filtered, the inner colaborador_id checks are redundant but correct."""
    cargo, _ = parse_cargo_uf(colab.time)
    if cargo == 'estagiario':
        return None
    base = colab.calcular_saldo_ferias(ferias_real)
    if ferias_plan:
        dias_p = sum(
            f.dias for f in ferias_plan
            if f.colaborador_id == colab.id and f.status != 'Cancelado'
        )
        base -= dias_p
    return max(0, base)


def _build_ferias_maps(ferias_list):
    """Build {colaborador_id: [Ferias]} index for O(1) per-collaborator lookup."""
    m = {}
    for f in ferias_list:
        m.setdefault(f.colaborador_id, []).append(f)
    return m

def status_saldo(saldo):
    if saldo is None: return 'estagiario'
    if saldo <= 0:    return 'critico'
    if saldo <= 10:   return 'alerta'
    return 'ok'

def saldo_quantizado(saldo_raw):
    if saldo_raw is None:
        return None
    return min(30, (saldo_raw // 10) * 10)

def proximo_dia_util(dt):
    wd = dt.weekday()
    if wd == 5: return dt + timedelta(days=2)
    if wd == 6: return dt + timedelta(days=1)
    return dt

def calcular_data_limite(colab, saldo_raw):
    if saldo_raw is None or saldo_raw <= 0:
        return None
    hoje = date.today()
    adm = colab.data_admissao.date() if isinstance(colab.data_admissao, datetime) else colab.data_admissao
    try:
        proximo_aniv = adm.replace(year=hoje.year)
    except ValueError:
        proximo_aniv = adm.replace(year=hoje.year, day=28)
    if proximo_aniv <= hoje:
        try:
            proximo_aniv = adm.replace(year=hoje.year + 1)
        except ValueError:
            proximo_aniv = adm.replace(year=hoje.year + 1, day=28)
    return proximo_aniv - timedelta(days=saldo_raw)

def tempo_casa_str(data_admissao):
    delta = relativedelta(datetime.now(), data_admissao)
    partes = []
    if delta.years:  partes.append(f"{delta.years}a")
    if delta.months: partes.append(f"{delta.months}m")
    return ' '.join(partes) if partes else '< 1 mês'

def build_calendario(ano, mes, ferias_plan, colaboradores):
    colab_map = {c.id: c for c in colaboradores}
    hoje = datetime.now().date()
    primeiro_dia = date(ano, mes, 1)
    _, n_dias = calendar.monthrange(ano, mes)
    inicio_semana = (primeiro_dia.weekday() + 1) % 7
    grade, semana = [], [0] * inicio_semana
    for dia in range(1, n_dias + 1):
        semana.append(dia)
        if len(semana) == 7:
            grade.append(semana); semana = []
    if semana:
        semana += [0] * (7 - len(semana)); grade.append(semana)
    cal_info = {}
    for dia in range(1, n_dias + 1):
        d = date(ano, mes, dia)
        em_ferias = []
        for f in ferias_plan:
            if f.status in ('Cancelado', 'Solicitado'): continue
            if f.data_inicio.date() <= d <= f.data_fim.date():
                colab = colab_map.get(f.colaborador_id)
                if colab: em_ferias.append(colab)
        fds = d.weekday() >= 5
        cls_parts = ['cal-day']
        if d == hoje: cls_parts.append('today')
        if fds: cls_parts.append('fds')
        tip = ''
        if len(em_ferias) > 1:
            cls_parts.append('ferias-multi')
            tip = ', '.join(c.nome for c in em_ferias)
        elif len(em_ferias) == 1:
            idx = next((i for i, c in enumerate(colaboradores) if c.id == em_ferias[0].id), 0)
            cls_parts.append(f'ferias-{(idx % 5) + 1}')
            tip = em_ferias[0].nome
        cal_info[dia] = {'cls': ' '.join(cls_parts), 'tip': tip, 'em_ferias': em_ferias}
    return grade, cal_info

def build_legenda(colaboradores, ferias_plan):
    ids_com_ferias = {f.colaborador_id for f in ferias_plan
                      if f.status not in ('Cancelado', 'Solicitado')}
    legenda, bg = [], ['#bbdefb', '#c8e6c9', '#f8bbd0', '#ffe0b2', '#e1bee7']
    idx = 0
    for c in colaboradores:
        if c.id in ids_com_ferias:
            legenda.append({'nome': c.nome.split()[0], 'bg': bg[idx % 5]})
            idx += 1
            if idx >= 5: break
    return legenda

# ─── Rotas: autenticação ──────────────────────────────────────────────────────

@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
    if request.method == 'POST':
        username = request.form.get('username', '').strip().lower()
        senha    = request.form.get('senha', '')
        user = User.query.filter_by(username=username, ativo=True).first()
        if user and user.check_senha(senha):
            login_user(user, remember=True)
            return redirect(request.args.get('next') or url_for('index'))
        flash('Usuário ou senha incorretos.', 'danger')
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

# ─── Rotas: gestão de usuários ────────────────────────────────────────────────

@app.route('/usuarios')
@login_required
@gestor_required
def listar_usuarios():
    usuarios      = User.query.order_by(User.nome).all()
    colaboradores = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()
    colab_map     = {c.id: c for c in colaboradores}
    # Colaboradores ativos que ainda não têm usuário vinculado
    vinculados_ids = {u.colaborador_id for u in usuarios if u.colaborador_id}
    sem_usuario    = [c for c in colaboradores if c.id not in vinculados_ids]
    return render_template('usuarios.html', usuarios=usuarios, colab_map=colab_map,
                           sem_usuario=sem_usuario)

@app.route('/novo-usuario', methods=['GET', 'POST'])
@login_required
@gestor_required
def novo_usuario():
    colaboradores = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()
    if request.method == 'POST':
        nome     = request.form.get('nome', '').strip()
        username = request.form.get('username', '').strip().lower()
        senha    = request.form.get('senha', '')
        senha2   = request.form.get('senha2', '')
        perfil   = request.form.get('perfil', 'colaborador')
        colab_id = request.form.get('colaborador_id') or None
        if colab_id: colab_id = int(colab_id)

        if not nome or not username or not senha:
            return render_template('novo_usuario.html', colaboradores=colaboradores,
                                   erro='Preencha todos os campos obrigatórios.')
        if senha != senha2:
            return render_template('novo_usuario.html', colaboradores=colaboradores,
                                   erro='As senhas não coincidem.')
        if User.query.filter_by(username=username).first():
            return render_template('novo_usuario.html', colaboradores=colaboradores,
                                   erro=f'Username "{username}" já está em uso.')

        u = User(nome=nome, username=username, perfil=perfil, colaborador_id=colab_id)
        u.set_senha(senha)
        db.session.add(u)
        db.session.commit()
        flash(f'Usuário "{nome}" criado com sucesso!', 'success')
        return redirect(url_for('listar_usuarios'))

    # Pré-seleciona colaborador quando vindo do link "Criar usuário" da tabela de relação
    preselect_colab = request.args.get('colab', '')
    return render_template('novo_usuario.html', colaboradores=colaboradores,
                           preselect_colab=preselect_colab)

@app.route('/editar-usuario/<int:uid>', methods=['GET', 'POST'])
@login_required
@gestor_required
def editar_usuario(uid):
    user = User.query.get_or_404(uid)
    colaboradores = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()
    if request.method == 'POST':
        nome     = request.form.get('nome', '').strip()
        perfil   = request.form.get('perfil', user.perfil)
        colab_id = request.form.get('colaborador_id') or None
        if colab_id: colab_id = int(colab_id)
        senha    = request.form.get('senha', '')
        senha2   = request.form.get('senha2', '')
        ativo    = request.form.get('ativo') == '1'

        if not nome:
            return render_template('novo_usuario.html', user=user, colaboradores=colaboradores,
                                   erro='Nome é obrigatório.')
        if senha and senha != senha2:
            return render_template('novo_usuario.html', user=user, colaboradores=colaboradores,
                                   erro='As senhas não coincidem.')

        user.nome           = nome
        user.perfil         = perfil
        user.colaborador_id = colab_id
        user.ativo          = ativo
        if senha:
            user.set_senha(senha)
        db.session.commit()
        flash(f'Usuário "{nome}" atualizado.', 'success')
        return redirect(url_for('listar_usuarios'))

    return render_template('novo_usuario.html', user=user, colaboradores=colaboradores)

@app.route('/excluir-usuario/<int:uid>', methods=['POST'])
@login_required
@gestor_required
def excluir_usuario(uid):
    if uid == current_user.id:
        flash('Você não pode excluir seu próprio usuário.', 'danger')
        return redirect(url_for('listar_usuarios'))
    user = User.query.get_or_404(uid)
    user.ativo = False
    db.session.commit()
    flash(f'Usuário "{user.nome}" desativado.', 'warning')
    return redirect(url_for('listar_usuarios'))

# ─── Rota: Dashboard ──────────────────────────────────────────────────────────

@app.route('/')
@login_required
def index():
    # Verificação de permissão inline (não usa o decorator para evitar
    # redirect circular: permission_required redireciona para index())
    if not tem_permissao('ver_dashboard'):
        # Redireciona para a primeira rota acessível ao usuário
        for rota, perm in [('listar_projetos', 'ver_projetos'),
                           ('timeline',        'ver_timeline'),
                           ('listar_colaboradores', 'ver_colaboradores')]:
            if tem_permissao(perm):
                flash('Acesso ao Dashboard não permitido para seu perfil.', 'warning')
                return redirect(url_for(rota))
        # Sem nenhuma rota acessível → logout com aviso
        flash('Seu perfil não tem acesso a nenhuma tela do sistema. Contate o gestor.', 'danger')
        return redirect(url_for('logout'))

    colaboradores_raw, ferias_plan, ferias_real = carregar_tudo()
    colaboradores = sort_colaboradores(colaboradores_raw)
    analytics     = FeriasAnalytics(colaboradores, ferias_plan, ferias_real)
    colab_map     = {c.id: c for c in colaboradores}
    hoje          = datetime.now()
    ano  = int(request.args.get('ano', hoje.year))
    mes  = int(request.args.get('mes', hoje.month))

    total_ativos = sum(1 for c in colaboradores if c.ativo)

    contagem_cargos = {'gerencia': 0, 'coordenador': 0, 'consultor': 0, 'estagiario': 0}
    for c in colaboradores:
        if c.ativo:
            cargo, _ = parse_cargo_uf(c.time)
            contagem_cargos[cargo] = contagem_cargos.get(cargo, 0) + 1

    em_ferias_hoje = sum(
        1 for f in ferias_plan
        if f.status not in ('Cancelado', 'Solicitado')
        and f.data_inicio.date() <= hoje.date() <= f.data_fim.date()
    )
    prox30 = hoje + timedelta(days=30)
    proximos_30 = sum(
        1 for f in ferias_plan
        if f.status not in ('Cancelado', 'Solicitado')
        and hoje.date() <= f.data_inicio.date() <= prox30.date()
    )

    conflitos = analytics.detectar_conflitos()
    conflitos_pendentes = [
        c for c in conflitos
        if not c['aprovado'] and c['ferias_principal'].status != 'Solicitado'
    ]
    total_conflitos = len(conflitos_pendentes)

    # Solicitações pendentes de aprovação (gestor)
    # Solicitações pendentes — filter from already-loaded ferias_plan (no extra query)
    solicitacoes_pendentes = []
    if current_user.is_gestor:
        for f in ferias_plan:
            if f.status == 'Solicitado':
                colab = colab_map.get(f.colaborador_id)
                if colab:
                    idx = next((i for i, c in enumerate(colaboradores) if c.id == colab.id), 0)
                    solicitacoes_pendentes.append({
                        'ferias':      f,
                        'colaborador': colab,
                        'cor':         cor_colab(idx),
                    })

    # Próximas férias (90 dias) — exclui Solicitado
    proximas_raw = analytics.obter_proximas_ferias(90)
    proximas = []
    for item in proximas_raw:
        if item['ferias'].status == 'Solicitado': continue
        c = item['colaborador']
        if c:
            idx = next((i for i, x in enumerate(colaboradores) if x.id == c.id), 0)
            proximas.append({**item, 'cor': cor_colab(idx)})

    # Pre-index ferias by colaborador_id → O(1) lookup instead of O(N*M) scan
    ferias_real_map = _build_ferias_maps(ferias_real)
    ferias_plan_map = _build_ferias_maps(ferias_plan)

    # Saldos
    saldos_lista = []
    for i, c in enumerate(colaboradores):
        if not c.ativo: continue
        cargo, _ = parse_cargo_uf(c.time)
        if cargo == 'estagiario': continue
        s_raw  = saldo_colab(c, ferias_real_map.get(c.id, []), ferias_plan_map.get(c.id, []))
        s_disp = saldo_quantizado(s_raw)
        saldos_lista.append({
            'colaborador': c, 'saldo': s_disp, 'saldo_raw': s_raw,
            'status': status_saldo(s_raw), 'cor': cor_colab(i),
        })
    saldos_lista.sort(key=lambda x: (x['saldo_raw'] is None, x['saldo_raw'] or 0))

    # Minhas férias (colaborador)
    minhas_ferias = []
    if not current_user.is_gestor and current_user.colaborador_id:
        minhas_ferias = sorted(
            [f for f in ferias_plan if f.colaborador_id == current_user.colaborador_id],
            key=lambda f: f.data_inicio,
        )

    calendario, cal_info = build_calendario(ano, mes, ferias_plan, colaboradores)
    mes_anterior = date(ano, mes, 1) - timedelta(days=1)
    mes_proximo  = (date(ano, mes, 1) + timedelta(days=32)).replace(day=1)
    meses_pt = ['', 'Janeiro', 'Fevereiro', 'Março', 'Abril', 'Maio', 'Junho',
                'Julho', 'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro']
    legenda_cal = build_legenda(colaboradores, ferias_plan)

    # Dados de projetos — lite batch (no N+1 sub-queries; full load not needed for summary)
    projetos_db = ERPProjetoDB.query.all()
    # Reuse already-loaded colaboradores to avoid extra query in batch_lite
    _resp_map_dash = {c.id: c.nome for c in colaboradores_raw}
    projetos = db_to_projetos_batch_lite(projetos_db, resp_map=_resp_map_dash)
    proj_analytics = ProjetoAnalytics(projetos)
    proj_resumo = proj_analytics.resumo_geral()
    # Total do Dashboard: so projetos ativos (exclui Finalizados e Cancelados)
    proj_resumo['total_projetos'] = proj_resumo['em_andamento'] + proj_resumo['paralisados']
    proj_criticos = proj_analytics.projetos_criticos()

    # Contagem por modelo (apenas ativos: Em andamento + Paralisado)
    ativos = [p for p in projetos_db if p.status in ('Em andamento', 'Paralisado')]
    proj_tradicional  = sum(1 for p in ativos if (p.modelo_projeto or 'Tradicional') == 'Tradicional')
    proj_treino_roll  = sum(1 for p in ativos if (p.modelo_projeto or '') in ('Treinamento', 'Rollout'))

    return render_template('dashboard.html',
        hoje=hoje, ano=ano, mes=mes,
        mes_nome=meses_pt[mes], mes_anterior=mes_anterior, mes_proximo=mes_proximo,
        total_ativos=total_ativos, em_ferias_hoje=em_ferias_hoje,
        proximos_30=proximos_30, total_conflitos=total_conflitos,
        conflitos_pendentes=conflitos_pendentes, colaboradores_dict=colab_map,
        proximas=proximas, saldos_lista=saldos_lista,
        calendario=calendario, cal_info=cal_info, legenda_cal=legenda_cal,
        contagem_cargos=contagem_cargos,
        solicitacoes_pendentes=solicitacoes_pendentes,
        minhas_ferias=minhas_ferias,
        proj_resumo=proj_resumo,
        proj_criticos=proj_criticos,
        projetos=projetos,
        proj_tradicional=proj_tradicional,
        proj_treino_roll=proj_treino_roll,
    )

# ─── Rota: Timeline ───────────────────────────────────────────────────────────

@app.route('/timeline')
@login_required
@permission_required('ver_timeline')
def timeline():
    colaboradores_raw, ferias_plan, ferias_real = carregar_tudo()
    colaboradores = sort_colaboradores(colaboradores_raw)
    hoje = datetime.now()

    ini_str = request.args.get('inicio', hoje.strftime('%Y-%m'))
    fim_str = request.args.get('fim', (hoje + relativedelta(months=5)).strftime('%Y-%m'))
    try:
        ini_date = datetime.strptime(ini_str + '-01', '%Y-%m-%d').date()
        fim_date = (datetime.strptime(fim_str + '-01', '%Y-%m-%d') + relativedelta(months=1) - timedelta(days=1)).date()
    except Exception:
        ini_date = hoje.date().replace(day=1)
        fim_date = (hoje + relativedelta(months=5)).date()
    if fim_date < ini_date:
        # Mes final antes do inicial: inverte para mostrar o intervalo pedido.
        ini_str, fim_str = fim_str, ini_str
        ini_date, fim_date = (fim_date.replace(day=1),
                              (ini_date + relativedelta(months=1) - timedelta(days=1)))

    total_dias = (fim_date - ini_date).days + 1
    meses_pt   = ['', 'Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun',
                  'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez']
    meses_header = []
    cur = ini_date.replace(day=1)
    while cur <= fim_date:
        _, nd = calendar.monthrange(cur.year, cur.month)
        m_ini = max(cur, ini_date)
        m_fim = min(date(cur.year, cur.month, nd), fim_date)
        dias_mes = (m_fim - m_ini).days + 1
        meses_header.append({'label': f"{meses_pt[cur.month]}/{str(cur.year)[2:]}", 'dias': dias_mes})
        cur = (cur + relativedelta(months=1)).replace(day=1)

    hoje_pct = None
    if ini_date <= hoje.date() <= fim_date:
        hoje_pct = round(((hoje.date() - ini_date).days / total_dias) * 100, 2)

    from collections import defaultdict

    # Conflitos: mesma regra do resto do sistema - duas pessoas do mesmo time
    # (cargo + UF, ex.: "Consultor - MG") com ferias sobrepostas.
    colab_tl = {c.id: c for c in colaboradores
                if c.ativo and parse_cargo_uf(c.time)[0] != 'estagiario'}
    ferias_tl = [f for f in ferias_plan
                 if f.status not in ('Cancelado', 'Solicitado') and f.colaborador_id in colab_tl]
    conflitos_por_fid = defaultdict(list)
    conflitos_periodo = []
    for ia, fa in enumerate(ferias_tl):
        time_a = colab_tl[fa.colaborador_id].time
        for fb in ferias_tl[ia + 1:]:
            if fb.colaborador_id == fa.colaborador_id or colab_tl[fb.colaborador_id].time != time_a:
                continue
            o_ini = max(fa.data_inicio.date(), fb.data_inicio.date())
            o_fim = min(fa.data_fim.date(), fb.data_fim.date())
            if o_ini > o_fim:
                continue
            conflitos_por_fid[fa.id].append((fb, o_ini, o_fim))
            conflitos_por_fid[fb.id].append((fa, o_ini, o_fim))
            if o_fim >= ini_date and o_ini <= fim_date:
                conflitos_periodo.append({
                    'nome_a': colab_tl[fa.colaborador_id].nome,
                    'nome_b': colab_tl[fb.colaborador_id].nome,
                    'time': time_a, 'ini': o_ini, 'fim': o_fim,
                    'dias': (o_fim - o_ini).days + 1,
                    'aprovado': bool(getattr(fa, 'conflito_aprovado', False)
                                     or getattr(fb, 'conflito_aprovado', False)),
                })
    conflitos_periodo.sort(key=lambda c: (c['ini'], c['nome_a']))

    grupos_raw = defaultdict(list)
    for i, colab in enumerate(colaboradores):
        if not colab.ativo: continue
        cargo_tl, uf_tl = parse_cargo_uf(colab.time)
        if cargo_tl == 'estagiario': continue
        segs = []
        for f in ferias_plan:
            if f.colaborador_id != colab.id or f.status in ('Cancelado', 'Solicitado'): continue
            f_ini = f.data_inicio.date(); f_fim = f.data_fim.date()
            if f_fim < ini_date or f_ini > fim_date: continue
            clip_ini = max(f_ini, ini_date); clip_fim = min(f_fim, fim_date)
            left  = round(((clip_ini - ini_date).days / total_dias) * 100, 2)
            width = round(((clip_fim - clip_ini).days + 1) / total_dias * 100, 2)
            opacity = '1' if f.status == 'Confirmado' else '0.55'
            label = f"{colab.nome}: {f_ini.strftime('%d/%m')}–{f_fim.strftime('%d/%m')} ({f.dias}d) · {f.status}"
            conflitos_seg, sobreposicoes = [], []
            for outra, o_ini, o_fim in conflitos_por_fid.get(f.id, []):
                conflitos_seg.append(f"{colab_tl[outra.colaborador_id].nome} "
                                     f"({o_ini.strftime('%d/%m')}–{o_fim.strftime('%d/%m')})")
                c_ini, c_fim = max(o_ini, ini_date), min(o_fim, fim_date)
                if c_ini <= c_fim:
                    sobreposicoes.append({
                        'left':  round(((c_ini - ini_date).days / total_dias) * 100, 2),
                        'width': round(((c_fim - c_ini).days + 1) / total_dias * 100, 2),
                    })
            if conflitos_seg:
                label += ' · ⚠ Conflito com ' + ', '.join(conflitos_seg)
            segs.append({'left': left, 'width': width, 'opacity': opacity,
                         'conflito': bool(conflitos_seg), 'sobreposicoes': sobreposicoes,
                         'dias': f.dias, 'label': label, 'fid': f.id,
                         'data_inicio_real': f_ini.strftime('%Y-%m-%d'),
                         'data_fim_real':    f_fim.strftime('%Y-%m-%d'),
                         'status': f.status})
        grupos_raw[cargo_tl].append({
            'nome': colab.nome, 'uf': uf_tl, 'cor': cor_colab(i),
            'segmentos': segs, 'tem_ferias': bool(segs),
            'tem_conflito': any(s['conflito'] for s in segs),
            'id': colab.id, 'cargo': cargo_tl,
        })

    dados_timeline = []
    for cargo_key in sorted(grupos_raw.keys(), key=lambda k: CARGO_ORDEM.get(k, 9)):
        membros = sorted(grupos_raw[cargo_key], key=lambda x: (x['uf'], x['nome'].lower()))
        dados_timeline.append({
            'separador': True, 'tipo': 'cargo',
            'label': CARGO_LABEL.get(cargo_key, cargo_key.title()),
            'total': len(membros), 'cargo_key': cargo_key,
        })
        prev_uf = None
        for m in membros:
            cur_uf = m['uf'] or ''
            if cur_uf != prev_uf:
                prev_uf = cur_uf
                dados_timeline.append({
                    'separador': True, 'tipo': 'uf',
                    'label': cur_uf or 'UF não informada',
                    'cargo_key': cargo_key, 'uf_key': cur_uf,
                })
            dados_timeline.append({'separador': False, **m})

    meses_pt_full = ['', 'Janeiro', 'Fevereiro', 'Março', 'Abril', 'Maio', 'Junho',
                     'Julho', 'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro']
    periodo_label = (f"{meses_pt_full[ini_date.month]}/{ini_date.year} → "
                     f"{meses_pt_full[fim_date.month]}/{fim_date.year}")

    return render_template('timeline.html',
        filtro_inicio=ini_str, filtro_fim=fim_str,
        periodo_label=periodo_label, meses_header=meses_header,
        dados_timeline=dados_timeline, hoje_pct=hoje_pct,
        conflitos_periodo=conflitos_periodo,
    )

# ─── Rota: Colaboradores ──────────────────────────────────────────────────────

@app.route('/colaboradores')
@login_required
@permission_required('ver_colaboradores')
def listar_colaboradores():
    colaboradores_raw, ferias_plan, ferias_real = carregar_tudo()
    colaboradores = [c for c in sort_colaboradores(colaboradores_raw) if c.ativo]
    hoje   = datetime.now()
    filtro = request.args.get('filtro', '')

    ids_filtro = None
    if filtro == 'ferias_hoje':
        ids_filtro = {f.colaborador_id for f in ferias_plan
                      if f.status != 'Cancelado'
                      and f.data_inicio.date() <= hoje.date() <= f.data_fim.date()}
    elif filtro == 'proximos30':
        prox30 = hoje + timedelta(days=30)
        ids_filtro = {f.colaborador_id for f in ferias_plan
                      if f.status != 'Cancelado'
                      and hoje.date() <= f.data_inicio.date() <= prox30.date()}

    from collections import defaultdict
    itens_map = {}
    for i, c in enumerate(colaboradores):
        if ids_filtro is not None and c.id not in ids_filtro: continue
        cargo, uf = parse_cargo_uf(c.time)
        s_raw  = saldo_colab(c, ferias_real, ferias_plan)
        s_disp = saldo_quantizado(s_raw)
        proxima = next(
            (f for f in sorted(ferias_plan, key=lambda x: x.data_inicio)
             if f.colaborador_id == c.id and f.status not in ('Cancelado', 'Solicitado')
             and f.data_inicio >= hoje),
            None,
        )
        data_lim = calcular_data_limite(c, s_raw) if cargo != 'estagiario' else None
        breakdown = c.calcular_saldo_breakdown(ferias_real)
        itens_map[c.id] = {
            'colaborador': c, 'saldo': s_disp, 'saldo_raw': s_raw,
            'status_saldo': status_saldo(s_raw), 'cor': cor_colab(i),
            'tempo_casa': tempo_casa_str(c.data_admissao), 'proxima_ferias': proxima,
            'cargo': cargo, 'uf': uf, 'data_limite': data_lim,
            'breakdown': breakdown,
            'saldo_ajuste_motivo': getattr(c, 'saldo_ajuste_motivo', ''),
        }

    grupos_raw = defaultdict(list)
    for item in itens_map.values():
        grupos_raw[item['cargo']].append(item)

    grupos = []
    for cargo_key in sorted(grupos_raw.keys(), key=lambda k: CARGO_ORDEM.get(k, 9)):
        membros = sorted(grupos_raw[cargo_key], key=lambda x: (x['uf'], x['colaborador'].nome.lower()))
        grupos.append({'label': CARGO_LABEL.get(cargo_key, cargo_key.title()),
                       'key': cargo_key, 'itens': membros})

    filtro_label = {'ferias_hoje': 'Em férias hoje', 'proximos30': 'Saem em 30 dias'}.get(filtro, '')
    inativos = []
    if current_user.is_gestor:
        inativos = ColaboradorDB.query.filter_by(ativo=False).order_by(ColaboradorDB.nome).all()
    return render_template('colaboradores.html', grupos=grupos, filtro_ativo=filtro,
                           filtro_label=filtro_label, hoje=hoje, inativos=inativos)


@app.route('/colaborador/<int:cid>/ajuste-saldo', methods=['POST'])
@login_required
@gestor_required
def ajuste_saldo_colaborador(cid):
    colab_db = ColaboradorDB.query.get_or_404(cid)
    try:
        ajuste = int(request.form.get('saldo_ajuste', 0))
    except ValueError:
        flash('Valor de ajuste inválido.', 'danger')
        return redirect(url_for('listar_colaboradores'))
    motivo = request.form.get('saldo_ajuste_motivo', '').strip()
    colab_db.saldo_ajuste = ajuste
    colab_db.saldo_ajuste_motivo = motivo
    db.session.commit()
    cache.delete('carregar_tudo')
    flash(f'Saldo de {colab_db.nome} ajustado em {ajuste:+d} dias.', 'success')
    return redirect(url_for('listar_colaboradores'))


# ─── Rota: Novo colaborador ───────────────────────────────────────────────────

@app.route('/novo-colaborador', methods=['GET', 'POST'])
@login_required
@gestor_required
def novo_colaborador():
    if request.method == 'POST':
        nome      = request.form.get('nome', '').strip()
        data_str  = request.form.get('data_admissao', '')
        tipo      = request.form.get('tipo', 'Consultor').strip()
        uf_form   = request.form.get('uf', '').strip().upper()
        cidade    = request.form.get('cidade', '').strip()
        email     = request.form.get('email', '').strip()
        time_full = f"{tipo} - {uf_form}" if uf_form else tipo
        try:
            data_admissao = datetime.strptime(data_str, '%Y-%m-%d')
        except ValueError:
            return render_template('novo_colaborador.html', erro='Data de admissão inválida.',
                                   form_nome=nome, form_uf=uf_form, form_cidade=cidade, form_email=email)
        valido, erro = FeriasValidator.validar_novo_colaborador(nome, data_admissao)
        if not valido:
            return render_template('novo_colaborador.html', erro=erro,
                                   form_nome=nome, form_data=data_str,
                                   form_uf=uf_form, form_cidade=cidade, form_email=email)
        novo = ColaboradorDB(nome=nome, data_admissao=data_admissao.date(),
                             time=time_full, cidade=cidade, email=email or None)
        db.session.add(novo)
        db.session.commit()
        flash(f'Colaborador "{nome}" adicionado com sucesso!', 'success')
        cache.delete('carregar_tudo')
        cache.delete('coordenadores')
        return redirect(url_for('listar_colaboradores'))
    return render_template('novo_colaborador.html')

# ─── Rota: Editar colaborador ─────────────────────────────────────────────────

@app.route('/editar-colaborador/<int:cid>', methods=['GET', 'POST'])
@login_required
@gestor_required
def editar_colaborador(cid):
    c_db = ColaboradorDB.query.get_or_404(cid)
    cargo_atual, uf_atual = parse_cargo_uf(c_db.time)
    if request.method == 'POST':
        nome      = request.form.get('nome', '').strip()
        data_str  = request.form.get('data_admissao', '')
        tipo      = request.form.get('tipo', 'Consultor').strip()
        uf_form   = request.form.get('uf', '').strip().upper()
        cidade    = request.form.get('cidade', '').strip()
        email     = request.form.get('email', '').strip()
        time_full = f"{tipo} - {uf_form}" if uf_form else tipo
        try:
            data_admissao = datetime.strptime(data_str, '%Y-%m-%d')
        except ValueError:
            colab = db_to_colab(c_db)
            return render_template('editar_colaborador.html', colab=colab,
                                   cargo_atual=cargo_atual, uf_atual=uf_atual,
                                   erro='Data de admissão inválida.')
        valido, erro = FeriasValidator.validar_novo_colaborador(nome, data_admissao)
        if not valido:
            colab = db_to_colab(c_db)
            return render_template('editar_colaborador.html', colab=colab,
                                   cargo_atual=cargo_atual, uf_atual=uf_atual, erro=erro)
        c_db.nome          = nome
        c_db.data_admissao = data_admissao.date()
        c_db.time          = time_full
        c_db.cidade        = cidade
        c_db.email         = email or None
        db.session.commit()
        cache.delete('carregar_tudo')
        cache.delete('coordenadores')
        flash(f'Dados de "{nome}" atualizados!', 'success')
        return redirect(url_for('listar_colaboradores'))
    colab = db_to_colab(c_db)
    return render_template('editar_colaborador.html', colab=colab,
                           cargo_atual=cargo_atual, uf_atual=uf_atual)

# ─── Rota: Inativar / Reativar colaborador ────────────────────────────────────

@app.route('/inativar-colaborador/<int:cid>', methods=['POST'])
@app.route('/excluir-colaborador/<int:cid>', methods=['POST'])
@login_required
@gestor_required
def excluir_colaborador(cid):
    """Inativa o colaborador: some da lista de colaboradores, do cadastro de
    ferias, da timeline e dos indicadores. As ferias dele ficam guardadas
    (nao sao canceladas), e voltam a aparecer se ele for reativado."""
    c_db = ColaboradorDB.query.get_or_404(cid)
    c_db.ativo = False
    db.session.commit()
    cache.delete('carregar_tudo')
    cache.delete('coordenadores')
    flash(f'"{c_db.nome}" foi inativado e não aparece mais nas telas de férias.', 'warning')
    return redirect(url_for('listar_colaboradores'))


@app.route('/reativar-colaborador/<int:cid>', methods=['POST'])
@login_required
@gestor_required
def reativar_colaborador(cid):
    c_db = ColaboradorDB.query.get_or_404(cid)
    c_db.ativo = True
    db.session.commit()
    cache.delete('carregar_tudo')
    cache.delete('coordenadores')
    flash(f'"{c_db.nome}" foi reativado.', 'success')
    return redirect(url_for('listar_colaboradores'))

# ─── Rota: Nova / Solicitar férias ────────────────────────────────────────────

@app.route('/nova-ferias', methods=['GET', 'POST'])
@login_required
def nova_ferias():
    colaboradores_raw, ferias_plan, ferias_real = carregar_tudo()
    colaboradores = [c for c in colaboradores_raw if parse_cargo_uf(c.time)[0] != 'estagiario']

    modo_solicitacao = not (current_user.is_gestor or current_user.is_coordenador)
    if modo_solicitacao:
        # Colaborador normal: só pode solicitar para si mesmo
        if not current_user.colaborador_id:
            flash('Seu usuário não está vinculado a um colaborador. Fale com o gestor.', 'warning')
            return redirect(url_for('index'))
        sel_colab    = current_user.colaborador_id
        colaboradores = [c for c in colaboradores if c.id == sel_colab]
    elif current_user.is_coordenador:
        # Coordenador: lança férias para qualquer colaborador cadastrado
        # (inclusive ele mesmo), já aprovadas — sem passar pelo gestor.
        sel_colab = request.args.get('colab', type=int)
    else:
        # Gestor/Master: acesso total
        sel_colab = request.args.get('colab', type=int)

    if request.method == 'POST':
        if modo_solicitacao:
            colab_id   = current_user.colaborador_id
            status_sel = 'Solicitado'
        elif current_user.is_coordenador:
            colab_id   = int(request.form.get('colaborador_id', 0))
            status_sel = 'Planejado'
        else:
            colab_id   = int(request.form.get('colaborador_id', 0))
            status_sel = request.form.get('status', 'Planejado')

        ini_str   = request.form.get('data_inicio', '')
        fim_str   = request.form.get('data_fim', '')
        confirmar = request.form.get('confirmar', '')

        colab = next((c for c in colaboradores_raw if c.id == colab_id), None)
        if not colab:
            return render_template('nova_ferias.html', colaboradores=colaboradores,
                                   erro='Colaborador não encontrado.',
                                   sel_colab=sel_colab,
                                   modo_solicitacao=modo_solicitacao)
        try:
            ini = datetime.strptime(ini_str, '%Y-%m-%d')
            fim = datetime.strptime(fim_str, '%Y-%m-%d')
        except ValueError:
            return render_template('nova_ferias.html', colaboradores=colaboradores,
                                   erro='Datas inválidas.',
                                   sel_colab=colab_id, form_ini=ini_str, form_fim=fim_str,
                                   modo_solicitacao=modo_solicitacao)

        saldo    = saldo_colab(colab, ferias_real, ferias_plan)
        nova_f   = Ferias(0, colab_id, ini, fim, status_sel)

        # Colaborador só precisa validar datas (gestor cuida do restante ao aprovar)
        if not modo_solicitacao:
            valido, erro = FeriasValidator.validar_ferias(nova_f, colab, ferias_plan, ferias_real, saldo or 0)
            if not valido:
                return render_template('nova_ferias.html', colaboradores=colaboradores,
                                       erro=erro, sel_colab=colab_id,
                                       form_ini=ini_str, form_fim=fim_str,
                                       modo_solicitacao=modo_solicitacao)

            cor_map  = {c.id: cor_colab(i) for i, c in enumerate(colaboradores_raw)}
            conflitos = FeriasValidator.detectar_conflitos_time(
                nova_f, ferias_plan, {c.id: c for c in colaboradores_raw})
            if conflitos and not confirmar:
                conflitos_info = []
                for fc, dias in conflitos:
                    cc  = next((c for c in colaboradores_raw if c.id == fc.colaborador_id), None)
                    idx = next((i for i, c in enumerate(colaboradores_raw) if c.id == fc.colaborador_id), 0)
                    conflitos_info.append({'ferias': fc, 'colaborador': cc,
                                           'dias_overlap': dias, 'cor': cor_colab(idx)})
                idx_colab = next((i for i, c in enumerate(colaboradores_raw) if c.id == colab_id), 0)
                return render_template('confirmar_conflito.html',
                    colaborador=colab, nova_ferias=nova_f,
                    conflitos=conflitos_info, cor_colab=cor_colab(idx_colab))
        else:
            # Validação básica de datas para solicitações
            if fim <= ini:
                return render_template('nova_ferias.html', colaboradores=colaboradores,
                                       erro='Data final deve ser posterior à data inicial.',
                                       sel_colab=colab_id, form_ini=ini_str, form_fim=fim_str,
                                       modo_solicitacao=modo_solicitacao)
            conflitos = []
            confirmar = False

        f_db = FeriasDB(
            colaborador_id=colab_id,
            data_inicio=ini.date(), data_fim=fim.date(), dias=nova_f.dias,
            status=status_sel,
            conflito_detectado=bool(conflitos),
            conflito_aprovado=bool(conflitos and confirmar),
        )
        db.session.add(f_db)
        db.session.commit()

        if modo_solicitacao:
            flash('Solicitação enviada! O gestor irá analisar em breve.', 'success')
        elif current_user.is_coordenador:
            flash(f'Férias de {colab.nome} registradas com sucesso!', 'success')
        else:
            flash(f'Férias de {colab.nome} registradas com sucesso!', 'success')
        cache.delete('carregar_tudo')
        return redirect(url_for('index'))

    return render_template('nova_ferias.html', colaboradores=colaboradores,
                           sel_colab=sel_colab, modo_solicitacao=modo_solicitacao,
                           is_coordenador=current_user.is_coordenador)

# ─── Rota: Aprovar / Rejeitar solicitações ────────────────────────────────────

@app.route('/aprovar-solicitacao/<int:fid>', methods=['POST'])
@login_required
@gestor_required
def aprovar_solicitacao(fid):
    f_db = FeriasDB.query.get_or_404(fid)
    f_db.status = 'Planejado'
    db.session.commit()
    cache.delete('carregar_tudo')
    colab = ColaboradorDB.query.get(f_db.colaborador_id)
    flash(f'Solicitação de {colab.nome if colab else "colaborador"} aprovada!', 'success')
    return redirect(url_for('index'))

@app.route('/rejeitar-solicitacao/<int:fid>', methods=['POST'])
@login_required
@gestor_required
def rejeitar_solicitacao(fid):
    f_db = FeriasDB.query.get_or_404(fid)
    f_db.status = 'Cancelado'
    db.session.commit()
    cache.delete('carregar_tudo')
    colab = ColaboradorDB.query.get(f_db.colaborador_id)
    flash(f'Solicitação de {colab.nome if colab else "colaborador"} rejeitada.', 'warning')
    return redirect(url_for('index'))

# ─── Rotas: operações em férias ───────────────────────────────────────────────

@app.route('/deletar-ferias/<int:fid>', methods=['POST'])
@login_required
@gestor_required
def deletar_ferias(fid):
    f_db = FeriasDB.query.get_or_404(fid)
    f_db.status = 'Cancelado'
    db.session.commit()
    cache.delete('carregar_tudo')
    flash('Férias canceladas.', 'warning')
    next_url = request.form.get('next', url_for('index'))
    return redirect(next_url)

@app.route('/editar-ferias/<int:fid>', methods=['GET', 'POST'])
@login_required
@gestor_required
def editar_ferias(fid):
    destino = request.form.get('next') or url_for('timeline')
    if request.method == 'GET':
        return redirect(url_for('timeline'))
    f_db = FeriasDB.query.get_or_404(fid)
    ini_str    = request.form.get('data_inicio', '')
    fim_str    = request.form.get('data_fim', '')
    status_sel = request.form.get('status', f_db.status)
    try:
        ini = datetime.strptime(ini_str, '%Y-%m-%d')
        fim = datetime.strptime(fim_str, '%Y-%m-%d')
    except ValueError:
        flash('Datas inválidas.', 'danger')
        return redirect(destino)
    colaboradores_raw, ferias_plan, ferias_real = carregar_tudo()
    colab = next((c for c in colaboradores_raw if c.id == f_db.colaborador_id), None)
    if not colab:
        flash('Colaborador não encontrado.', 'danger')
        return redirect(destino)
    outras    = [x for x in ferias_plan if x.id != fid and x.status != 'Cancelado']
    nova_f    = Ferias(fid, f_db.colaborador_id, ini, fim, status_sel)
    saldo_base = saldo_colab(colab, ferias_real, [x for x in ferias_plan if x.id != fid])
    valido, erro = FeriasValidator.validar_ferias(nova_f, colab, outras, ferias_real, saldo_base or 0)
    if not valido:
        flash(f'Erro: {erro}', 'danger')
        return redirect(destino)
    f_db.data_inicio = ini.date()
    f_db.data_fim    = fim.date()
    f_db.dias        = nova_f.dias
    f_db.status      = status_sel
    db.session.commit()
    cache.delete('carregar_tudo')
    flash(f'Férias de {colab.nome} atualizadas!', 'success')
    return redirect(destino)

@app.route('/confirmar-ferias/<int:fid>', methods=['POST'])
@login_required
@gestor_required
def confirmar_ferias(fid):
    f_db = FeriasDB.query.get_or_404(fid)
    f_db.status = 'Confirmado'
    db.session.commit()
    cache.delete('carregar_tudo')
    colab = ColaboradorDB.query.get(f_db.colaborador_id)
    flash(f'Férias de {colab.nome if colab else "colaborador"} confirmadas!', 'success')
    return redirect(url_for('index'))

@app.route('/reprovar-ferias/<int:fid>', methods=['POST'])
@login_required
@gestor_required
def reprovar_ferias(fid):
    f_db = FeriasDB.query.get_or_404(fid)
    f_db.status = 'Cancelado'
    db.session.commit()
    cache.delete('carregar_tudo')
    colab = ColaboradorDB.query.get(f_db.colaborador_id)
    flash(f'Férias de {colab.nome if colab else "colaborador"} canceladas.', 'danger')
    return redirect(url_for('index'))

@app.route('/aprovar-conflito/<int:fid>', methods=['POST'])
@login_required
@gestor_required
def aprovar_conflito(fid):
    f_db = FeriasDB.query.get_or_404(fid)
    f_db.conflito_aprovado = True
    db.session.commit()
    flash('Conflito aprovado.', 'success')
    return redirect(url_for('index'))

# ─── Rotas: comissionamento manual ─────────────────────────────────────────────

def _gerar_periodos_comissao():
    """Gera lista de períodos 21/mm a 20/mm+1 a partir de 21/05/2026."""
    from dateutil.relativedelta import relativedelta as _rd
    INICIO_FIXO = date(2026, 5, 21)   # primeiro período do sistema

    # Calcular período atual (para default do filtro)
    hoje = date.today()
    if hoje.day >= 21:
        periodo_atual = date(hoje.year, hoje.month, 21)
    else:
        base = date(hoje.year, hoje.month, 1) - timedelta(days=1)
        periodo_atual = date(base.year, base.month, 21)

    # Gerar da data fixa até 6 meses no futuro
    periodos = []
    ini = INICIO_FIXO
    limite = periodo_atual + _rd(months=6)
    while ini <= limite:
        fim = ini + _rd(months=1) - timedelta(days=1)
        periodos.append({
            'label': f"{ini.strftime('%d/%m/%Y')} a {fim.strftime('%d/%m/%Y')}",
            'ini':   ini.isoformat(),
            'fim':   fim.isoformat(),
        })
        ini = ini + _rd(months=1)

    return periodos, periodo_atual


@app.route('/comissionamentos')
@login_required
@permission_required('ver_comissionamentos')
def listar_comissionamentos():
    """Lista comissionamentos manuais com filtro de período"""
    periodos, periodo_atual_ini = _gerar_periodos_comissao()

    # Filtro de período selecionado
    f_ini_str = request.args.get('periodo_ini', periodo_atual_ini.isoformat())
    f_fim_str = request.args.get('periodo_fim', '')

    # Calcular fim a partir do início se não informado
    if not f_fim_str and f_ini_str:
        try:
            from dateutil.relativedelta import relativedelta as _rd
            f_ini_d = date.fromisoformat(f_ini_str)
            f_fim_d = f_ini_d + _rd(months=1) - timedelta(days=1)
            f_fim_str = f_fim_d.isoformat()
        except Exception:
            f_fim_str = f_ini_str

    # Filtrar por data_comissao dentro do período selecionado
    query = ComissionamentoDB.query
    if f_ini_str:
        try:
            query = query.filter(ComissionamentoDB.data_comissao >= date.fromisoformat(f_ini_str))
        except Exception:
            pass
    if f_fim_str:
        try:
            query = query.filter(ComissionamentoDB.data_comissao <= date.fromisoformat(f_fim_str))
        except Exception:
            pass

    comissions_db = query.order_by(ComissionamentoDB.data_comissao.desc()).all()

    # Label do período selecionado
    periodo_label = next((p['label'] for p in periodos if p['ini'] == f_ini_str), f_ini_str)

    return render_template('comissionamentos/lista_comissionamentos.html',
                          comissionamentos=comissions_db,
                          periodos=periodos,
                          periodo_ini=f_ini_str,
                          periodo_fim=f_fim_str,
                          periodo_label=periodo_label)

def _hhmm_to_float(s: str) -> float:
    """Converte 'HH:MM' para float. Ex: '08:30' -> 8.5"""
    try:
        s = str(s).strip()
        if ':' in s:
            h, m = s.split(':', 1)
            return int(h) + int(m) / 60
        return float(s.replace(',', '.'))
    except Exception:
        return 0.0


@app.route('/novo-comissionamento', methods=['GET', 'POST'])
@login_required
@permission_required('criar_comissionamento')


def novo_comissionamento():
    """Cria novo comissionamento manual"""
    colaboradores = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()
    periodos, _ = _gerar_periodos_comissao()

    if request.method == 'POST':
        consultor_id     = request.form.get('consultor_id') or None
        consultor_nome_livre = request.form.get('consultor_nome_livre', '').strip()
        cliente          = request.form.get('cliente', '').strip()
        data_str         = request.form.get('data_comissao', '')
        horas_str        = request.form.get('horas_comissionadas', '0')
        hora_fora_estado = request.form.get('hora_fora_estado', '').strip()
        motivo           = request.form.get('motivo', '').strip()
        periodo_ini_str  = request.form.get('periodo_ini', '')
        periodo_fim_str  = request.form.get('periodo_fim', '')

        if not consultor_id and not consultor_nome_livre:
            flash('Informe o consultor (selecione da lista ou digite o nome).', 'danger')
            return render_template('comissionamentos/novo_comissionamento.html',
                                   colaboradores=colaboradores, periodos=periodos)
        if not cliente:
            flash('Cliente é obrigatório.', 'danger')
            return render_template('comissionamentos/novo_comissionamento.html',
                                   colaboradores=colaboradores, periodos=periodos)
        try:
            data_comissao = datetime.strptime(data_str, '%Y-%m-%d').date()
            if data_comissao.year < 2020 or data_comissao.year > 2100:
                raise ValueError('Ano inválido')
        except ValueError:
            flash('Data inválida. Verifique o ano informado.', 'danger')
            return render_template('comissionamentos/novo_comissionamento.html',
                                   colaboradores=colaboradores, periodos=periodos)

        horas = _hhmm_to_float(horas_str)

        # Se selecionou da lista, limpa nome livre (e vice-versa)
        if consultor_id:
            consultor_nome_livre = None

        novo = ComissionamentoDB(
            consultor_id=int(consultor_id) if consultor_id else None,
            consultor_nome=consultor_nome_livre,
            cliente=cliente,
            data_comissao=data_comissao,
            horas_comissionadas=horas,
            hora_fora_estado=hora_fora_estado,
            motivo=motivo,
            periodo_inicio=(date.fromisoformat(periodo_ini_str) if periodo_ini_str else None),
            periodo_fim=(date.fromisoformat(periodo_fim_str) if periodo_fim_str else None),
        )
        db.session.add(novo)
        db.session.commit()

        flash(f'Comissão "{cliente}" adicionada!', 'success')
        return redirect(url_for('listar_comissionamentos'))

    return render_template('comissionamentos/novo_comissionamento.html',
                          colaboradores=colaboradores, periodos=periodos)

@app.route('/editar-comissionamento/<int:cid>', methods=['GET', 'POST'])
@login_required
@permission_required('editar_comissionamento')
def editar_comissionamento(cid):
    """Edita comissionamento manual"""
    comissao_db = ComissionamentoDB.query.get_or_404(cid)
    colaboradores = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()

    if request.method == 'POST':
        consultor_id = request.form.get('consultor_id') or None
        consultor_nome_livre = request.form.get('consultor_nome_livre', '').strip()
        cliente = request.form.get('cliente', '').strip()
        data_str = request.form.get('data_comissao', '')
        horas_str = request.form.get('horas_comissionadas', '0')
        hora_fora_estado = request.form.get('hora_fora_estado', '').strip()
        motivo = request.form.get('motivo', '').strip()

        if not consultor_id and not consultor_nome_livre:
            flash('Informe o consultor (selecione da lista ou digite o nome).', 'danger')
            return redirect(url_for('editar_comissionamento', cid=cid))
        if not cliente:
            flash('Cliente é obrigatório.', 'danger')
            return redirect(url_for('editar_comissionamento', cid=cid))

        try:
            data_comissao = datetime.strptime(data_str, '%Y-%m-%d').date()
            if data_comissao.year < 2020 or data_comissao.year > 2100:
                raise ValueError('Ano inválido')
        except ValueError:
            flash('Data inválida. Verifique o ano informado.', 'danger')
            return redirect(url_for('editar_comissionamento', cid=cid))

        horas = _hhmm_to_float(horas_str)

        if consultor_id:
            consultor_nome_livre = None

        comissao_db.consultor_id = int(consultor_id) if consultor_id else None
        comissao_db.consultor_nome = consultor_nome_livre
        comissao_db.cliente = cliente
        comissao_db.data_comissao = data_comissao
        comissao_db.horas_comissionadas = horas
        comissao_db.hora_fora_estado = hora_fora_estado
        comissao_db.motivo = motivo
        db.session.commit()

        flash('Comissionamento atualizado!', 'success')
        return redirect(url_for('listar_comissionamentos'))

    return render_template('comissionamentos/editar_comissionamento.html',
                          comissao=comissao_db, colaboradores=colaboradores)

@app.route('/deletar-comissionamento/<int:cid>', methods=['GET', 'POST'])
@login_required
@permission_required('editar_comissionamento')
def deletar_comissionamento(cid):
    """Deleta comissionamento manual"""
    if request.method == 'GET':
        return redirect(url_for('listar_comissionamentos'))
    comissao_db = ComissionamentoDB.query.get_or_404(cid)
    cliente = comissao_db.cliente
    db.session.delete(comissao_db)
    db.session.commit()

    flash(f'Comissão "{cliente}" excluída!', 'success')
    return redirect(url_for('listar_comissionamentos'))

@app.route('/comissionamentos/exportar-excel')
@login_required
@permission_required('exportar_comissionamentos')
def exportar_comissionamentos_excel():
    """Exporta comissionamentos agrupados por colaborador para Excel (período filtrado)"""
    f_ini_str = request.args.get('periodo_ini', '')
    f_fim_str = request.args.get('periodo_fim', '')

    query = ComissionamentoDB.query
    if f_ini_str:
        try:
            query = query.filter(ComissionamentoDB.data_comissao >= date.fromisoformat(f_ini_str))
        except Exception:
            pass
    if f_fim_str:
        try:
            query = query.filter(ComissionamentoDB.data_comissao <= date.fromisoformat(f_fim_str))
        except Exception:
            pass
    comissions = query.all()

    # Agrupar por colaborador
    por_colaborador = {}
    for com in comissions:
        nome_colab = (com.consultor.nome if com.consultor else None) or com.consultor_nome or 'Sem Atribuição'
        if nome_colab not in por_colaborador:
            por_colaborador[nome_colab] = {
                'registros': [],
                'total_horas': 0,
                'total_registros': 0
            }
        por_colaborador[nome_colab]['registros'].append(com)
        por_colaborador[nome_colab]['total_horas'] += com.horas_comissionadas
        por_colaborador[nome_colab]['total_registros'] += 1

    # Criar workbook
    wb = Workbook()
    ws = wb.active
    ws.title = 'Comissionamentos'

    # Estilos
    header_fill  = PatternFill(start_color='1a237e', end_color='1a237e', fill_type='solid')
    header_font  = Font(bold=True, color='FFFFFF', size=11)
    subtot_fill  = PatternFill(start_color='D9EAD3', end_color='D9EAD3', fill_type='solid')
    subtot_font  = Font(bold=True, size=10, color='1c4a1c')
    data_font    = Font(size=10)
    border = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thin'),  bottom=Side(style='thin')
    )
    horas_fmt = '#,##0.00'          # formato numérico com 2 casas decimais
    center    = Alignment(horizontal='center', vertical='center')
    right_al  = Alignment(horizontal='right',  vertical='center')

    # Linha de título com o período
    periodo_titulo = f"Comissionamento Manual  |  Período: {f_ini_str} a {f_fim_str}" if f_ini_str else "Comissionamento Manual  |  Todos os períodos"
    ws.merge_cells('A1:F1')
    titulo_cell = ws['A1']
    titulo_cell.value     = periodo_titulo
    titulo_cell.font      = Font(bold=True, size=12, color='1a237e')
    titulo_cell.alignment = center

    # Cabeçalho
    headers = ['Colaborador', 'Cliente', 'Data', 'Horas Comissionadas', 'Hora Fora Estado', 'Motivo']
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=2, column=col_num)
        cell.value     = header
        cell.fill      = header_fill
        cell.font      = header_font
        cell.border    = border
        cell.alignment = center

    # Dados por colaborador
    row = 3
    for nome_colab in sorted(por_colaborador.keys()):
        grupo    = por_colaborador[nome_colab]
        primeiro = True
        row_ini  = row

        for com in grupo['registros']:
            ws.cell(row=row, column=1).value = nome_colab if primeiro else ''
            ws.cell(row=row, column=2).value = com.cliente
            ws.cell(row=row, column=3).value = com.data_comissao.strftime('%d/%m/%Y')

            # Horas: valor numérico com formato decimal
            hc = ws.cell(row=row, column=4)
            hc.value           = com.horas_comissionadas or 0
            hc.number_format   = horas_fmt
            hc.alignment       = right_al

            ws.cell(row=row, column=5).value = com.hora_fora_estado or ''
            ws.cell(row=row, column=6).value = com.motivo or ''

            for col in range(1, 7):
                ws.cell(row=row, column=col).font   = data_font
                ws.cell(row=row, column=col).border = border

            primeiro = False
            row += 1

        # Subtotal por colaborador (fórmula SUM sobre as linhas do grupo)
        ws.cell(row=row, column=1).value = f'Total — {nome_colab}'
        ws.cell(row=row, column=2).value = f"{grupo['total_registros']} lançamento(s)"

        subtot = ws.cell(row=row, column=4)
        subtot.value         = f'=SUM(D{row_ini}:D{row - 1})'
        subtot.number_format = horas_fmt
        subtot.alignment     = right_al

        for col in range(1, 7):
            ws.cell(row=row, column=col).fill   = subtot_fill
            ws.cell(row=row, column=col).font   = subtot_font
            ws.cell(row=row, column=col).border = border

        row += 2  # linha em branco entre colaboradores

    # Ajustar largura das colunas
    ws.column_dimensions['A'].width = 25
    ws.column_dimensions['B'].width = 25
    ws.column_dimensions['C'].width = 14
    ws.column_dimensions['D'].width = 20
    ws.column_dimensions['E'].width = 18
    ws.column_dimensions['F'].width = 35
    ws.row_dimensions[1].height = 22
    ws.row_dimensions[2].height = 18

    # Salvar em memória
    output = BytesIO()
    wb.save(output)
    output.seek(0)

    # Enviar arquivo
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'Comissionamento_Manual_{f_ini_str or date.today().strftime("%Y%m%d")}.xlsx'
    )

# ─── Rotas: projetos ERP ──────────────────────────────────────────────────────

@app.route('/minhas-atividades')
@login_required
def minhas_atividades():
    """Atividades pendentes atribuídas ao colaborador logado, agrupadas por projeto."""
    if not current_user.colaborador_id:
        flash('Sua conta não está vinculada a um colaborador.', 'warning')
        return redirect(url_for('listar_projetos'))

    atividades = (ERPAtividadeDB.query
                  .filter_by(responsavel_id=current_user.colaborador_id)
                  .filter(ERPAtividadeDB.status_atividade != 'Concluída')
                  .order_by(ERPAtividadeDB.data_reuniao.asc().nulls_last(),
                            ERPAtividadeDB.criado_em.asc())
                  .all())

    # Agrupar por projeto — busca todos de uma vez (evita N+1)
    pids = {a.projeto_id for a in atividades}
    projs = {p.id: p for p in ERPProjetoDB.query.filter(ERPProjetoDB.id.in_(pids)).all()} if pids else {}
    projetos_map = {}
    for a in atividades:
        pid = a.projeto_id
        if pid not in projetos_map:
            projetos_map[pid] = {'projeto': projs.get(pid), 'atividades': []}
        projetos_map[pid]['atividades'].append(a)

    grupos = list(projetos_map.values())
    return render_template('projetos/minhas_atividades.html',
                           grupos=grupos, total=len(atividades),
                           today=date.today())


def _projetos_filtrados_da_querystring():
    """Aplica os filtros da lista de projetos (coordenador, modelo, porte e status)
    lidos da querystring. Compartilhada entre a lista e a exportacao para Excel.
    Retorna (projetos, todos_projetos, responsavel_filtro, modelo_filtro,
    porte_filtro, status_filtro)."""
    projetos_db = ERPProjetoDB.query.order_by(ERPProjetoDB.criado_em.desc()).all()
    todos_projetos = db_to_projetos_batch_lite(projetos_db)  # already batches colabs

    # Filtro por responsável (coordenador)
    # Se o parâmetro não veio na URL (primeiro acesso), pré-filtra pelos projetos
    # do coordenador logado. Se veio como 'todos' (opção "Coordenador: todos"
    # selecionada explicitamente), mostra todos os projetos independente de quem
    # está logado — distinguir isso de "não veio" é o que corrige o bug de o
    # coordenador não conseguir ver todos os projetos.
    responsavel_param = request.args.get('responsavel_id')
    if responsavel_param is None:
        if not current_user.is_gestor and current_user.colaborador_id:
            responsavel_id = current_user.colaborador_id
            responsavel_filtro = str(responsavel_id)
        else:
            responsavel_id = None
            responsavel_filtro = ''
    elif responsavel_param in ('', 'todos'):
        responsavel_id = None
        responsavel_filtro = 'todos'
    else:
        try:
            responsavel_id = int(responsavel_param)
            responsavel_filtro = str(responsavel_id)
        except (ValueError, TypeError):
            responsavel_id = None
            responsavel_filtro = ''

    if responsavel_id is not None:
        todos_projetos = [p for p in todos_projetos if p.responsavel_id == responsavel_id]

    # Filtro por modelo de projeto
    modelo_filtro = request.args.get('modelo', '')
    if modelo_filtro == 'Treinamento':
        # Agrupa Treinamento + Rollout juntos
        todos_projetos = [p for p in todos_projetos
                          if getattr(p, 'modelo_projeto', 'Tradicional') in ('Treinamento', 'Rollout')]
    elif modelo_filtro:
        todos_projetos = [p for p in todos_projetos
                          if getattr(p, 'modelo_projeto', 'Tradicional') == modelo_filtro]

    # Filtro por porte (vindo do gráfico "Projetos por Porte" do resumo)
    PORTES = ('Estratégico', 'Premium', 'Medium', 'Standard')
    porte_filtro = request.args.get('porte', '')
    if porte_filtro == 'Não informado':
        todos_projetos = [p for p in todos_projetos if p.potencial_cliente not in PORTES]
    elif porte_filtro in PORTES:
        todos_projetos = [p for p in todos_projetos if p.potencial_cliente == porte_filtro]
    else:
        porte_filtro = ''

    # Filtros de status
    status_filtro = request.args.get('status', 'todos')
    if status_filtro == 'atrasados':
        projetos = [p for p in todos_projetos if p.esta_atrasado()]
    elif status_filtro == 'ativos':
        projetos = [p for p in todos_projetos if p.status in ('Em andamento', 'Paralisado')]
    elif status_filtro == 'atencao':
        projetos = [p for p in todos_projetos if p.ponto_atencao]
    elif status_filtro == 'longa_execucao':
        projetos = [p for p in todos_projetos if p.alerta_longa_execucao]
    elif status_filtro != 'todos':
        projetos = [p for p in todos_projetos if p.status == status_filtro]
    else:
        projetos = todos_projetos


    return (projetos, todos_projetos, responsavel_filtro, modelo_filtro,
            porte_filtro, status_filtro)


def _parse_valor_brl(s):
    """Converte '1.234,56', '1234,56', '1234.56' ou 'R$ 1.234' em float. Vazio -> None."""
    s = (s or '').replace('R$', '').replace(' ', '').strip()
    if not s:
        return None
    if ',' in s:
        s = s.replace('.', '').replace(',', '.')
    elif re.fullmatch(r'\d{1,3}(\.\d{3})+', s):
        s = s.replace('.', '')
    return float(s)


def _parse_horas(s):
    """Converte '120', '120,5' ou '120:30' em horas decimais. Vazio -> None."""
    s = (s or '').strip().lower().replace('h', '')
    if not s:
        return None
    if ':' in s:
        h, m = s.split(':', 1)
        return int(h or 0) + int(m or 0) / 60
    return float(s.replace(',', '.'))


@app.template_filter('brl')
def _filtro_brl(v):
    if v is None:
        return ''
    return 'R$ ' + f'{float(v):,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')


@app.template_filter('horas')
def _filtro_horas(v):
    """Horas decimais -> 'HH:MM' (ex.: 120.5 -> '120:30')."""
    if v is None:
        return ''
    minutos = int(round(float(v) * 60))
    return f'{minutos // 60}:{minutos % 60:02d}'


@app.route('/projetos')
@login_required
@permission_required('ver_projetos')
def listar_projetos():
    """Lista todos os projetos ERP com filtros opcionais"""
    (projetos, todos_projetos, responsavel_filtro, modelo_filtro,
     porte_filtro, status_filtro) = _projetos_filtrados_da_querystring()

    analytics = ProjetoAnalytics(todos_projetos)
    resumo = analytics.resumo_geral()
    # Contadores extras
    resumo['paralisados']     = sum(1 for p in todos_projetos if p.status == 'Paralisado')
    resumo['atrasados']       = sum(1 for p in todos_projetos if p.esta_atrasado())
    resumo['em_atencao']      = sum(1 for p in todos_projetos if p.ponto_atencao)
    resumo['longa_execucao']  = sum(1 for p in todos_projetos if p.alerta_longa_execucao)

    # Obter lista de coordenadores para o filtro
    coordenadores_filtro = obter_coordenadores()
    responsavel_nome = ''
    if responsavel_filtro:
        try:
            colab_resp = next((c for c in coordenadores_filtro if c.id == int(responsavel_filtro)), None)
            responsavel_nome = colab_resp.nome if colab_resp else ''
        except (ValueError, TypeError):
            pass

    return render_template('projetos/lista_projetos.html',
                          projetos=projetos,
                          status_filtro=status_filtro,
                          modelo_filtro=modelo_filtro,
                          porte_filtro=porte_filtro,
                          responsavel_filtro=responsavel_filtro,
                          responsavel_nome=responsavel_nome,
                          coordenadores=coordenadores_filtro,
                          resumo=resumo)

@app.route('/projetos/exportar-excel')
@login_required
@permission_required('ver_projetos')
def exportar_projetos_excel():
    """Exporta para Excel a lista de projetos com os filtros atuais da tela:
    nome do projeto, coordenador responsavel, status, tipo, porte, data de aceite e % de conclusao."""
    projetos, _, _, _, _, status_filtro = _projetos_filtrados_da_querystring()
    projetos = sorted(projetos, key=lambda p: (p.nome or '').upper())

    wb = Workbook()
    ws = wb.active
    ws.title = 'Projetos'
    cab_fill = PatternFill(start_color='1F3864', end_color='1F3864', fill_type='solid')
    cab_font = Font(name='Arial', size=11, bold=True, color='FFFFFF')
    borda = Border(left=Side(style='thin'), right=Side(style='thin'),
                   top=Side(style='thin'), bottom=Side(style='thin'))
    for ci, titulo in enumerate(['Projeto', 'Coordenador Responsável', 'Status', 'Tipo do Projeto', 'Porte do Projeto',
                                       'Data de Aceite', '% de Conclusão'], 1):
        c = ws.cell(row=1, column=ci, value=titulo)
        c.fill, c.font, c.border = cab_fill, cab_font, borda
        c.alignment = Alignment(horizontal='center', vertical='center')
    for ri, p in enumerate(projetos, 2):
        for ci, valor in enumerate([p.nome, p.responsavel or 'Sem coordenador', p.status,
                                 p.modelo_projeto or 'Tradicional',
                                 p.potencial_cliente or 'Não informado',
                                 p.data_aceite, (p.percentual_geral() or 0) / 100], 1):
            c = ws.cell(row=ri, column=ci, value=valor)
            c.font, c.border = Font(name='Arial', size=10), borda
            if ci == 6:
                c.number_format = 'DD/MM/YYYY'
                c.alignment = Alignment(horizontal='center')
            elif ci == 7:
                c.number_format = '0%'
                c.alignment = Alignment(horizontal='center')
    ws.column_dimensions['A'].width = 55
    ws.column_dimensions['B'].width = 30
    ws.column_dimensions['C'].width = 16
    ws.column_dimensions['D'].width = 18
    ws.column_dimensions['E'].width = 18
    ws.column_dimensions['F'].width = 16
    ws.column_dimensions['G'].width = 16
    ws.freeze_panes = 'A2'
    if projetos:
        ws.auto_filter.ref = f'A1:G{len(projetos) + 1}'

    saida = BytesIO()
    wb.save(saida)
    saida.seek(0)
    rotulo = {'todos': 'Todos', 'ativos': 'Ativos', 'atrasados': 'Atrasados', 'atencao': 'Atencao',
              'longa_execucao': 'Longa_execucao'}.get(status_filtro, status_filtro.replace(' ', '_'))
    return send_file(saida,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=True,
                     download_name=f"Projetos_{rotulo}_{date.today().strftime('%Y%m%d')}.xlsx")


@app.route('/dashboard-projetos')
@login_required
def dashboard_projetos():
    """Dashboard com visão geral dos projetos e indicadores por coordenador"""
    projetos_db = ERPProjetoDB.query.all()
    # Build resp_map once here to avoid second colaboradores query inside batch_lite
    _resp_ids_dp = {p.responsavel_id for p in projetos_db if p.responsavel_id}
    _resp_map_dp = {c.id: c.nome for c in ColaboradorDB.query.filter(
        ColaboradorDB.id.in_(_resp_ids_dp)).all()} if _resp_ids_dp else {}
    projetos = db_to_projetos_batch_lite(projetos_db, resp_map=_resp_map_dp)  # no extra query

    analytics = ProjetoAnalytics(projetos)

    # Stats gerais
    stats = {
        # Total/Tradicionais/Treino-Rollout: so projetos ativos (Em andamento e
        # Paralisado), igual ao Dashboard.
        'total_projetos': sum(1 for p in projetos if p.status in ('Em andamento', 'Paralisado')),
        'em_andamento': sum(1 for p in projetos if p.status == 'Em andamento'),
        'paralisados': sum(1 for p in projetos if p.status == 'Paralisado'),
        'finalizados': sum(1 for p in projetos if p.status == 'Finalizado'),
        'atrasados': sum(1 for p in projetos if p.esta_atrasado()),
        'progresso_medio': analytics.percentual_conclusao_geral(),
        'valor_total_em_andamento': sum(p.valor_mensalidades for p in projetos if p.status == 'Em andamento'),
        'tradicionais': sum(1 for p in projetos_db if p.status in ('Em andamento', 'Paralisado')
                            and (p.modelo_projeto or 'Tradicional') == 'Tradicional'),
        'treino_rollout': sum(1 for p in projetos_db if p.status in ('Em andamento', 'Paralisado')
                              and (p.modelo_projeto or '') in ('Treinamento', 'Rollout')),
    }

    # Projetos atrasados
    projetos_atrasados = [p for p in projetos if p.esta_atrasado()]

    # Próximos vencimentos (30 dias)
    projetos_vencimento_proximo = [p for p in projetos
                                   if 0 < p.dias_restantes() <= 30
                                   and p.status == 'Em andamento']
    projetos_vencimento_proximo.sort(key=lambda p: p.dias_restantes())

    # Resumo por coordenador
    coordenadores_resumo = {}
    for p in projetos:
        resp = p.responsavel or 'Sem atribuição'
        if resp not in coordenadores_resumo:
            coordenadores_resumo[resp] = {
                'nome': resp,
                'responsavel_id': p.responsavel_id,
                'projetos_total': 0,
                'em_andamento': 0,
                'paralisados': 0,
                'finalizados': 0,
                'atrasados': 0,
                'valor_total': 0,
                'projetos_lista': []
            }
        coordenadores_resumo[resp]['projetos_lista'].append(p)
        # Total e valor/mês contam apenas projetos ATIVOS (Em andamento ou
        # Paralisado). Finalizados e Cancelados ficam de fora do somatório.
        if p.status in ('Em andamento', 'Paralisado'):
            coordenadores_resumo[resp]['projetos_total'] += 1
            coordenadores_resumo[resp]['valor_total'] += p.valor_mensalidades
        if p.status == 'Em andamento':
            coordenadores_resumo[resp]['em_andamento'] += 1
        elif p.status == 'Paralisado':
            coordenadores_resumo[resp]['paralisados'] += 1
        elif p.status == 'Finalizado':
            coordenadores_resumo[resp]['finalizados'] += 1
        if p.esta_atrasado():
            coordenadores_resumo[resp]['atrasados'] += 1

    coordenadores_resumo = list(coordenadores_resumo.values())
    # Remove "Sem atribuição" se não tiver projetos ativos (em andamento ou atrasados)
    coordenadores_resumo = [
        c for c in coordenadores_resumo
        if c['nome'] != 'Sem atribuição' or c['em_andamento'] > 0 or c['atrasados'] > 0
    ]
    coordenadores_resumo.sort(key=lambda x: x['projetos_total'], reverse=True)

    # Total por porte: só projetos ativos (Em andamento/Paralisado — exclui
    # Finalizado e Cancelado) da metodologia Tradicional.
    portes_ordem = ['Estratégico', 'Premium', 'Medium', 'Standard']
    resumo_porte = {p: 0 for p in portes_ordem}
    porte_sem_info = 0
    for p in projetos_db:
        if p.status not in ('Em andamento', 'Paralisado'):
            continue
        if (p.modelo_projeto or 'Tradicional') != 'Tradicional':
            continue
        if p.potencial_cliente in portes_ordem:
            resumo_porte[p.potencial_cliente] += 1
        else:
            porte_sem_info += 1

    return render_template('projetos/dashboard_projetos.html',
                          stats=stats,
                          projetos_atrasados=projetos_atrasados,
                          projetos_vencimento_proximo=projetos_vencimento_proximo,
                          coordenadores_resumo=coordenadores_resumo,
                          resumo_porte=resumo_porte,
                          porte_sem_info=porte_sem_info)


# ─── Validator para Projetos ─────────────────────────────────────────────────
class ProjetoValidator:
    """Validador de dados para projetos, módulos e unidades"""

    @staticmethod
    def validar_projeto(nome: str, data_aceite, data_conclusao) -> tuple:
        """Valida dados do projeto. Retorna (válido, mensagem_erro)"""
        if not nome or not nome.strip():
            return False, "Nome do projeto é obrigatório"
        if not data_aceite:
            return False, "Data de aceite é obrigatória"
        return True, ""

    @staticmethod
    def validar_modulo(nome: str) -> tuple:
        """Valida dados do módulo. Retorna (válido, mensagem_erro)"""
        if not nome or not nome.strip():
            return False, "Nome do módulo é obrigatório"
        return True, ""

    @staticmethod
    def validar_unidade(nome: str) -> tuple:
        """Valida dados da unidade. Retorna (válido, mensagem_erro)"""
        if not nome or not nome.strip():
            return False, "Nome da unidade é obrigatório"
        return True, ""

    @staticmethod
    def validar_atividade(nome: str) -> tuple:
        """Valida dados da atividade. Retorna (válido, mensagem_erro)"""
        if not nome or not nome.strip():
            return False, "Nome da atividade é obrigatório"
        return True, ""


@app.route('/novo-projeto', methods=['GET', 'POST'])
@login_required
@permission_required('criar_projeto')
def novo_projeto():
    """Cria novo projeto ERP"""
    colaboradores = obter_coordenadores()

    if request.method == 'POST':
        nome = request.form.get('nome', '').strip().upper()
        try:
            data_aceite = datetime.strptime(request.form.get('data_aceite', ''), '%Y-%m-%d').date()
        except ValueError:
            flash('Data de aceite inválida.', 'danger')
            return render_template('projetos/novo_projeto.html', colaboradores=colaboradores, modelos=PROJETO_MODELOS)

        # Data de conclusão é opcional
        data_conclusao_str = request.form.get('data_conclusao', '').strip()
        data_conclusao = None
        if data_conclusao_str:
            try:
                data_conclusao = datetime.strptime(data_conclusao_str, '%Y-%m-%d').date()
            except ValueError:
                flash('Data de conclusão inválida.', 'danger')
                return render_template('projetos/novo_projeto.html', colaboradores=colaboradores, modelos=PROJETO_MODELOS)

        valor_str = request.form.get('valor_mensalidades', '0').replace(',', '.')
        try:
            valor = float(valor_str) if valor_str else 0
        except ValueError:
            valor = 0

        responsavel_id = request.form.get('responsavel_id')
        if responsavel_id:
            responsavel_id = int(responsavel_id)
        else:
            responsavel_id = None

        descricao = request.form.get('descricao', '').strip()
        numero_unidades = request.form.get('numero_unidades', '1')
        try:
            numero_unidades = int(numero_unidades) if numero_unidades else 1
        except ValueError:
            numero_unidades = 1

        potencial_cliente = request.form.get('potencial_cliente', 'Medium')
        tipo_projeto = request.form.get('tipo_projeto', 'Novo')
        modelo_projeto = request.form.get('modelo_projeto', 'Tradicional')
        cidade = request.form.get('cidade', '').strip().upper() or None
        estado = request.form.get('estado', '').strip().upper() or None
        consultores_envolvidos = request.form.get('consultores_envolvidos', '').strip() or None
        try:
            horas_contratadas   = _parse_horas(request.form.get('horas_contratadas'))
            horas_faturadas     = _parse_horas(request.form.get('horas_faturadas'))
            horas_nao_faturadas = _parse_horas(request.form.get('horas_nao_faturadas'))
        except ValueError:
            flash('Valor inválido em Horas. Use números, ex.: 120 ou 120:30.', 'danger')
            return render_template('projetos/novo_projeto.html', colaboradores=colaboradores, modelos=PROJETO_MODELOS)

        # Validação básica
        if not nome:
            flash('Nome do projeto é obrigatório.', 'danger')
            return render_template('projetos/novo_projeto.html', colaboradores=colaboradores, modelos=PROJETO_MODELOS)
        if not responsavel_id:
            flash('Responsável (Coordenador) é obrigatório.', 'danger')
            return render_template('projetos/novo_projeto.html', colaboradores=colaboradores, modelos=PROJETO_MODELOS)
        if horas_contratadas is None:
            flash('Horas de Serviço Contratadas é obrigatório.', 'danger')
            return render_template('projetos/novo_projeto.html', colaboradores=colaboradores, modelos=PROJETO_MODELOS)

        # Verificar duplicata
        if ERPProjetoDB.query.filter_by(nome_projeto=nome).first():
            flash(f'Projeto com nome "{nome}" já existe.', 'danger')
            return render_template('projetos/novo_projeto.html', colaboradores=colaboradores, modelos=PROJETO_MODELOS)

        # Criar novo projeto
        novo = ERPProjetoDB(
            nome_projeto=nome,
            data_aceite=data_aceite,
            data_conclusao=data_conclusao,
            status='Em andamento',
            responsavel_id=responsavel_id,
            valor_mensalidades=valor,
            descricao=descricao,
            percentual_conclusao=0,
            numero_unidades=numero_unidades,
            potencial_cliente=potencial_cliente,
            tipo_projeto=tipo_projeto,
            modelo_projeto=modelo_projeto,
            cidade=cidade,
            estado=estado,
            consultores_envolvidos=consultores_envolvidos,
            horas_contratadas=horas_contratadas,
            horas_faturadas=horas_faturadas,
            horas_nao_faturadas=horas_nao_faturadas,
        )
        db.session.add(novo)
        db.session.commit()

        flash(f'Projeto "{nome}" criado com sucesso!', 'success')
        return redirect(url_for('detalhe_projeto', pid=novo.id))

    return render_template('projetos/novo_projeto.html', colaboradores=colaboradores, modelos=PROJETO_MODELOS)

@app.route('/projeto/<int:pid>')
@login_required
def detalhe_projeto(pid):
    """Exibe detalhes completos de um projeto"""
    p_db = ERPProjetoDB.query.get_or_404(pid)
    # Load colabs once; reuse for responsavel lookup AND form dropdown (avoids extra query)
    colaboradores = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()
    colabs_map = {c.id: c.nome for c in colaboradores}
    projeto = db_to_projeto(p_db, colabs_map=colabs_map)
    repasses = ERPRepasseDB.query.filter_by(projeto_id=pid).order_by(
        ERPRepasseDB.data_repasse.desc(), ERPRepasseDB.id.desc()).all()
    despesas = ERPDespesaDB.query.filter_by(projeto_id=pid).order_by(ERPDespesaDB.id.asc()).all()
    # Sugestoes de tipo: lista padrao + tipos ja usados em qualquer projeto
    usados = [t for (t,) in db.session.query(ERPDespesaDB.tipo).distinct().all() if t]
    tipos_despesa = sorted(set(TIPOS_DESPESA_SUGERIDOS) | set(usados), key=str.lower)

    return render_template('projetos/detalhe_projeto.html',
                          projeto=projeto,
                          p_db=p_db,
                          colaboradores=colaboradores,
                          repasses=repasses,
                          despesas=despesas,
                          total_despesas=sum(d.valor for d in despesas),
                          tipos_despesa=tipos_despesa)

@app.route('/editar-projeto/<int:pid>', methods=['GET', 'POST'])
@login_required
@permission_required('editar_projeto')
def editar_projeto(pid):
    """Edita um projeto ERP"""
    p_db = ERPProjetoDB.query.get_or_404(pid)
    colaboradores = obter_coordenadores()

    if request.method == 'POST':
        nome = request.form.get('nome', '').strip().upper()
        try:
            data_aceite = datetime.strptime(request.form.get('data_aceite', ''), '%Y-%m-%d').date()
        except ValueError:
            flash('Data de aceite inválida.', 'danger')
            return redirect(url_for('editar_projeto', pid=pid))

        # Data de conclusão é opcional
        data_conclusao_str = request.form.get('data_conclusao', '').strip()
        data_conclusao = p_db.data_conclusao  # mantém valor atual se vazio
        if data_conclusao_str:
            try:
                data_conclusao = datetime.strptime(data_conclusao_str, '%Y-%m-%d').date()
            except ValueError:
                flash('Data de conclusão inválida.', 'danger')
                return redirect(url_for('editar_projeto', pid=pid))

        valor_str = request.form.get('valor_mensalidades', '0').replace(',', '.')
        try:
            valor = float(valor_str) if valor_str else 0
        except ValueError:
            valor = 0

        status = request.form.get('status', 'Em andamento')
        responsavel_id = request.form.get('responsavel_id')
        if responsavel_id:
            responsavel_id = int(responsavel_id)
        else:
            responsavel_id = None

        descricao = request.form.get('descricao', '').strip()
        percentual = request.form.get('percentual_conclusao', '0').replace(',', '.')
        try:
            percentual = float(percentual) if percentual else 0
        except ValueError:
            percentual = 0

        numero_unidades = request.form.get('numero_unidades', '1')
        try:
            numero_unidades = int(numero_unidades) if numero_unidades else 1
        except ValueError:
            numero_unidades = 1

        potencial_cliente = request.form.get('potencial_cliente', 'Medium')
        tipo_projeto = request.form.get('tipo_projeto', 'Novo')
        modelo_projeto = request.form.get('modelo_projeto', 'Tradicional')
        ponto_atencao = bool(request.form.get('ponto_atencao'))
        cidade = request.form.get('cidade', '').strip().upper() or None
        estado = request.form.get('estado', '').strip().upper() or None
        consultores_envolvidos = request.form.get('consultores_envolvidos', '').strip() or None
        try:
            horas_contratadas   = _parse_horas(request.form.get('horas_contratadas'))
            horas_faturadas     = _parse_horas(request.form.get('horas_faturadas'))
            horas_nao_faturadas = _parse_horas(request.form.get('horas_nao_faturadas'))
        except ValueError:
            flash('Valor inválido em Horas. Use números, ex.: 120 ou 120:30.', 'danger')
            return redirect(url_for('editar_projeto', pid=pid))

        # Validação
        if not responsavel_id:
            flash('Responsável (Coordenador) é obrigatório.', 'danger')
            return redirect(url_for('editar_projeto', pid=pid))
        if horas_contratadas is None:
            flash('Horas de Serviço Contratadas é obrigatório.', 'danger')
            return redirect(url_for('editar_projeto', pid=pid))
        valido, erro = ProjetoValidator.validar_projeto(nome, data_aceite, data_conclusao)
        if not valido:
            flash(f'Erro: {erro}', 'danger')
            return redirect(url_for('editar_projeto', pid=pid))

        # Atualizar
        p_db.nome_projeto = nome.upper()
        p_db.data_aceite = data_aceite
        p_db.data_conclusao = data_conclusao
        p_db.status = status
        p_db.responsavel_id = responsavel_id
        p_db.valor_mensalidades = valor
        p_db.descricao = descricao
        p_db.percentual_conclusao = percentual
        p_db.numero_unidades = numero_unidades
        p_db.potencial_cliente = potencial_cliente
        p_db.tipo_projeto = tipo_projeto
        p_db.modelo_projeto = modelo_projeto
        p_db.ponto_atencao = ponto_atencao
        p_db.cidade = cidade
        p_db.estado = estado
        p_db.consultores_envolvidos = consultores_envolvidos
        p_db.horas_contratadas = horas_contratadas
        p_db.horas_faturadas = horas_faturadas
        p_db.horas_nao_faturadas = horas_nao_faturadas
        db.session.commit()

        flash(f'Projeto "{nome}" atualizado!', 'success')
        return redirect(url_for('detalhe_projeto', pid=pid))

    projeto = db_to_projeto(p_db)
    return render_template('projetos/editar_projeto.html', modelos=PROJETO_MODELOS,
                          projeto=projeto,
                          p_db=p_db,
                          colaboradores=colaboradores)

@app.route('/projeto/<int:pid>/concluir', methods=['POST'])
@login_required
@permission_required('finalizar_projeto')
def concluir_projeto(pid):
    """Marca projeto como finalizado"""
    p_db = ERPProjetoDB.query.get_or_404(pid)

    if p_db.status == 'Finalizado':
        flash('Projeto já está finalizado.', 'warning')
    else:
        p_db.status = 'Finalizado'
        p_db.percentual_conclusao = 100
        db.session.commit()
        flash(f'Projeto "{p_db.nome_projeto}" marcado como finalizado!', 'success')

    return redirect(url_for('detalhe_projeto', pid=pid))

@app.route('/projeto/<int:pid>/reativar', methods=['POST'])
@login_required
@permission_required('finalizar_projeto')
def reativar_projeto(pid):
    """Volta projeto de Finalizado/Paralisado para Em andamento"""
    p_db = ERPProjetoDB.query.get_or_404(pid)

    if p_db.status not in ('Finalizado', 'Paralisado'):
        flash('Apenas projetos finalizados ou paralisados podem ser reativados.', 'warning')
    else:
        p_db.status = 'Em andamento'
        db.session.commit()
        flash(f'Projeto "{p_db.nome_projeto}" reativado para Em Andamento!', 'success')

    return redirect(url_for('detalhe_projeto', pid=pid))


@app.route('/projeto/<int:pid>/paralisar', methods=['POST'])
@login_required
@permission_required('finalizar_projeto')
def paralisar_projeto(pid):
    """Marca projeto como Paralisado"""
    p_db = ERPProjetoDB.query.get_or_404(pid)
    if p_db.status == 'Em andamento':
        p_db.status = 'Paralisado'
        db.session.commit()
        flash(f'Projeto "{p_db.nome_projeto}" marcado como Paralisado.', 'warning')
    else:
        flash('Apenas projetos em andamento podem ser paralisados.', 'warning')
    return redirect(url_for('detalhe_projeto', pid=pid))


@app.route('/projeto/<int:pid>/excluir', methods=['POST'])
@login_required
@permission_required('excluir_projeto')
def excluir_projeto(pid):
    """Exclui um projeto e todos os seus módulos, unidades e atividades."""
    p_db = ERPProjetoDB.query.get_or_404(pid)
    nome = p_db.nome_projeto

    # Excluir registros filhos primeiro (cascata manual)
    ERPAtividadeDB.query.filter_by(projeto_id=pid).delete()
    ERPUnidadeDB.query.filter_by(projeto_id=pid).delete()
    ERPModuloDB.query.filter_by(projeto_id=pid).delete()
    ERPRepasseDB.query.filter_by(projeto_id=pid).delete()
    ERPDespesaDB.query.filter_by(projeto_id=pid).delete()
    db.session.delete(p_db)
    db.session.commit()

    flash(f'Projeto "{nome}" excluído permanentemente.', 'success')
    return redirect(url_for('listar_projetos'))


@app.route('/projeto/<int:pid>/toggle-atencao', methods=['POST'])
@login_required
@permission_required('editar_projeto')
def toggle_atencao_projeto(pid):
    """Alterna o flag ponto_atencao de um projeto."""
    p_db = ERPProjetoDB.query.get_or_404(pid)
    p_db.ponto_atencao = not bool(p_db.ponto_atencao)
    db.session.commit()
    estado = 'ativado' if p_db.ponto_atencao else 'removido'
    flash(f'Ponto de atenção {estado} em "{p_db.nome_projeto}".', 'warning' if p_db.ponto_atencao else 'success')
    return redirect(request.referrer or url_for('detalhe_projeto', pid=pid))


@app.route('/projeto/<int:pid>/modulo', methods=['POST'])
@login_required
@permission_required('adicionar_modulo')
def adicionar_modulo(pid):
    """Adiciona módulo a um projeto"""
    p_db = ERPProjetoDB.query.get_or_404(pid)

    nome = request.form.get('modulo', '').strip()
    percentual_str = request.form.get('percentual_conclusao', '0').replace(',', '.')

    # Validação do nome
    if not nome:
        flash('Nome do módulo é obrigatório.', 'danger')
        return redirect(url_for('detalhe_projeto', pid=pid) + '#modulos')

    # Processar percentual
    try:
        percentual = float(percentual_str)
        percentual = max(0, min(100, percentual))  # Limitar entre 0 e 100
    except ValueError:
        percentual = 0

    novo_modulo = ERPModuloDB(
        projeto_id=pid,
        modulo=nome,
        status_modulo='Concluído' if percentual >= 100 else 'Planejado',
        data_inicio_modulo=None,
        data_conclusao_modulo=None,
        percentual_conclusao=percentual
    )
    db.session.add(novo_modulo)
    db.session.commit()

    flash(f'Módulo "{nome}" adicionado!', 'success')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#modulos')

@app.route('/projeto/<int:pid>/modulos-lote', methods=['POST'])
@login_required
@permission_required('adicionar_modulo')
def adicionar_modulos_lote(pid):
    """Adiciona vários módulos de uma vez, um por linha."""
    p_db = ERPProjetoDB.query.get_or_404(pid)

    nomes_raw = request.form.get('modulos', '')
    nomes = [n.strip() for n in nomes_raw.splitlines() if n.strip()]

    if not nomes:
        flash('Informe ao menos um módulo.', 'danger')
        return redirect(url_for('detalhe_projeto', pid=pid) + '#modulos')

    for nome in nomes:
        db.session.add(ERPModuloDB(
            projeto_id=pid,
            modulo=nome,
            status_modulo='Planejado',
            data_inicio_modulo=None,
            data_conclusao_modulo=None,
            percentual_conclusao=0
        ))
    db.session.commit()

    flash(f'{len(nomes)} módulo(s) adicionado(s)!', 'success')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#modulos')

@app.route('/projeto/<int:pid>/unidade', methods=['POST'])
@login_required
@permission_required('adicionar_unidade')
def adicionar_unidade(pid):
    """Adiciona unidade a um projeto"""
    p_db = ERPProjetoDB.query.get_or_404(pid)

    nome = request.form.get('unidade', '').strip()

    # Validação
    valido, erro = ProjetoValidator.validar_unidade(nome)
    if not valido:
        flash(f'Erro: {erro}', 'danger')
        return redirect(url_for('detalhe_projeto', pid=pid) + '#unidades')

    nova_unidade = ERPUnidadeDB(
        projeto_id=pid,
        unidade=nome,
        status_unidade='Não iniciado',
        data_inicio_unidade=None,
        data_conclusao_unidade=None
    )
    db.session.add(nova_unidade)
    db.session.commit()

    flash(f'Unidade "{nome}" adicionada!', 'success')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#unidades')

@app.route('/projeto/<int:mid>/editar-modulo/<int:mid_id>', methods=['POST'])
@login_required
@can_manage_required
def editar_modulo(mid, mid_id):
    """Edita um módulo"""
    modulo_db = ERPModuloDB.query.get_or_404(mid_id)

    # Permitir alterar nome do módulo
    nome = request.form.get('modulo', modulo_db.modulo).strip()
    status = request.form.get('status', modulo_db.status_modulo)
    percentual_str = request.form.get('percentual_conclusao', str(modulo_db.percentual_conclusao or 0)).replace(',', '.')

    try:
        percentual = float(percentual_str)
        percentual = max(0, min(100, percentual))  # Limitar entre 0 e 100
    except ValueError:
        percentual = modulo_db.percentual_conclusao or 0

    if percentual >= 100:
        status = 'Concluído'
    elif status == 'Concluído' and percentual < 100:
        status = 'Em Progresso'

    modulo_db.modulo = nome
    modulo_db.status_modulo = status
    modulo_db.percentual_conclusao = percentual
    db.session.commit()

    flash('Módulo atualizado!', 'success')
    return redirect(url_for('detalhe_projeto', pid=mid) + '#modulos')

@app.route('/projeto/<int:pid>/modulo/<int:mid>/percentual', methods=['POST'])
@login_required
@permission_required('adicionar_modulo')
def atualizar_percentual_modulo(pid, mid):
    """Atualiza o percentual de um módulo via fetch (edição inline, sem reload)."""
    modulo_db = ERPModuloDB.query.get_or_404(mid)
    try:
        pct = float(request.form.get('percentual', '0').replace(',', '.'))
    except ValueError:
        return jsonify({'erro': 'percentual inválido'}), 400
    pct = max(0, min(100, pct))

    modulo_db.percentual_conclusao = pct
    if pct >= 100:
        modulo_db.status_modulo = 'Concluído'
    elif modulo_db.status_modulo == 'Concluído':
        modulo_db.status_modulo = 'Em Progresso'
    elif pct > 0 and modulo_db.status_modulo == 'Planejado':
        modulo_db.status_modulo = 'Em Progresso'
    db.session.commit()

    return jsonify({'percentual': pct, 'status': modulo_db.status_modulo})

@app.route('/projeto/<int:pid>/modulo/<int:mid>/status', methods=['POST'])
@login_required
@permission_required('adicionar_modulo')
def atualizar_status_modulo(pid, mid):
    """Marca módulo como Concluído ou reabre"""
    modulo_db = ERPModuloDB.query.get_or_404(mid)
    novo_status = request.form.get('status', 'Planejado').strip()
    if novo_status not in ['Planejado', 'Em Progresso', 'Concluído', 'Atrasado']:
        novo_status = 'Planejado'
    modulo_db.status_modulo = novo_status
    if novo_status == 'Concluído':
        modulo_db.percentual_conclusao = 100
    db.session.commit()
    flash(f'Módulo "{modulo_db.modulo}" marcado como "{novo_status}"!', 'success')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#modulos')


@app.route('/projeto/<int:pid>/modulo/<int:mid>/excluir', methods=['POST'])
@login_required
@permission_required('adicionar_modulo')
def excluir_modulo(pid, mid):
    """Exclui um módulo do projeto"""
    modulo_db = ERPModuloDB.query.get_or_404(mid)
    nome = modulo_db.modulo
    session['undo_acao'] = {
        'tipo': 'modulo',
        'volta': url_for('detalhe_projeto', pid=pid) + '#modulos',
        'dados': {
            'projeto_id': modulo_db.projeto_id,
            'modulo': modulo_db.modulo,
            'status_modulo': modulo_db.status_modulo,
            'data_inicio_modulo': modulo_db.data_inicio_modulo.isoformat() if modulo_db.data_inicio_modulo else None,
            'data_conclusao_modulo': modulo_db.data_conclusao_modulo.isoformat() if modulo_db.data_conclusao_modulo else None,
            'percentual_conclusao': modulo_db.percentual_conclusao or 0,
        },
    }
    db.session.delete(modulo_db)
    db.session.commit()
    flash(f'Módulo "{nome}" excluído.', 'undo')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#modulos')


@app.route('/projeto/<int:pid>/editar-unidade/<int:uid>', methods=['POST'])
@login_required
@permission_required('adicionar_unidade')
def editar_unidade(pid, uid):
    """Edita uma unidade"""
    unidade_db = ERPUnidadeDB.query.get_or_404(uid)

    status = request.form.get('status', unidade_db.status_unidade)

    unidade_db.status_unidade = status
    db.session.commit()

    flash('Unidade atualizada!', 'success')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#unidades')

@app.route('/projeto/<int:pid>/atividade', methods=['POST'])
@login_required
@permission_required('adicionar_atividade')
def adicionar_atividade(pid):
    """Adiciona atividade a um projeto"""
    p_db = ERPProjetoDB.query.get_or_404(pid)

    titulo = request.form.get('titulo', '').strip()
    if not titulo:
        flash('Título da atividade é obrigatório.', 'danger')
        return redirect(url_for('detalhe_projeto', pid=pid) + '#atividades')

    data_str = request.form.get('data_reuniao', '').strip()
    try:
        data_reuniao = datetime.strptime(data_str, '%Y-%m-%d').date() if data_str else date.today()
    except ValueError:
        data_reuniao = date.today()

    resp_id_str = request.form.get('responsavel_id', '').strip()
    resp_id = int(resp_id_str) if resp_id_str.isdigit() else None

    nova_atividade = ERPAtividadeDB(
        projeto_id=pid,
        titulo=titulo,
        data_reuniao=data_reuniao,
        responsavel_id=resp_id,
        status_atividade='Aberta',
        concluida=False
    )
    db.session.add(nova_atividade)
    db.session.commit()
    _invalida_badge_atividades(resp_id)

    flash(f'Atividade "{titulo}" adicionada!', 'success')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#atividades')

@app.route('/projeto/<int:pid>/deletar-atividade/<int:aid>', methods=['POST'])
@login_required
@permission_required('adicionar_atividade')
def deletar_atividade(pid, aid):
    """Deleta uma atividade"""
    atividade_db = ERPAtividadeDB.query.get_or_404(aid)
    titulo = atividade_db.titulo

    session['undo_acao'] = {
        'tipo': 'atividade',
        'volta': url_for('detalhe_projeto', pid=pid) + '#atividades',
        'dados': {
            'projeto_id': atividade_db.projeto_id,
            'titulo': atividade_db.titulo,
            'descricao': atividade_db.descricao,
            'data_reuniao': atividade_db.data_reuniao.isoformat() if atividade_db.data_reuniao else None,
            'responsavel_nota': atividade_db.responsavel_nota,
            'status_atividade': atividade_db.status_atividade,
            'concluida': bool(atividade_db.concluida),
        },
    }
    resp_afetado = atividade_db.responsavel_id
    db.session.delete(atividade_db)
    db.session.commit()
    _invalida_badge_atividades(resp_afetado)

    flash(f'Atividade "{titulo}" deletada!', 'undo')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#atividades')

@app.route('/projeto/<int:pid>/atividade/<int:aid>/data', methods=['POST'])
@login_required
@permission_required('adicionar_atividade')
def atualizar_data_atividade(pid, aid):
    """Atualiza a data da atividade direto da linha (input inline)."""
    atividade_db = ERPAtividadeDB.query.get_or_404(aid)
    try:
        atividade_db.data_reuniao = datetime.strptime(request.form.get('data_reuniao', ''), '%Y-%m-%d').date()
        db.session.commit()
        flash('Data da atividade atualizada!', 'success')
    except ValueError:
        flash('Data inválida.', 'danger')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#atividades')

@app.route('/projeto/<int:pid>/atividade/<int:aid>/responsavel', methods=['POST'])
@login_required
@permission_required('adicionar_atividade')
def atualizar_responsavel_atividade(pid, aid):
    """Atualiza o responsável da atividade direto da linha (select inline)."""
    atividade_db = ERPAtividadeDB.query.get_or_404(aid)
    resp_anterior = atividade_db.responsavel_id
    resp_id_str = request.form.get('responsavel_id', '').strip()
    atividade_db.responsavel_id = int(resp_id_str) if resp_id_str.isdigit() else None
    db.session.commit()
    _invalida_badge_atividades(resp_anterior, atividade_db.responsavel_id)
    return redirect(url_for('detalhe_projeto', pid=pid) + '#atividades')

@app.route('/projeto/<int:pid>/atividade/<int:aid>/status', methods=['POST'])
@login_required
@permission_required('adicionar_atividade')
def atualizar_status_atividade(pid, aid):
    """Atualiza status da atividade (marcar como concluída)"""
    atividade_db = ERPAtividadeDB.query.get_or_404(aid)
    novo_status = request.form.get('status', 'Aberta').strip()

    # Validar status permitidos
    if novo_status not in ['Aberta', 'Em Progresso', 'Concluída']:
        novo_status = 'Aberta'

    atividade_db.status_atividade = novo_status
    db.session.commit()
    _invalida_badge_atividades(atividade_db.responsavel_id)

    flash(f'Atividade marcada como "{novo_status}"!', 'success')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#atividades')

@app.route('/projeto/<int:pid>/repasse', methods=['POST'])
@login_required
@permission_required('editar_projeto')
def adicionar_repasse(pid):
    """Registra um repasse entre coordenadores na linha do tempo do projeto."""
    ERPProjetoDB.query.get_or_404(pid)

    comentario = request.form.get('comentario', '').strip()
    if not comentario:
        flash('Descreva o repasse para registrá-lo.', 'danger')
        return redirect(url_for('detalhe_projeto', pid=pid) + '#repasses')

    try:
        data_repasse = datetime.strptime(request.form.get('data_repasse', ''), '%Y-%m-%d').date()
    except ValueError:
        data_repasse = date.today()

    coord_temp_str = request.form.get('coordenador_temporario_id', '').strip()
    coord_temp_id  = int(coord_temp_str) if coord_temp_str.isdigit() else None
    cobertura_ate_str = request.form.get('cobertura_ate', '').strip()
    try:
        cobertura_ate = datetime.strptime(cobertura_ate_str, '%Y-%m-%d').date() if cobertura_ate_str else None
    except ValueError:
        cobertura_ate = None

    db.session.add(ERPRepasseDB(
        projeto_id=pid,
        data_repasse=data_repasse,
        comentario=comentario,
        coordenador_temporario_id=coord_temp_id,
        cobertura_ate=cobertura_ate,
        criado_por=current_user.nome if current_user.is_authenticated else None
    ))
    db.session.commit()

    flash('Repasse registrado!', 'success')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#repasses')

@app.route('/projeto/<int:pid>/repasse/<int:rid>/editar', methods=['POST'])
@login_required
@permission_required('editar_projeto')
def editar_repasse(pid, rid):
    """Edita um registro de repasse, incluindo o coordenador temporário de cobertura."""
    repasse = ERPRepasseDB.query.get_or_404(rid)

    comentario = request.form.get('comentario', '').strip()
    if not comentario:
        flash('Descreva o repasse para salvá-lo.', 'danger')
        return redirect(url_for('detalhe_projeto', pid=pid) + '#repasses')

    try:
        data_repasse = datetime.strptime(request.form.get('data_repasse', ''), '%Y-%m-%d').date()
    except ValueError:
        data_repasse = repasse.data_repasse

    coord_temp_str = request.form.get('coordenador_temporario_id', '').strip()
    coord_temp_id  = int(coord_temp_str) if coord_temp_str.isdigit() else None
    cobertura_ate_str = request.form.get('cobertura_ate', '').strip()
    try:
        cobertura_ate = datetime.strptime(cobertura_ate_str, '%Y-%m-%d').date() if cobertura_ate_str else None
    except ValueError:
        cobertura_ate = None

    repasse.comentario = comentario
    repasse.data_repasse = data_repasse
    repasse.coordenador_temporario_id = coord_temp_id
    repasse.cobertura_ate = cobertura_ate
    db.session.commit()

    flash('Repasse atualizado!', 'success')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#repasses')

TIPOS_DESPESA_SUGERIDOS = ['Passagem aérea', 'Hospedagem', 'Alimentação', 'Transporte / Uber',
                           'Combustível', 'Locação de veículo', 'Estacionamento / Pedágio', 'Outros']


def _recalcular_despesas_projeto(pid):
    """Atualiza ERPProjetoDB.despesas_projeto com a soma dos lancamentos da aba
    Despesas (None quando nao ha lancamentos). Nao faz commit."""
    total = db.session.query(db.func.sum(ERPDespesaDB.valor)).filter_by(projeto_id=pid).scalar()
    db.session.get(ERPProjetoDB, pid).despesas_projeto = total


@app.route('/projeto/<int:pid>/despesa', methods=['POST'])
@login_required
@permission_required('editar_projeto')
def adicionar_despesa(pid):
    """Lanca uma despesa (tipo + valor) e atualiza o total do projeto."""
    ERPProjetoDB.query.get_or_404(pid)
    tipo = request.form.get('tipo', '').strip()
    try:
        valor = _parse_valor_brl(request.form.get('valor'))
    except ValueError:
        valor = None
    if not tipo or valor is None or valor <= 0:
        flash('Informe o tipo e um valor maior que zero (ex.: 350,00).', 'danger')
        return redirect(url_for('detalhe_projeto', pid=pid) + '#despesas')
    db.session.add(ERPDespesaDB(projeto_id=pid, tipo=tipo[:100], valor=valor,
                                criado_por=getattr(current_user, 'nome', None)))
    db.session.flush()
    _recalcular_despesas_projeto(pid)
    db.session.commit()
    flash(f'Despesa "{tipo}" lançada.', 'success')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#despesas')


@app.route('/projeto/<int:pid>/despesa/<int:did>/excluir', methods=['POST'])
@login_required
@permission_required('editar_projeto')
def excluir_despesa(pid, did):
    """Exclui uma despesa e atualiza o total do projeto."""
    despesa = ERPDespesaDB.query.filter_by(id=did, projeto_id=pid).first_or_404()
    db.session.delete(despesa)
    db.session.flush()
    _recalcular_despesas_projeto(pid)
    db.session.commit()
    flash('Despesa excluída.', 'warning')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#despesas')


@app.route('/projeto/<int:pid>/repasse/<int:rid>/excluir', methods=['POST'])
@login_required
@permission_required('editar_projeto')
def excluir_repasse(pid, rid):
    """Exclui um registro de repasse."""
    repasse = ERPRepasseDB.query.get_or_404(rid)
    session['undo_acao'] = {
        'tipo': 'repasse',
        'volta': url_for('detalhe_projeto', pid=pid) + '#repasses',
        'dados': {
            'projeto_id': repasse.projeto_id,
            'data_repasse': repasse.data_repasse.isoformat(),
            'comentario': repasse.comentario,
            'criado_por': repasse.criado_por,
        },
    }
    db.session.delete(repasse)
    db.session.commit()
    flash('Repasse excluído.', 'undo')
    return redirect(url_for('detalhe_projeto', pid=pid) + '#repasses')

@app.route('/desfazer', methods=['POST'])
@login_required
def desfazer_acao():
    """Recria o último registro excluído (módulo, atividade ou repasse)."""
    acao = session.pop('undo_acao', None)
    if not acao:
        flash('Nada para desfazer.', 'warning')
        return redirect(request.referrer or url_for('listar_projetos'))

    d = acao['dados']
    if acao['tipo'] == 'modulo':
        db.session.add(ERPModuloDB(
            projeto_id=d['projeto_id'],
            modulo=d['modulo'],
            status_modulo=d['status_modulo'],
            data_inicio_modulo=date.fromisoformat(d['data_inicio_modulo']) if d['data_inicio_modulo'] else None,
            data_conclusao_modulo=date.fromisoformat(d['data_conclusao_modulo']) if d['data_conclusao_modulo'] else None,
            percentual_conclusao=d['percentual_conclusao'],
        ))
    elif acao['tipo'] == 'atividade':
        db.session.add(ERPAtividadeDB(
            projeto_id=d['projeto_id'],
            titulo=d['titulo'],
            descricao=d['descricao'],
            data_reuniao=date.fromisoformat(d['data_reuniao']) if d['data_reuniao'] else date.today(),
            responsavel_nota=d['responsavel_nota'],
            status_atividade=d['status_atividade'],
            concluida=d['concluida'],
        ))
    elif acao['tipo'] == 'repasse':
        db.session.add(ERPRepasseDB(
            projeto_id=d['projeto_id'],
            data_repasse=date.fromisoformat(d['data_repasse']),
            comentario=d['comentario'],
            criado_por=d['criado_por'],
        ))
    db.session.commit()

    flash('Exclusão desfeita!', 'success')
    return redirect(acao.get('volta') or url_for('listar_projetos'))

# ─── API: saldo ───────────────────────────────────────────────────────────────

@app.route('/api/saldo/<int:cid>')
@login_required
def api_saldo(cid):
    colaboradores_raw, ferias_plan, ferias_real = carregar_tudo()
    c = next((x for x in colaboradores_raw if x.id == cid), None)
    if not c:
        return jsonify({'erro': 'não encontrado'}), 404

    # Férias já registradas deste colaborador (exceto canceladas) — para o usuário
    # VER o que existe antes de tentar registrar e não ser surpreendido por
    # bloqueios de sobreposição "invisíveis". Deduplica períodos idênticos.
    vistos = set()
    ferias_existentes = []
    for f in FeriasDB.query.filter_by(colaborador_id=cid).order_by(FeriasDB.data_inicio.asc()).all():
        if f.status == 'Cancelado':
            continue
        chave = (f.data_inicio, f.data_fim)
        if chave in vistos:
            continue
        vistos.add(chave)
        ferias_existentes.append({
            'id': f.id,
            'inicio': f.data_inicio.strftime('%d/%m/%Y'),
            'fim': f.data_fim.strftime('%d/%m/%Y'),
            'inicio_iso': f.data_inicio.strftime('%Y-%m-%d'),
            'fim_iso': f.data_fim.strftime('%Y-%m-%d'),
            'dias': f.dias,
            'status': f.status,
        })

    s_raw = saldo_colab(c, ferias_real, ferias_plan)
    if s_raw is None:
        return jsonify({'saldo': None, 'status': 'estagiario', 'colaborador': c.nome,
                        'estagiario': True, 'ferias': ferias_existentes})
    s_disp = saldo_quantizado(s_raw)
    return jsonify({'saldo': s_disp, 'saldo_raw': s_raw, 'status': status_saldo(s_raw),
                    'colaborador': c.nome, 'ferias': ferias_existentes})

@app.route('/api/busca')
@login_required
def api_busca():
    """Busca global (Ctrl+K): projetos por nome ou cliente."""
    q = request.args.get('q', '').strip()
    if len(q) < 2:
        return jsonify({'projetos': []})

    like = f'%{q}%'
    rows = ERPProjetoDB.query.filter(
        db.or_(ERPProjetoDB.nome_projeto.ilike(like),
               ERPProjetoDB.nome_cliente.ilike(like))
    ).order_by(
        ERPProjetoDB.status.in_(['Finalizado', 'Cancelado']),  # ativos primeiro
        ERPProjetoDB.nome_projeto
    ).limit(8).all()

    return jsonify({'projetos': [
        {
            'id': p.id,
            'nome': p.nome_projeto,
            'cliente': p.nome_cliente or '',
            'status': p.status,
            'pct': int(p.percentual_conclusao or 0),
        } for p in rows
    ]})

@app.route('/api/projetos')
@login_required
def api_projetos():
    """API JSON com status geral dos projetos"""
    projetos_db = ERPProjetoDB.query.all()
    projetos = [db_to_projeto(p) for p in projetos_db]

    analytics = ProjetoAnalytics(projetos)
    resumo = analytics.resumo_geral()
    criticos = analytics.projetos_criticos()

    return jsonify({
        'resumo': resumo,
        'projetos_criticos': [
            {
                'id': c['projeto'].id,
                'nome': c['projeto'].nome,
                'status': c['projeto'].status,
                'motivos': c['motivos'],
                'severidade': c['severidade']
            }
            for c in criticos
        ]
    })

# ─── Rotas: Controle de Visitas ──────────────────────────────────────────────

VISITA_REGIOES   = ['Retail BR SS', 'Retail BR NN']
VISITA_MOTIVOS   = ['STATUS REPORT', 'RELACIONAMENTO']
VISITA_STATUS    = ['PLANEJADA', 'CONCLUIDA']
VISITA_CDA       = ['PENDENTE', 'ASSINADO', 'NÃO ENVIADO', 'NÃO SE APLICA']
VISITA_CUSTO     = ['TEKNISA', 'CLIENTE', 'COMPARTILHADO']
VISITA_CONTATOS  = ['Dono', 'Diretor', 'Supervisor']

# Projeto status
PROJETO_STATUS  = ['Em andamento', 'Paralisado', 'Finalizado', 'Cancelado']
PROJETO_MODELOS = ['Tradicional', 'Rollout', 'Treinamento', 'Demanda Avulsa']


def _filtros_visitas_da_querystring():
    """Lê os filtros de visitas da querystring atual (usado pela lista e pela exportação)."""
    return {
        'status':      request.args.get('status', ''),
        'regiao':      request.args.get('regiao', ''),
        'colaborador': request.args.get('colaborador', ''),
        'motivo':      request.args.get('motivo', ''),
        'data_ini':    request.args.get('data_ini', ''),
        'data_fim':    request.args.get('data_fim', ''),
        'cda':         request.args.get('cda', ''),
        'cliente':     request.args.get('cliente', ''),
        'colab_nome':  request.args.get('colab_nome', ''),
    }


def _query_visitas_filtradas(f):
    """Monta a query de VisitaDB aplicando o dict de filtros f (ver _filtros_visitas_da_querystring)."""
    q = VisitaDB.query
    if f['status']:  q = q.filter(VisitaDB.status == f['status'])
    if f['regiao']:
        if f['regiao'] == '__vazio__':
            q = q.filter(db.or_(VisitaDB.regiao == None, VisitaDB.regiao == ''))
        else:
            q = q.filter(VisitaDB.regiao == f['regiao'])
    if f['motivo']:
        if f['motivo'] == '__vazio__':
            q = q.filter(db.or_(VisitaDB.motivo == None, VisitaDB.motivo == ''))
        else:
            q = q.filter(VisitaDB.motivo == f['motivo'])
    if f['cda']:
        if f['cda'] == '__vazio__':
            q = q.filter(db.or_(VisitaDB.cda == None, VisitaDB.cda == ''))
        else:
            q = q.filter(VisitaDB.cda == f['cda'])
    if f['cliente']:
        q = q.filter(VisitaDB.cliente.ilike(f"%{f['cliente']}%"))
    if f['colaborador']:
        try:
            q = q.filter(VisitaDB.colaborador_id == int(f['colaborador']))
        except ValueError:
            pass
    elif f['colab_nome']:
        if f['colab_nome'] == '__vazio__':
            q = q.filter(VisitaDB.colaborador_id == None,
                         db.or_(VisitaDB.colaborador_nome == None, VisitaDB.colaborador_nome == ''))
        else:
            q = q.filter(VisitaDB.colaborador_nome == f['colab_nome'])
    if f['data_ini']:
        try:
            q = q.filter(VisitaDB.data_visita >= datetime.strptime(f['data_ini'], '%Y-%m-%d').date())
        except ValueError:
            pass
    if f['data_fim']:
        try:
            q = q.filter(VisitaDB.data_visita <= datetime.strptime(f['data_fim'], '%Y-%m-%d').date())
        except ValueError:
            pass
    return q


@app.route('/visitas')
@login_required
@permission_required('ver_visitas')
def listar_visitas():
    f = _filtros_visitas_da_querystring()
    f_status, f_regiao, f_colab, f_motivo = f['status'], f['regiao'], f['colaborador'], f['motivo']
    f_ini, f_fim, f_cda, f_cliente, f_colab_nome = f['data_ini'], f['data_fim'], f['cda'], f['cliente'], f['colab_nome']

    visitas = _query_visitas_filtradas(f).order_by(VisitaDB.data_visita.desc()).all()

    # Resumo para cards — agregação no banco (evita carregar a tabela inteira)
    contagens = dict(db.session.query(VisitaDB.status, db.func.count(VisitaDB.id))
                     .group_by(VisitaDB.status).all())
    resumo = {
        'total':      sum(contagens.values()),
        'planejadas': contagens.get('PLANEJADA', 0),
        'concluidas': contagens.get('CONCLUIDA', 0),
        'canceladas': contagens.get('CANCELADA', 0),
    }

    colaboradores = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()

    view = request.args.get('view', 'tabela')

    return render_template('visitas/lista_visitas.html',
                           visitas=visitas, resumo=resumo,
                           colaboradores=colaboradores,
                           regioes=VISITA_REGIOES, motivos=VISITA_MOTIVOS,
                           f_status=f_status, f_regiao=f_regiao,
                           f_colab=f_colab, f_motivo=f_motivo,
                           f_ini=f_ini, f_fim=f_fim, view=view,
                           f_cda=f_cda, f_cliente=f_cliente, f_colab_nome=f_colab_nome)


@app.route('/visitas/exportar-excel')
@login_required
@permission_required('ver_visitas')
def exportar_visitas_excel():
    """Exporta para Excel as visitas do período/filtro atual, agrupadas por
    colaborador (com subtotal) e total geral: colaborador, cliente, data e status."""
    import unicodedata
    f = _filtros_visitas_da_querystring()
    visitas = _query_visitas_filtradas(f).order_by(VisitaDB.data_visita.asc()).all()

    # Agrupar por colaborador, normalizando nome (sem acento/maiúsculas) para juntar
    # grafias diferentes da mesma pessoa (ex.: "ANTONIO NETO" e "Antonio Neto")
    def _normaliza(s):
        s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode('ascii')
        return s.strip().upper()

    por_colaborador  = {}
    nome_exibicao    = {}
    for v in visitas:
        raw = v.colaborador_nome or (v.colaborador.nome if v.colaborador else 'Não informado')
        chave = _normaliza(raw)
        por_colaborador.setdefault(chave, []).append(v)
        # Prioriza o nome cadastrado do colaborador vinculado; senão, usa o texto livre em title case
        if v.colaborador_id and v.colaborador:
            nome_exibicao[chave] = v.colaborador.nome
        elif chave not in nome_exibicao:
            nome_exibicao[chave] = raw.title() if raw.isupper() else raw

    wb = Workbook()
    ws = wb.active
    ws.title = 'Visitas'

    header_fill = PatternFill(start_color='1a237e', end_color='1a237e', fill_type='solid')
    header_font = Font(bold=True, color='FFFFFF', size=11)
    subtot_fill = PatternFill(start_color='D9EAD3', end_color='D9EAD3', fill_type='solid')
    subtot_font = Font(bold=True, size=10, color='1c4a1c')
    total_fill  = PatternFill(start_color='1a237e', end_color='1a237e', fill_type='solid')
    total_font  = Font(bold=True, size=11, color='FFFFFF')
    data_font   = Font(size=10)
    border = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thin'),  bottom=Side(style='thin')
    )
    center = Alignment(horizontal='center', vertical='center')

    periodo_titulo = 'Controle de Visitas'
    if f['data_ini'] or f['data_fim']:
        periodo_titulo += f"  |  Período: {f['data_ini'] or '...'} a {f['data_fim'] or '...'}"

    ws.merge_cells('A1:D1')
    titulo_cell = ws['A1']
    titulo_cell.value     = periodo_titulo
    titulo_cell.font      = Font(bold=True, size=12, color='1a237e')
    titulo_cell.alignment = center

    headers = ['Colaborador', 'Cliente', 'Data', 'Status']
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=2, column=col_num)
        cell.value     = header
        cell.fill      = header_fill
        cell.font      = header_font
        cell.border    = border
        cell.alignment = center

    row = 3
    for chave in sorted(por_colaborador.keys(), key=lambda k: nome_exibicao[k]):
        nome_colab = nome_exibicao[chave]
        registros  = por_colaborador[chave]
        primeiro   = True

        for v in registros:
            ws.cell(row=row, column=1).value = nome_colab if primeiro else ''
            ws.cell(row=row, column=2).value = v.cliente
            ws.cell(row=row, column=3).value = v.data_visita.strftime('%d/%m/%Y') if v.data_visita else ''
            ws.cell(row=row, column=4).value = v.status.title() if v.status else ''
            for col in range(1, 5):
                ws.cell(row=row, column=col).font   = data_font
                ws.cell(row=row, column=col).border = border
            primeiro = False
            row += 1

        # Subtotal por colaborador
        ws.cell(row=row, column=1).value = f'Total — {nome_colab}'
        ws.cell(row=row, column=2).value = f'{len(registros)} visita(s)'
        for col in range(1, 5):
            ws.cell(row=row, column=col).fill   = subtot_fill
            ws.cell(row=row, column=col).font   = subtot_font
            ws.cell(row=row, column=col).border = border
        row += 2  # linha em branco entre colaboradores

    # Total geral
    ws.merge_cells(f'A{row}:C{row}')
    ws.cell(row=row, column=1).value = 'TOTAL GERAL DE VISITAS'
    ws.cell(row=row, column=4).value = len(visitas)
    for col in range(1, 5):
        ws.cell(row=row, column=col).fill      = total_fill
        ws.cell(row=row, column=col).font      = total_font
        ws.cell(row=row, column=col).border    = border
        ws.cell(row=row, column=col).alignment = center

    ws.column_dimensions['A'].width = 28
    ws.column_dimensions['B'].width = 30
    ws.column_dimensions['C'].width = 14
    ws.column_dimensions['D'].width = 16
    ws.row_dimensions[1].height = 22

    output = BytesIO()
    wb.save(output)
    output.seek(0)

    nome_arquivo = 'Visitas'
    if f['data_ini'] or f['data_fim']:
        nome_arquivo += f"_{f['data_ini'] or ''}_a_{f['data_fim'] or ''}"
    else:
        nome_arquivo += f"_{date.today().strftime('%Y%m%d')}"

    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'{nome_arquivo}.xlsx'
    )


@app.route('/visita/<int:vid>/status', methods=['POST'])
@login_required
@permission_required('editar_visita')
def status_visita(vid):
    """Atualiza o status da visita (usado pelo kanban e botões rápidos)."""
    v = VisitaDB.query.get_or_404(vid)
    novo = request.form.get('status', '').strip().upper()
    if novo in ('PLANEJADA', 'CONCLUIDA', 'CANCELADA'):
        v.status = novo
        db.session.commit()
        if request.headers.get('X-Requested-With') == 'fetch':
            return jsonify({'ok': True, 'status': novo})
        flash(f'Visita a "{v.cliente}" marcada como {novo.title()}.', 'success')
    return redirect(request.referrer or url_for('listar_visitas'))


@app.route('/nova-visita', methods=['GET', 'POST'])
@login_required
@permission_required('criar_visita')
def nova_visita():
    colaboradores = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()
    # Projetos para autocomplete no campo cliente
    projetos_nomes = [p.nome_projeto for p in
                      ERPProjetoDB.query.order_by(ERPProjetoDB.nome_projeto).all()]
    # Pré-selecionar colaborador do usuário logado
    colab_id_logado = current_user.colaborador_id if current_user.colaborador_id else ''

    if request.method == 'POST':
        cliente      = request.form.get('cliente', '').strip()
        regiao       = request.form.get('regiao', '').strip()
        data_str     = request.form.get('data_visita', '')
        colaborador_id = request.form.get('colaborador_id') or None
        if colaborador_id:
            colaborador_id = int(colaborador_id)
            colab = ColaboradorDB.query.get(colaborador_id)
            colaborador_nome = colab.nome if colab else ''
        else:
            colaborador_nome = request.form.get('colaborador_nome', '').strip()

        status      = request.form.get('status', 'PLANEJADA')
        motivo      = request.form.get('motivo', '').strip()
        contato     = request.form.get('contato', '').strip()
        cda         = request.form.get('cda', '').strip()
        custo       = request.form.get('custo', '').strip()
        endereco    = request.form.get('endereco', '').strip()
        observacoes = request.form.get('observacoes', '').strip()

        if not cliente:
            flash('Nome do cliente é obrigatório.', 'danger')
            return render_template('visitas/nova_visita.html',
                                   colaboradores=colaboradores, regioes=VISITA_REGIOES,
                                   motivos=VISITA_MOTIVOS, status_opts=VISITA_STATUS,
                                   cda_opts=VISITA_CDA, custo_opts=VISITA_CUSTO,
                                   contato_opts=VISITA_CONTATOS,
                                   projetos_nomes=projetos_nomes,
                                   colab_id_logado=colab_id_logado)
        try:
            data_visita = datetime.strptime(data_str, '%Y-%m-%d').date()
        except ValueError:
            flash('Data da visita inválida.', 'danger')
            return render_template('visitas/nova_visita.html',
                                   colaboradores=colaboradores, regioes=VISITA_REGIOES,
                                   motivos=VISITA_MOTIVOS, status_opts=VISITA_STATUS,
                                   cda_opts=VISITA_CDA, custo_opts=VISITA_CUSTO,
                                   contato_opts=VISITA_CONTATOS,
                                   projetos_nomes=projetos_nomes,
                                   colab_id_logado=colab_id_logado)

        v = VisitaDB(
            regiao=regiao, colaborador_id=colaborador_id,
            colaborador_nome=colaborador_nome, status=status,
            cliente=cliente, data_visita=data_visita,
            motivo=motivo, contato=contato, cda=cda, custo=custo,
            endereco=endereco, observacoes=observacoes,
        )
        db.session.add(v)
        db.session.commit()
        flash(f'Visita a "{cliente}" registrada com sucesso!', 'success')
        return redirect(url_for('listar_visitas'))

    return render_template('visitas/nova_visita.html',
                           colaboradores=colaboradores, regioes=VISITA_REGIOES,
                           motivos=VISITA_MOTIVOS, status_opts=VISITA_STATUS,
                           cda_opts=VISITA_CDA, custo_opts=VISITA_CUSTO,
                           contato_opts=VISITA_CONTATOS, visita=None,
                           projetos_nomes=projetos_nomes,
                           colab_id_logado=colab_id_logado)


@app.route('/editar-visita/<int:vid>', methods=['GET', 'POST'])
@login_required
@permission_required('editar_visita')
def editar_visita(vid):
    v = VisitaDB.query.get_or_404(vid)
    colaboradores = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()
    projetos_nomes = [p.nome_projeto for p in
                      ERPProjetoDB.query.order_by(ERPProjetoDB.nome_projeto).all()]

    if request.method == 'POST':
        v.cliente    = request.form.get('cliente', '').strip()
        v.regiao     = request.form.get('regiao', '').strip()
        data_str     = request.form.get('data_visita', '')
        colab_id     = request.form.get('colaborador_id') or None
        if colab_id:
            v.colaborador_id   = int(colab_id)
            colab = ColaboradorDB.query.get(v.colaborador_id)
            v.colaborador_nome = colab.nome if colab else ''
        else:
            v.colaborador_id   = None
            v.colaborador_nome = request.form.get('colaborador_nome', '').strip()

        v.status      = request.form.get('status', 'PLANEJADA')
        v.motivo      = request.form.get('motivo', '').strip()
        v.contato     = request.form.get('contato', '').strip()
        v.cda         = request.form.get('cda', '').strip()
        v.custo       = request.form.get('custo', '').strip()
        v.endereco    = request.form.get('endereco', '').strip()
        v.observacoes = request.form.get('observacoes', '').strip()
        try:
            v.data_visita = datetime.strptime(data_str, '%Y-%m-%d').date()
        except ValueError:
            flash('Data inválida.', 'danger')
            return redirect(url_for('editar_visita', vid=vid))

        db.session.commit()
        flash(f'Visita atualizada!', 'success')
        return redirect(url_for('listar_visitas'))

    return render_template('visitas/nova_visita.html',
                           visita=v, colaboradores=colaboradores,
                           regioes=VISITA_REGIOES, motivos=VISITA_MOTIVOS,
                           status_opts=VISITA_STATUS, cda_opts=VISITA_CDA,
                           custo_opts=VISITA_CUSTO, contato_opts=VISITA_CONTATOS,
                           projetos_nomes=projetos_nomes)


@app.route('/excluir-visita/<int:vid>', methods=['POST'])
@login_required
@permission_required('editar_visita')
def excluir_visita(vid):
    v = VisitaDB.query.get_or_404(vid)
    cliente = v.cliente
    db.session.delete(v)
    db.session.commit()
    flash(f'Visita a "{cliente}" excluída.', 'warning')
    return redirect(url_for('listar_visitas'))


@app.route('/visitas/dashboard')
@login_required
@permission_required('ver_visitas')
def dashboard_visitas():
    """Dashboard analítico de visitas com gráficos por colaborador, região, período e motivo."""
    from collections import defaultdict, Counter
    import calendar as cal_mod

    todas = VisitaDB.query.order_by(VisitaDB.data_visita).all()

    # ── Filtro de período (ano) ──────────────────────────────────
    anos_disponiveis = sorted({v.data_visita.year for v in todas}, reverse=True)
    ano_sel = int(request.args.get('ano', datetime.now().year))
    regiao_sel = request.args.get('regiao', '')

    visitas = [v for v in todas if v.data_visita.year == ano_sel]
    if regiao_sel:
        visitas = [v for v in visitas if v.regiao == regiao_sel]

    total   = len(visitas)
    concluidas = sum(1 for v in visitas if v.status == 'CONCLUIDA')
    planejadas = sum(1 for v in visitas if v.status == 'PLANEJADA')
    taxa = round(concluidas / total * 100) if total else 0

    # ── Por colaborador ──────────────────────────────────────────
    colab_count = defaultdict(lambda: {'total': 0, 'concluidas': 0, 'planejadas': 0, 'id': None})
    for v in visitas:
        nome = v.colaborador_nome or (v.colaborador.nome if v.colaborador else 'Não informado')
        colab_count[nome]['total'] += 1
        colab_count[nome]['concluidas' if v.status == 'CONCLUIDA' else 'planejadas'] += 1
        if colab_count[nome]['id'] is None and v.colaborador_id:
            colab_count[nome]['id'] = v.colaborador_id
    colab_sorted = sorted(colab_count.items(), key=lambda x: x[1]['total'], reverse=True)
    chart_colab = {
        'labels': [c[0] for c in colab_sorted],
        'concluidas': [c[1]['concluidas'] for c in colab_sorted],
        'planejadas':  [c[1]['planejadas']  for c in colab_sorted],
        'ids':    [c[1]['id'] for c in colab_sorted],
        'nomes':  [c[0] for c in colab_sorted],
    }

    # ── Por mês ──────────────────────────────────────────────────
    meses_pt = ['Jan','Fev','Mar','Abr','Mai','Jun','Jul','Ago','Set','Out','Nov','Dez']
    mes_data  = defaultdict(lambda: {'concluidas': 0, 'planejadas': 0})
    for v in visitas:
        m = v.data_visita.month - 1
        mes_data[m]['concluidas' if v.status == 'CONCLUIDA' else 'planejadas'] += 1
    chart_mes = {
        'labels': meses_pt,
        'concluidas': [mes_data[i]['concluidas'] for i in range(12)],
        'planejadas':  [mes_data[i]['planejadas']  for i in range(12)],
    }

    # ── Por motivo ────────────────────────────────────────────────
    motivo_count = Counter(v.motivo or 'Não informado' for v in visitas)
    chart_motivo = {
        'labels': list(motivo_count.keys()),
        'data':   list(motivo_count.values()),  # 'data' evita conflito com dict.values()
    }

    # ── Por região ────────────────────────────────────────────────
    regiao_count = Counter(v.regiao or 'Não informada' for v in visitas)
    chart_regiao = {
        'labels': list(regiao_count.keys()),
        'data':   list(regiao_count.values()),
    }

    # ── Por CDA ──────────────────────────────────────────────────
    cda_count = Counter(v.cda or 'Não informado' for v in visitas)
    chart_cda = {
        'labels': list(cda_count.keys()),
        'data':   list(cda_count.values()),
    }

    # ── Por contato (Dono / Diretor / Supervisor) ────────────────
    contato_count = Counter(v.contato or 'Não informado' for v in visitas)
    # Ordem fixa: Dono, Diretor, Supervisor + outros
    ordem_contato = ['Dono', 'Diretor', 'Supervisor']
    contato_labels = ordem_contato + [k for k in contato_count if k not in ordem_contato]
    chart_contato = {
        'labels': contato_labels,
        'data':   [contato_count.get(k, 0) for k in contato_labels],
    }

    # ── Lista de clientes por tipo de contato ────────────────────
    from collections import defaultdict
    clientes_por_contato = defaultdict(list)
    for v in visitas:
        tipo = v.contato or 'Não informado'
        clientes_por_contato[tipo].append({
            'cliente':    v.cliente,
            'colab':      v.colaborador_nome or (v.colaborador.nome if v.colaborador else '—'),
            'data':       v.data_visita.strftime('%d/%m/%Y'),
            'status':     v.status,
            'id':         v.id,
        })
    # Ordenar cada lista por data desc
    for tipo in clientes_por_contato:
        clientes_por_contato[tipo].sort(key=lambda x: x['data'], reverse=True)

    # ── Top 10 clientes ──────────────────────────────────────────
    cliente_count = Counter(v.cliente for v in visitas)
    top_clientes  = cliente_count.most_common(10)

    # ── Evolução mensal acumulada ─────────────────────────────────
    acum_total = 0
    chart_evolucao = {'labels': meses_pt, 'data': []}
    for i in range(12):
        acum_total += mes_data[i]['concluidas'] + mes_data[i]['planejadas']
        chart_evolucao['data'].append(acum_total)

    return render_template('visitas/dashboard_visitas.html',
        total=total, concluidas=concluidas, planejadas=planejadas, taxa=taxa,
        chart_colab=chart_colab, chart_mes=chart_mes, chart_motivo=chart_motivo,
        chart_regiao=chart_regiao, chart_cda=chart_cda, chart_evolucao=chart_evolucao,
        chart_contato=chart_contato,
        clientes_por_contato=clientes_por_contato,
        top_clientes=top_clientes,
        anos=anos_disponiveis, ano_sel=ano_sel,
        regioes=VISITA_REGIOES, regiao_sel=regiao_sel,
    )


@app.route('/ferias-consolidado')
@login_required
@permission_required('ver_timeline')
def ferias_consolidado():
    """Dashboard consolidado de férias: saldos, aprovações pendentes, próximas saídas."""
    colaboradores_raw, ferias_plan, ferias_real = carregar_tudo()
    colaboradores = sort_colaboradores(colaboradores_raw)
    hoje          = datetime.now().date()

    # Filtros
    f_cargo = request.args.get('cargo', '')
    f_uf    = request.args.get('uf', '')

    def _cargo(c): return parse_cargo_uf(c.time)[0] if c.time else ''
    def _uf(c):    return parse_cargo_uf(c.time)[1] if c.time else ''

    colabs_filtrados = [c for c in colaboradores
                        if (not f_cargo or _cargo(c) == f_cargo)
                        and (not f_uf or _uf(c) == f_uf)]

    # Mapa rápido de férias por colaborador
    from collections import defaultdict as _dd
    ferias_por_colab = _dd(list)
    for f in ferias_real + ferias_plan:
        ferias_por_colab[f.colaborador_id].append(f)

    # Saldos e status por colaborador
    registros = []
    for c in colabs_filtrados:
        freal = [f for f in ferias_real if f.colaborador_id == c.id]
        fplan = [f for f in ferias_plan if f.colaborador_id == c.id]
        saldo = saldo_colab(c, freal, fplan)

        # Próximas férias planejadas (normaliza datetime→date para comparação)
        def _as_date(v):
            if v is None: return None
            return v.date() if hasattr(v, 'date') else v

        proximas = sorted([f for f in fplan
                           if f.data_inicio and _as_date(f.data_inicio) >= hoje],
                          key=lambda f: _as_date(f.data_inicio))
        proxima  = proximas[0] if proximas else None

        # Férias em curso
        em_curso = next((f for f in fplan
                         if f.data_inicio and f.data_fim
                         and _as_date(f.data_inicio) <= hoje <= _as_date(f.data_fim)), None)

        # Dias usados no ano corrente
        ano_atual = hoje.year
        dias_usados = sum(f.dias for f in freal
                          if f.data_inicio and _as_date(f.data_inicio).year == ano_atual)

        saldo_num    = saldo if isinstance(saldo, (int, float)) else 0
        status_saldo = ('critico' if saldo_num < 0 else
                        'alerta'  if saldo_num < 10 else
                        'ok')

        registros.append({
            'colab':          c,
            'cargo':          _cargo(c),
            'uf':             _uf(c),
            'saldo':          saldo_num,
            'status_saldo':   status_saldo,
            'proxima':        proxima,
            'em_curso':       em_curso,
            'dias_usados_ano': dias_usados,
            'pendentes':      sum(1 for f in fplan if getattr(f, 'status', '') == 'Pendente'),
        })

    # Totais para KPIs
    total_colab      = len(colabs_filtrados)
    em_ferias_hoje   = sum(1 for r in registros if r['em_curso'])
    saldo_critico    = sum(1 for r in registros if r['status_saldo'] == 'critico')
    saldo_alerta     = sum(1 for r in registros if r['status_saldo'] == 'alerta')
    pendentes_total  = sum(r['pendentes'] for r in registros)
    proximos_30      = sum(1 for r in registros
                           if r['proxima'] and r['proxima'].data_inicio and
                           (_as_date(r['proxima'].data_inicio) - hoje).days <= 30)

    # Ordenar: críticos primeiro, depois alerta, depois OK
    ordem = {'critico': 0, 'alerta': 1, 'ok': 2}
    registros.sort(key=lambda r: (ordem[r['status_saldo']], r['colab'].nome))

    # Opções de filtro
    cargos_opts = sorted({_cargo(c) for c in colaboradores if _cargo(c)})
    ufs_opts    = sorted({_uf(c) for c in colaboradores if _uf(c)})

    return render_template('ferias/consolidado.html',
        registros=registros, hoje=hoje,
        total_colab=total_colab, em_ferias_hoje=em_ferias_hoje,
        saldo_critico=saldo_critico, saldo_alerta=saldo_alerta,
        pendentes_total=pendentes_total, proximos_30=proximos_30,
        f_cargo=f_cargo, f_uf=f_uf,
        cargos_opts=cargos_opts, ufs_opts=ufs_opts,
    )


# ─── Assistente de IA ────────────────────────────────────────────────────────

def _build_ai_context() -> str:
    """Monta contexto de dados do sistema para o assistente IA.
    Exclui comissionamentos conforme requisito do usuário."""
    from collections import Counter
    hoje = datetime.now().date()

    # ── Colaboradores ──────────────────────────────────────────────
    colabs_db = ColaboradorDB.query.filter_by(ativo=True).order_by(ColaboradorDB.nome).all()
    colabs_txt = "\n".join(
        f"  - {c.nome} | cargo:{c.cargo or '-'} | uf:{c.uf or '-'} | regime:{c.regime_trabalho or '-'}"
        for c in colabs_db
    )

    # ── Férias (planejadas e realizadas recentes) ──────────────────
    ferias_db = FeriasDB.query.filter(
        FeriasDB.status != 'Cancelado'
    ).order_by(FeriasDB.data_inicio.desc()).limit(300).all()
    colab_id_nome = {c.id: c.nome for c in colabs_db}
    ferias_txt = "\n".join(
        f"  - {colab_id_nome.get(f.colaborador_id,'?')} | {f.data_inicio} → {f.data_fim} | {f.dias}d | status:{f.status}"
        for f in ferias_db
    )

    # ── Saldos de férias ───────────────────────────────────────────
    ferias_real = [db_to_ferias(f) for f in FeriasDB.query.filter_by(status='Realizado').all()]
    ferias_plan = [db_to_ferias(f) for f in FeriasDB.query.filter(FeriasDB.status != 'Realizado', FeriasDB.status != 'Cancelado').all()]
    saldos_txt_parts = []
    for c in colabs_db:
        freal = [f for f in ferias_real if f.colaborador_id == c.id]
        fplan = [f for f in ferias_plan if f.colaborador_id == c.id]
        saldo = saldo_colab(c, freal, fplan)
        saldos_txt_parts.append(f"  - {c.nome}: saldo={saldo}d")
    saldos_txt = "\n".join(saldos_txt_parts)

    # ── Projetos ───────────────────────────────────────────────────
    projetos_db = ERPProjetoDB.query.order_by(ERPProjetoDB.criado_em.desc()).all()
    resp_map = {c.id: c.nome for c in ColaboradorDB.query.all()}
    projetos_txt = "\n".join(
        f"  - [{p.status}] {p.nome_projeto} | resp:{resp_map.get(p.responsavel_id,'-')} | aceite:{p.data_aceite} | conclusao:{p.data_conclusao} | "
        f"valor:R${p.valor_mensalidades or 0:,.0f}/mês | ponto_atencao:{p.ponto_atencao}"
        for p in projetos_db
    )

    # ── Visitas ────────────────────────────────────────────────────
    visitas_db = VisitaDB.query.order_by(VisitaDB.data_visita.desc()).limit(300).all()
    visitas_txt = "\n".join(
        f"  - {v.data_visita} | {v.cliente} | colab:{v.colaborador_nome or '-'} | "
        f"regiao:{v.regiao or '-'} | motivo:{v.motivo or '-'} | status:{v.status} | cda:{v.cda or '-'}"
        for v in visitas_db
    )

    # ── Resumos rápidos ────────────────────────────────────────────
    v_concluidas = sum(1 for v in visitas_db if v.status == 'CONCLUIDA')
    v_regioes    = Counter(v.regiao or 'N/A' for v in visitas_db)
    v_colabs     = Counter(v.colaborador_nome or '-' for v in visitas_db)
    proj_status  = Counter(p.status for p in projetos_db)

    return f"""Você é o assistente de análise de dados do sistema **Controle Implantação Retail BR** da Teknisa.
Você tem acesso COMPLETO e ATUALIZADO aos dados abaixo (exceto comissionamentos).
Responda SEMPRE em português do Brasil, de forma clara, objetiva e profissional.
Forneça comparativos, rankings, percentuais e insights quando solicitado.
Use markdown leve (negrito, listas) para organizar a resposta.
Data de hoje: {hoje.strftime('%d/%m/%Y')}

━━━ COLABORADORES ATIVOS ({len(colabs_db)}) ━━━
{colabs_txt}

━━━ SALDOS DE FÉRIAS ━━━
{saldos_txt}

━━━ HISTÓRICO DE FÉRIAS (últimas 300) ━━━
{ferias_txt}

━━━ PROJETOS ({len(projetos_db)} total | {proj_status}) ━━━
{projetos_txt}

━━━ VISITAS (últimas 300 | {v_concluidas}/{len(visitas_db)} concluídas) ━━━
Distribuição por região: {dict(v_regioes)}
Distribuição por colaborador: {dict(v_colabs)}
{visitas_txt}
"""


@app.route('/ai/chat', methods=['POST'])
@login_required
def ai_chat():
    """Endpoint do assistente IA — acessa dados do sistema exceto comissionamentos."""
    try:
        import anthropic as _anthropic
    except ImportError:
        return jsonify({'error': 'Módulo anthropic não instalado no servidor.'}), 503

    # Lê chave: primeiro do banco (configurada pelo gestor), depois variável de ambiente
    api_key = AppConfig.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_API_KEY', '')
    if not api_key:
        return jsonify({'error': 'Assistente IA não configurado. Acesse Admin → Configurações para inserir a chave da API.'}), 503

    payload = request.json or {}
    user_msg  = (payload.get('message') or '').strip()
    history   = payload.get('history', [])  # [{role, content}, ...]

    if not user_msg:
        return jsonify({'error': 'Mensagem vazia'}), 400

    # Monta contexto e histórico
    system_ctx = _build_ai_context()

    messages = []
    for h in history[-12:]:   # últimas 6 trocas
        role = h.get('role', 'user')
        if role in ('user', 'assistant'):
            messages.append({'role': role, 'content': h.get('content', '')})
    messages.append({'role': 'user', 'content': user_msg})

    try:
        client   = _anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model      = 'claude-haiku-4-5-20251001',
            max_tokens = 1500,
            system     = system_ctx,
            messages   = messages,
        )
        reply = response.content[0].text
        return jsonify({'response': reply})
    except Exception as e:
        return jsonify({'error': f'Erro na API: {str(e)}'}), 500


# ─── Inicialização do Banco (Vercel) ───────────────────────────────────────────

@app.route('/init', methods=['GET'])
def init_database():
    """
    Endpoint para inicializar o banco de dados no Vercel.
    Acesse https://seu-app.vercel.app/init uma única vez para criar as tabelas.
    """
    try:
        with app.app_context():
            # Criar todas as tabelas (novas + existentes sem alteração)
            db.create_all()

            # Migração de colunas novas em tabelas existentes
            for stmt in [
                'ALTER TABLE erp_projetos ADD COLUMN ponto_atencao BOOLEAN DEFAULT FALSE',
                'ALTER TABLE erp_atividades_projeto ADD COLUMN responsavel_id INTEGER REFERENCES users(id)',
            ]:
                try:
                    db.session.execute(db.text(stmt))
                    db.session.commit()
                except Exception:
                    db.session.rollback()  # coluna já existe → ignorar

            # Verificar se usuário admin existe
            admin = User.query.filter_by(username='admin').first()

            if not admin:
                # Criar usuário admin
                admin = User(
                    username=os.environ.get('ADMIN_USER', 'admin'),
                    nome='Administrador',
                    perfil='gestor',
                    ativo=True
                )
                admin.set_senha(os.environ.get('ADMIN_PASSWORD', 'admin123'))
                db.session.add(admin)
                db.session.commit()

                return jsonify({
                    'status': 'success',
                    'message': '✅ Banco de dados inicializado com sucesso!',
                    'credentials': {
                        'username': 'admin',
                        'password': 'admin123'
                    }
                }), 200
            else:
                return jsonify({
                    'status': 'info',
                    'message': '✅ Banco de dados já estava inicializado!'
                }), 200

    except Exception as e:
        # Se falhar com Supabase, tentar com SQLite como fallback
        try:
            print(f"⚠️ Supabase falhou, usando SQLite como fallback: {str(e)}", file=sys.stderr)

            # Mudar para SQLite
            app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{os.path.join(DATA_DIR, "ferias_data.db")}'

            with app.app_context():
                # Criar todas as tabelas no SQLite
                db.create_all()

                # Criar usuário admin se não existir
                admin = User.query.filter_by(username='admin').first()
                if not admin:
                    admin = User(
                        username='admin',
                        nome='Administrador',
                        perfil='gestor',
                        ativo=True
                    )
                    admin.set_senha('admin123')
                    db.session.add(admin)
                    db.session.commit()

                return jsonify({
                    'status': 'success_sqlite',
                    'message': '✅ Banco inicializado com SQLite (fallback)!',
                    'warning': 'Usando SQLite localmente. Para usar Supabase, configure DATABASE_URL.',
                    'credentials': {
                        'username': 'admin',
                        'password': 'admin123'
                    }
                }), 200
        except Exception as fallback_error:
            return jsonify({
                'status': 'error',
                'message': f'❌ Erro: {str(fallback_error)}',
                'original_error': str(e)
            }), 500

# ─── Migração de Dados (Local → Vercel) ────────────────────────────────────────

@app.route('/migrate-data', methods=['POST'])
def migrate_data():
    """
    Endpoint para receber dados do banco local e inserir no banco online.
    Usado pelo script migrate_local_to_vercel.py
    """
    try:
        data = request.get_json()

        if not data:
            return jsonify({'status': 'error', 'message': 'Nenhum dado fornecido'}), 400

        summary = {}

        with app.app_context():
            # Limpar tabelas existentes antes de migrar (evita duplicatas)
            db.session.execute(db.text('DELETE FROM comissionamentos'))
            db.session.execute(db.text('DELETE FROM erp_atividades_projeto'))
            db.session.execute(db.text('DELETE FROM erp_unidades_projeto'))
            db.session.execute(db.text('DELETE FROM erp_modulos_projeto'))
            db.session.execute(db.text('DELETE FROM erp_projetos'))
            db.session.execute(db.text('DELETE FROM ferias'))
            db.session.execute(db.text('DELETE FROM users'))
            db.session.execute(db.text('DELETE FROM colaboradores'))
            db.session.commit()

            # Migrar colaboradores
            if 'colaboradores' in data:
                for row in data['colaboradores']:
                    colab = ColaboradorDB(
                        id=row.get('id'),
                        nome=row.get('nome'),
                        data_admissao=row.get('data_admissao'),
                        time=row.get('time', ''),
                        cidade=row.get('cidade', ''),
                        ativo=bool(row.get('ativo', True))
                    )
                    db.session.merge(colab)
                db.session.commit()
                summary['colaboradores'] = len(data['colaboradores'])

            # Migrar usuários
            if 'users' in data:
                for row in data['users']:
                    user = User(
                        id=row.get('id'),
                        username=row.get('username'),
                        nome=row.get('nome'),
                        senha_hash=row.get('senha_hash'),
                        perfil=row.get('perfil', 'colaborador'),
                        colaborador_id=row.get('colaborador_id'),
                        ativo=bool(row.get('ativo', True))
                    )
                    db.session.merge(user)
                db.session.commit()
                summary['users'] = len(data['users'])

            # Migrar férias
            if 'ferias' in data:
                for row in data['ferias']:
                    feria = FeriasDB(
                        id=row.get('id'),
                        colaborador_id=row.get('colaborador_id'),
                        data_inicio=row.get('data_inicio'),
                        data_fim=row.get('data_fim'),
                        dias=row.get('dias'),
                        status=row.get('status', 'Planejado'),
                        conflito_detectado=bool(row.get('conflito_detectado', False)),
                        conflito_aprovado=bool(row.get('conflito_aprovado', False))
                    )
                    db.session.merge(feria)
                db.session.commit()
                summary['ferias'] = len(data['ferias'])

            # Migrar projetos ERP
            if 'erp_projetos' in data:
                for row in data['erp_projetos']:
                    proj = ERPProjetoDB(
                        id=row.get('id'),
                        nome_projeto=row.get('nome_projeto'),
                        data_aceite=row.get('data_aceite'),
                        data_conclusao=row.get('data_conclusao'),
                        status=row.get('status', 'Em andamento'),
                        responsavel_id=row.get('responsavel_id'),
                        valor_mensalidades=row.get('valor_mensalidades', 0),
                        descricao=row.get('descricao', ''),
                        percentual_conclusao=row.get('percentual_conclusao', 0),
                        numero_unidades=row.get('numero_unidades', 1),
                        potencial_cliente=row.get('potencial_cliente', 'Medium'),
                        tipo_projeto=row.get('tipo_projeto', 'Novo'),
                        criado_em=row.get('criado_em'),
                        atualizado_em=row.get('atualizado_em')
                    )
                    db.session.merge(proj)
                db.session.commit()
                summary['erp_projetos'] = len(data['erp_projetos'])

            # Migrar módulos
            if 'erp_modulos' in data:
                for row in data['erp_modulos']:
                    mod = ERPModuloDB(
                        id=row.get('id'),
                        projeto_id=row.get('projeto_id'),
                        modulo=row.get('modulo'),
                        status_modulo=row.get('status_modulo', 'Planejado'),
                        data_inicio_modulo=row.get('data_inicio_modulo'),
                        data_conclusao_modulo=row.get('data_conclusao_modulo'),
                        percentual_conclusao=row.get('percentual_conclusao', 0),
                        criado_em=row.get('criado_em')
                    )
                    db.session.merge(mod)
                db.session.commit()
                summary['erp_modulos'] = len(data['erp_modulos'])

            # Migrar unidades
            if 'erp_unidades' in data:
                for row in data['erp_unidades']:
                    uni = ERPUnidadeDB(
                        id=row.get('id'),
                        projeto_id=row.get('projeto_id'),
                        unidade=row.get('unidade'),
                        status_unidade=row.get('status_unidade', 'Não iniciado'),
                        data_inicio_unidade=row.get('data_inicio_unidade'),
                        data_conclusao_unidade=row.get('data_conclusao_unidade'),
                        criado_em=row.get('criado_em')
                    )
                    db.session.merge(uni)
                db.session.commit()
                summary['erp_unidades'] = len(data['erp_unidades'])

            # Migrar atividades
            if 'erp_atividades' in data:
                for row in data['erp_atividades']:
                    ativ = ERPAtividadeDB(
                        id=row.get('id'),
                        projeto_id=row.get('projeto_id'),
                        titulo=row.get('titulo'),
                        descricao=row.get('descricao', ''),
                        data_reuniao=row.get('data_reuniao'),
                        responsavel_nota=row.get('responsavel_nota', ''),
                        status_atividade=row.get('status_atividade', 'Aberta'),
                        concluida=bool(row.get('concluida', False)),
                        criado_em=row.get('criado_em'),
                        atualizado_em=row.get('atualizado_em')
                    )
                    db.session.merge(ativ)
                db.session.commit()
                summary['erp_atividades'] = len(data['erp_atividades'])

            # Migrar comissionamentos
            if 'comissionamentos' in data:
                for row in data['comissionamentos']:
                    comis = ComissionamentoDB(
                        id=row.get('id'),
                        consultor_id=row.get('consultor_id'),
                        cliente=row.get('cliente'),
                        data_comissao=row.get('data_comissao'),
                        horas_comissionadas=row.get('horas_comissionadas'),
                        hora_fora_estado=row.get('hora_fora_estado', ''),
                        motivo=row.get('motivo', ''),
                        periodo_inicio=row.get('periodo_inicio'),
                        periodo_fim=row.get('periodo_fim'),
                        criado_em=row.get('criado_em'),
                        atualizado_em=row.get('atualizado_em')
                    )
                    db.session.merge(comis)
                db.session.commit()
                summary['comissionamentos'] = len(data['comissionamentos'])

        # Merge com id explícito não avança as sequences → ressincroniza para
        # evitar UniqueViolation em inserts futuros (ex.: lançar nova férias).
        _ressincronizar_sequences()

        return jsonify({
            'status': 'success',
            'message': '✅ Dados migrados com sucesso para o Vercel!',
            'summary': summary
        }), 200

    except Exception as e:
        return jsonify({
            'status': 'error',
            'message': f'❌ Erro na migração: {str(e)}'
        }), 500

# ─── Módulo: Relatórios de Comissionamento ─────────────────────────────────
import uuid
import zipfile
from werkzeug.utils import secure_filename

try:
    import pandas as pd
    from relatorios_excel_reader import (
        load_workbook as rel_load_workbook,
        extract_coordinators as rel_extract_coordinators,
        filter_by_coordinator as rel_filter_by_coordinator,
        get_commission_columns_suggestions as rel_get_suggestions,
        column_letter_to_index as rel_col_letter_to_index,
        _index_to_column_letter as rel_index_to_col_letter
    )
    from relatorios_excel_report import create_final_report as rel_create_report, create_consolidated_report as rel_create_consolidated
    _RELATORIOS_OK = True
except ImportError as _e:
    _RELATORIOS_OK = False
    print(f"[AVISO] Módulo de relatórios não disponível: {_e}")

_rel_cache = {}  # {session_id: dataframes_dict}
RELATORIOS_UPLOAD = '/tmp/rel_uploads'
RELATORIOS_OUTPUT = '/tmp/rel_output'


def _rel_allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in {'xlsx', 'xls'}


def _rel_get_samples(df, col_index, max_samples=3):
    if df is None or col_index >= df.shape[1]:
        return []
    samples = []
    for row_idx in range(2, min(df.shape[0], 300)):
        if len(samples) >= max_samples:
            break
        val = df.iloc[row_idx, col_index]
        if pd.notna(val) and val is not False and val != 0:
            try:
                samples.append(f"{float(val):,.2f}")
            except (TypeError, ValueError):
                samples.append(str(val))
    return samples


def _rel_get_dataframes(session_id):
    """Tenta obter dataframes do cache ou recarregar do arquivo em /tmp."""
    if session_id in _rel_cache:
        return _rel_cache[session_id]
    import glob
    files = glob.glob(os.path.join(RELATORIOS_UPLOAD, f"{session_id}_*"))
    if files:
        try:
            dataframes, _ = rel_load_workbook(files[0])
            _rel_cache[session_id] = dataframes
            return dataframes
        except Exception:
            pass
    return None


@app.route('/relatorios/comissionamento')
@login_required
@permission_required('ver_relatorios')
def relatorios_comissionamento():
    return render_template('relatorios/index.html', modulo_ok=_RELATORIOS_OK)


@app.route('/relatorios/upload', methods=['POST'])
@login_required
@permission_required('ver_relatorios')
def relatorios_upload():
    if not _RELATORIOS_OK:
        return jsonify({'error': 'Módulo de relatórios não disponível neste ambiente.'}), 503

    if 'file' not in request.files:
        return jsonify({'error': 'Nenhum arquivo enviado'}), 400

    file = request.files['file']
    if not file.filename or not _rel_allowed_file(file.filename):
        return jsonify({'error': 'Formato inválido. Use arquivos .xlsx'}), 400

    old_id = session.get('rel_session_id')
    if old_id and old_id in _rel_cache:
        del _rel_cache[old_id]

    session_id = str(uuid.uuid4())
    os.makedirs(RELATORIOS_UPLOAD, exist_ok=True)
    safe_name = secure_filename(file.filename)
    filepath = os.path.join(RELATORIOS_UPLOAD, f"{session_id}_{safe_name}")
    file.save(filepath)

    try:
        dataframes, period = rel_load_workbook(filepath)
        coordinators = rel_extract_coordinators(dataframes)
        suggestions = rel_get_suggestions(dataframes)

        _rel_cache[session_id] = dataframes
        session['rel_session_id'] = session_id
        session['rel_period'] = period

        sugg_out = {}
        for sname, s in suggestions.items():
            header_val = s['header']
            header_str = str(header_val) if pd.notna(header_val) else ''
            if header_str in ('nan', 'None'):
                header_str = ''
            sugg_out[sname] = {
                'col_letter': s['col_letter'],
                'col_index': int(s['col_index']),
                'header': header_str,
                'non_zero_count': int(s['non_zero_count']),
                'total_rows': int(s['total_rows']),
                'samples': _rel_get_samples(dataframes.get(sname), s['col_index'])
            }

        return jsonify({'filename': safe_name, 'period': period,
                        'coordinators': coordinators, 'suggestions': sugg_out})

    except Exception as e:
        if os.path.exists(filepath):
            os.remove(filepath)
        return jsonify({'error': str(e)}), 500


@app.route('/relatorios/validate-column', methods=['POST'])
@login_required
@permission_required('ver_relatorios')
def relatorios_validate_column():
    if not _RELATORIOS_OK:
        return jsonify({'error': 'Módulo não disponível'}), 503

    session_id = session.get('rel_session_id')
    dataframes = _rel_get_dataframes(session_id) if session_id else None
    if dataframes is None:
        return jsonify({'error': 'Sessão expirada. Faça o upload novamente.'}), 400

    data = request.json
    sheet_name = data.get('sheet_name', '')
    col_input = str(data.get('col_input', '')).strip().upper()

    if not col_input:
        return jsonify({'error': 'Informe uma coluna'}), 400

    try:
        if col_input.isdigit():
            col_index = int(col_input)
            col_letter = rel_index_to_col_letter(col_index)
        else:
            col_letter = col_input
            col_index = rel_col_letter_to_index(col_letter)

        df = dataframes.get(sheet_name)
        if df is None:
            return jsonify({'error': f'Aba "{sheet_name}" não encontrada'}), 400

        if col_index >= df.shape[1]:
            max_letter = rel_index_to_col_letter(df.shape[1] - 1)
            return jsonify({'error': f'Coluna {col_letter} não existe. Máxima: {max_letter}.'}), 400

        header = str(df.iloc[0, col_index]) if df.shape[0] > 0 else ''
        if header in ('nan', 'None', ''):
            header = '(sem cabeçalho)'

        non_zero = sum(1 for val in df.iloc[2:, col_index]
                       if pd.notna(val) and val is not False and val != 0) if df.shape[0] > 2 else 0
        total_rows = max(0, df.shape[0] - 2)

        return jsonify({'col_letter': col_letter, 'col_index': col_index, 'header': header,
                        'non_zero_count': non_zero, 'total_rows': total_rows,
                        'samples': _rel_get_samples(df, col_index)})
    except Exception as e:
        return jsonify({'error': f'Entrada inválida: {e}'}), 400


@app.route('/relatorios/generate', methods=['POST'])
@login_required
@permission_required('ver_relatorios')
def relatorios_generate():
    if not _RELATORIOS_OK:
        return jsonify({'error': 'Módulo não disponível'}), 503

    session_id = session.get('rel_session_id')
    dataframes = _rel_get_dataframes(session_id) if session_id else None
    if dataframes is None:
        return jsonify({'error': 'Sessão expirada. Faça o upload novamente.'}), 400

    data = request.json
    comm_raw = data.get('commission_columns', {})
    selected_coords = data.get('coordinators', [])

    if not selected_coords:
        return jsonify({'error': 'Selecione pelo menos um coordenador'}), 400

    commission_columns = {k: int(v['col_index']) for k, v in comm_raw.items()}
    period = session.get('rel_period', 'Relatorio')
    include_consolidated = data.get('include_consolidated', False)

    os.makedirs(RELATORIOS_OUTPUT, exist_ok=True)
    results, errors, all_filtered = [], [], {}

    for coord in selected_coords:
        try:
            filtered = rel_filter_by_coordinator(dataframes, coord)
            all_filtered[coord] = filtered
            success, result = rel_create_report(filtered, coord, period, RELATORIOS_OUTPUT, commission_columns)
            if success:
                results.append({'coordinator': coord, 'filename': result})
            else:
                errors.append({'coordinator': coord, 'error': result})
        except Exception as e:
            errors.append({'coordinator': coord, 'error': str(e)})

    consolidated = None
    if include_consolidated and all_filtered:
        try:
            ok, res = rel_create_consolidated(all_filtered, period, RELATORIOS_OUTPUT, commission_columns)
            consolidated = res if ok else None
        except Exception:
            consolidated = None

    # ── Encode all generated files as base64 WITHIN the same request ──────────
    # Vercel serverless: /tmp is not shared across invocations, so files written
    # here can't be read in a later /download request. Embedding content_b64 in
    # the JSON lets the frontend create Blob downloads without a 2nd round-trip.
    import base64
    for r in results:
        fpath = os.path.join(RELATORIOS_OUTPUT, r['filename'])
        try:
            with open(fpath, 'rb') as f:
                r['content_b64'] = base64.b64encode(f.read()).decode('ascii')
        except Exception:
            r['content_b64'] = None

    consolidated_b64 = None
    if consolidated:
        fpath = os.path.join(RELATORIOS_OUTPUT, consolidated)
        try:
            with open(fpath, 'rb') as f:
                consolidated_b64 = base64.b64encode(f.read()).decode('ascii')
        except Exception:
            consolidated_b64 = None

    return jsonify({'success_count': len(results), 'error_count': len(errors),
                    'results': results, 'errors': errors,
                    'consolidated': consolidated, 'consolidated_b64': consolidated_b64})


@app.route('/relatorios/download/<path:filename>')
@login_required
@permission_required('ver_relatorios')
def relatorios_download(filename):
    filepath = os.path.join(RELATORIOS_OUTPUT, filename)
    if not os.path.exists(filepath):
        return 'Arquivo não encontrado', 404
    return send_file(filepath, as_attachment=True, download_name=filename)


@app.route('/relatorios/download-all', methods=['POST'])
@login_required
@permission_required('ver_relatorios')
def relatorios_download_all():
    data = request.json
    filenames = data.get('filenames', [])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for fname in filenames:
            fpath = os.path.join(RELATORIOS_OUTPUT, fname)
            if os.path.exists(fpath):
                zf.write(fpath, fname)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name='relatorios.zip',
                     mimetype='application/zip')


# ─── Matriz de Permissões ─────────────────────────────────────────────────────

@app.route('/permissoes')
@login_required
@gestor_required
def permissoes():
    """Exibe a matriz de permissões por perfil."""
    perms_db = {}
    for perfil in ('colaborador', 'coordenador'):
        try:
            rows = PermissaoPerfil.query.filter_by(perfil=perfil).all()
            if rows:
                perms_db[perfil] = {r.codigo for r in rows}
            else:
                perms_db[perfil] = set(PERMISSOES_DEFAULT.get(perfil, []))
        except Exception:
            perms_db[perfil] = set(PERMISSOES_DEFAULT.get(perfil, []))
    return render_template('permissoes.html', catalogo=PERMISSOES_CATALOG, perms_db=perms_db)


@app.route('/permissoes/salvar', methods=['POST'])
@login_required
@gestor_required
def salvar_permissoes():
    """Salva a matriz de permissões no banco de dados."""
    try:
        PermissaoPerfil.query.filter(
            PermissaoPerfil.perfil.in_(['colaborador', 'coordenador'])
        ).delete(synchronize_session=False)
        for perfil in ('colaborador', 'coordenador'):
            for codigo in PERMISSOES_CATALOG.keys():
                if request.form.get(f'perm_{perfil}_{codigo}'):
                    db.session.add(PermissaoPerfil(perfil=perfil, codigo=codigo))
        db.session.commit()
        flash('Permissões atualizadas com sucesso!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Erro ao salvar permissões: {e}', 'danger')
    return redirect(url_for('permissoes'))


@app.route('/permissoes/resetar', methods=['POST'])
@login_required
@gestor_required
def resetar_permissoes():
    """Restaura permissões para os valores padrão."""
    try:
        PermissaoPerfil.query.filter(
            PermissaoPerfil.perfil.in_(['colaborador', 'coordenador'])
        ).delete(synchronize_session=False)
        for perfil, codigos in PERMISSOES_DEFAULT.items():
            for codigo in codigos:
                db.session.add(PermissaoPerfil(perfil=perfil, codigo=codigo))
        db.session.commit()
        flash('Permissões restauradas para os valores padrão!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Erro: {e}', 'danger')
    return redirect(url_for('permissoes'))


# ─── Admin: Configurações do Sistema ─────────────────────────────────────────

@app.route('/admin/configuracoes', methods=['GET', 'POST'])
@login_required
@gestor_required
def admin_configuracoes():
    """Página de configurações do sistema — apenas gestores."""
    if request.method == 'POST':
        api_key = request.form.get('anthropic_api_key', '').strip()
        if api_key:
            AppConfig.set('ANTHROPIC_API_KEY', api_key)
            flash('Chave da API configurada com sucesso! O assistente IA já está ativo.', 'success')
        else:
            flash('Informe uma chave válida.', 'danger')
        return redirect(url_for('admin_configuracoes'))

    # Mascarar chave para exibição
    chave_atual = AppConfig.get('ANTHROPIC_API_KEY', '')
    chave_mascarada = ''
    if chave_atual:
        chave_mascarada = chave_atual[:12] + '•' * max(0, len(chave_atual) - 16) + chave_atual[-4:] if len(chave_atual) > 16 else '••••••••'

    return render_template('admin/configuracoes.html',
                           chave_mascarada=chave_mascarada,
                           chave_configurada=bool(chave_atual))


# ─── Integração API de Projetos (Controle Implantação Teknisa) ───────────────

def _mascarar_chave(valor: str) -> str:
    if not valor:
        return ''
    if len(valor) > 16:
        return valor[:8] + '•' * max(0, len(valor) - 12) + valor[-4:]
    return '••••••••'


@app.route('/admin/integracao', methods=['GET'])
@login_required
@permission_required('gerenciar_integracao')
def integracao_config():
    """Painel de configuração e status da integração com a API externa."""
    from database import IntegracaoSyncLog, IntegracaoSyncPendente

    api_key  = AppConfig.get('INTEGRACAO_API_KEY', '')
    base_url = AppConfig.get('INTEGRACAO_BASE_URL', '')
    ultimo_sync = AppConfig.get('INTEGRACAO_ULTIMO_SYNC', '')

    # Quantos colaboradores têm e-mail (necessário p/ sync)
    total_colabs = ColaboradorDB.query.filter_by(ativo=True).count()
    com_email = (ColaboradorDB.query.filter_by(ativo=True)
                 .filter(ColaboradorDB.email.isnot(None))
                 .filter(ColaboradorDB.email != '').count())

    pendentes = IntegracaoSyncPendente.query.filter_by(status='pendente').count()
    ultimos_logs = (IntegracaoSyncLog.query
                    .order_by(IntegracaoSyncLog.executado_em.desc())
                    .limit(10).all())

    return render_template('admin/integracao.html',
                           chave_mascarada=_mascarar_chave(api_key),
                           chave_configurada=bool(api_key),
                           base_url=base_url,
                           ultimo_sync=ultimo_sync,
                           total_colabs=total_colabs,
                           com_email=com_email,
                           pendentes=pendentes,
                           ultimos_logs=ultimos_logs)


@app.route('/admin/integracao/config', methods=['POST'])
@login_required
@permission_required('gerenciar_integracao')
def integracao_salvar_config():
    """Salva chave/URL/secret da integração no AppConfig."""
    api_key  = request.form.get('api_key', '').strip()
    base_url = request.form.get('base_url', '').strip()
    cron_secret = request.form.get('cron_secret', '').strip()

    if api_key:
        AppConfig.set('INTEGRACAO_API_KEY', api_key)
    if base_url:
        AppConfig.set('INTEGRACAO_BASE_URL', base_url.rstrip('/'))
    if cron_secret:
        AppConfig.set('INTEGRACAO_CRON_SECRET', cron_secret)

    flash('Configurações da integração salvas!', 'success')
    return redirect(url_for('integracao_config'))


@app.route('/admin/integracao/testar', methods=['POST'])
@login_required
@permission_required('gerenciar_integracao')
def integracao_testar():
    """Testa a conexão com a API externa (1 requisição por coordenador c/ e-mail)."""
    import api_integracao as ai

    api_key  = AppConfig.get('INTEGRACAO_API_KEY', '')
    base_url = AppConfig.get('INTEGRACAO_BASE_URL', '')

    try:
        projetos, erros, chamadas = ai.buscar_projetos_api(api_key, base_url)
        msg = f'Conexão OK! {chamadas} consulta(s) feita(s), {len(projetos)} projeto(s) retornado(s).'
        if erros:
            msg += f' {len(erros)} aviso(s): ' + '; '.join(erros[:3])
            flash(msg, 'warning')
        else:
            flash(msg, 'success')
    except ai.ApiConfigError as e:
        flash(f'Configuração incompleta: {e}', 'danger')
    except ai.ApiAuthError as e:
        flash(f'Falha de autenticação: {e} — verifique a chave de API.', 'danger')
    except Exception as e:
        flash(f'Erro ao conectar: {e}', 'danger')

    return redirect(url_for('integracao_config'))


# ─── Agenda de Gestão ────────────────────────────────────────────────────────

@app.route('/agenda-gestao')
@login_required
@permission_required('ver_agenda_gestao')
def agenda_gestao():
    """Lista e filtros da Agenda de Gestão."""
    # Filtros
    mes_str    = request.args.get('mes', '')
    consultor_filtro = request.args.get('consultor_id', '')
    status_filtro    = request.args.get('status', '')

    # Pré-filtra pelo consultor logado se não for gestor
    if not consultor_filtro and not current_user.is_gestor and current_user.colaborador_id:
        consultor_filtro = str(current_user.colaborador_id)

    query = AgendaGestao.query.order_by(AgendaGestao.data.desc())

    if consultor_filtro:
        try:
            query = query.filter(AgendaGestao.consultor_id == int(consultor_filtro))
        except ValueError:
            pass

    if status_filtro:
        query = query.filter(AgendaGestao.status == status_filtro)

    if mes_str:
        try:
            ano, mes = mes_str.split('-')
            from sqlalchemy import extract
            query = query.filter(
                extract('year',  AgendaGestao.data) == int(ano),
                extract('month', AgendaGestao.data) == int(mes),
            )
        except Exception:
            pass

    agendas = query.all()

    # Contadores
    total     = len(agendas)
    previstas  = sum(1 for a in agendas if a.status == 'Prevista')
    executadas = sum(1 for a in agendas if a.status == 'Executada')
    canceladas = sum(1 for a in agendas if a.status == 'Cancelada')

    consultores = obter_coordenadores()
    consultor_nome = ''
    if consultor_filtro:
        c = next((x for x in consultores if str(x.id) == str(consultor_filtro)), None)
        consultor_nome = c.nome if c else ''

    # Visão calendário
    view = request.args.get('view', 'lista')
    cal_data = None
    if view == 'calendario':
        hoje = date.today()
        mes_cal = mes_str or hoje.strftime('%Y-%m')
        try:
            ano_c, mes_c = [int(x) for x in mes_cal.split('-')]
            date(ano_c, mes_c, 1)
        except (ValueError, TypeError):
            ano_c, mes_c = hoje.year, hoje.month
            mes_cal = hoje.strftime('%Y-%m')

        eventos_mes = [a for a in agendas if a.data.year == ano_c and a.data.month == mes_c]
        por_dia = {}
        for a in eventos_mes:
            por_dia.setdefault(a.data.day, []).append(a)

        try:
            dia_sel = datetime.strptime(request.args.get('dia', ''), '%Y-%m-%d').date()
            if (dia_sel.year, dia_sel.month) != (ano_c, mes_c):
                raise ValueError
        except ValueError:
            dia_sel = hoje if (hoje.year, hoje.month) == (ano_c, mes_c) else date(ano_c, mes_c, 1)

        primeiro = date(ano_c, mes_c, 1)
        mes_ant  = (primeiro - timedelta(days=1)).strftime('%Y-%m')
        mes_prox = (primeiro + timedelta(days=32)).replace(day=1).strftime('%Y-%m')
        nomes_meses = ['', 'Janeiro', 'Fevereiro', 'Março', 'Abril', 'Maio', 'Junho',
                       'Julho', 'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro']
        cal_data = {
            'mes': mes_cal,
            'titulo': f'{nomes_meses[mes_c]} {ano_c}',
            'semanas': calendar.Calendar(firstweekday=6).monthdayscalendar(ano_c, mes_c),
            'por_dia': por_dia,
            'hoje': hoje,
            'dia_sel': dia_sel,
            'eventos_dia': por_dia.get(dia_sel.day, []),
            'mes_ant': mes_ant,
            'mes_prox': mes_prox,
        }

    return render_template('agenda_gestao/lista.html',
                           agendas=agendas,
                           consultores=consultores,
                           consultor_filtro=consultor_filtro,
                           consultor_nome=consultor_nome,
                           status_filtro=status_filtro,
                           mes_filtro=mes_str,
                           view=view, cal=cal_data,
                           total=total, previstas=previstas,
                           executadas=executadas, canceladas=canceladas)


@app.route('/agenda-gestao/nova', methods=['GET', 'POST'])
@login_required
@permission_required('criar_agenda_gestao')
def nova_agenda_gestao():
    consultores = obter_coordenadores()
    projetos    = ERPProjetoDB.query.filter(
        ERPProjetoDB.status.in_(['Em andamento', 'Paralisado'])
    ).order_by(ERPProjetoDB.nome_projeto).all()

    if request.method == 'POST':
        cliente  = request.form.get('cliente', '').strip()
        data_str = request.form.get('data', '')
        if not cliente or not data_str:
            flash('Cliente e Data são obrigatórios.', 'danger')
            return render_template('agenda_gestao/form.html',
                                   consultores=consultores, projetos=projetos, agenda=None)
        try:
            data = datetime.strptime(data_str, '%Y-%m-%d').date()
        except ValueError:
            flash('Data inválida.', 'danger')
            return render_template('agenda_gestao/form.html',
                                   consultores=consultores, projetos=projetos, agenda=None)

        proj_id     = request.form.get('projeto_id') or None
        consultor_id = request.form.get('consultor_id') or None
        ag = AgendaGestao(
            cliente=cliente,
            projeto_id=int(proj_id) if proj_id else None,
            data=data,
            consultor_id=int(consultor_id) if consultor_id else None,
            responsavel_cliente=request.form.get('responsavel_cliente','').strip() or None,
            cargo_responsavel=request.form.get('cargo_responsavel','').strip() or None,
            status=request.form.get('status','Prevista'),
            apresentacao=request.form.get('apresentacao','Remoto'),
            observacoes=request.form.get('observacoes','').strip() or None,
            criado_por_id=current_user.id,
        )
        db.session.add(ag)
        db.session.commit()
        flash('Agenda criada com sucesso!', 'success')
        return redirect(url_for('agenda_gestao'))

    return render_template('agenda_gestao/form.html',
                           consultores=consultores, projetos=projetos, agenda=None)


@app.route('/agenda-gestao/<int:aid>/editar', methods=['GET', 'POST'])
@login_required
@permission_required('editar_agenda_gestao')
def editar_agenda_gestao(aid):
    ag = AgendaGestao.query.get_or_404(aid)
    consultores = obter_coordenadores()
    projetos    = ERPProjetoDB.query.filter(
        ERPProjetoDB.status.in_(['Em andamento', 'Paralisado'])
    ).order_by(ERPProjetoDB.nome_projeto).all()

    if request.method == 'POST':
        cliente  = request.form.get('cliente', '').strip()
        data_str = request.form.get('data', '')
        if not cliente or not data_str:
            flash('Cliente e Data são obrigatórios.', 'danger')
            return render_template('agenda_gestao/form.html',
                                   consultores=consultores, projetos=projetos, agenda=ag)
        try:
            data = datetime.strptime(data_str, '%Y-%m-%d').date()
        except ValueError:
            flash('Data inválida.', 'danger')
            return render_template('agenda_gestao/form.html',
                                   consultores=consultores, projetos=projetos, agenda=ag)

        proj_id      = request.form.get('projeto_id') or None
        consultor_id = request.form.get('consultor_id') or None
        ag.cliente             = cliente
        ag.projeto_id          = int(proj_id) if proj_id else None
        ag.data                = data
        ag.consultor_id        = int(consultor_id) if consultor_id else None
        ag.responsavel_cliente = request.form.get('responsavel_cliente','').strip() or None
        ag.cargo_responsavel   = request.form.get('cargo_responsavel','').strip() or None
        ag.status              = request.form.get('status', ag.status)
        ag.apresentacao        = request.form.get('apresentacao', ag.apresentacao)
        ag.observacoes         = request.form.get('observacoes','').strip() or None
        db.session.commit()
        flash('Agenda atualizada!', 'success')
        return redirect(url_for('agenda_gestao'))

    return render_template('agenda_gestao/form.html',
                           consultores=consultores, projetos=projetos, agenda=ag)


@app.route('/agenda-gestao/<int:aid>/status', methods=['POST'])
@login_required
@permission_required('editar_agenda_gestao')
def status_agenda_gestao(aid):
    """Atualiza o status da agenda com um clique (Executada/Cancelada/Prevista)."""
    ag = AgendaGestao.query.get_or_404(aid)
    novo = request.form.get('status', '').strip()
    if novo in ('Prevista', 'Executada', 'Cancelada'):
        ag.status = novo
        db.session.commit()
        flash(f'Agenda de "{ag.cliente}" marcada como {novo}.', 'success')
    return redirect(request.referrer or url_for('agenda_gestao'))


@app.route('/agenda-gestao/<int:aid>/excluir', methods=['POST'])
@login_required
@permission_required('editar_agenda_gestao')
def excluir_agenda_gestao(aid):
    ag = AgendaGestao.query.get_or_404(aid)
    db.session.delete(ag)
    db.session.commit()
    flash('Agenda excluída.', 'success')
    return redirect(url_for('agenda_gestao'))


def _sync_buscar_e_classificar():
    """Etapa comum (§6.1): busca projetos na API e classifica novos/alterados/inalterados.
    Lança ApiConfigError / ApiAuthError em caso de falha de configuração/autenticação."""
    import api_integracao as ai

    api_key  = AppConfig.get('INTEGRACAO_API_KEY', '')
    base_url = AppConfig.get('INTEGRACAO_BASE_URL', '')

    # Não filtramos por 'criado_apos': esse filtro é por DATA DE CRIAÇÃO do
    # projeto, não de alteração — usá-lo faria a API parar de devolver projetos
    # antigos, impedindo a detecção de mudanças neles (a comparação de hash
    # local já cuida de pular os que estão inalterados).
    projetos, erros, chamadas = ai.buscar_projetos_api(api_key, base_url)
    classes = ai.classificar_projetos(projetos)
    return projetos, classes, erros, chamadas


def _sync_enfileirar_pendentes(novos, alterados):
    """Grava novos/alterados na fila de revisão, substituindo pendências antigas
    dos mesmos projetos (caso uma sincronização anterior já os tenha enfileirado)."""
    from database import IntegracaoSyncPendente

    ext_ids = [api.get('id') for api in novos] + [local.external_id for local, _, _ in alterados]
    if ext_ids:
        IntegracaoSyncPendente.query.filter(
            IntegracaoSyncPendente.external_id.in_(ext_ids),
            IntegracaoSyncPendente.status == 'pendente'
        ).delete(synchronize_session=False)

    for api in novos:
        db.session.add(IntegracaoSyncPendente(
            external_id=api.get('id'),
            nome=(api.get('nome') or '').strip().upper(),
            tipo_mudanca='novo',
            payload=json.dumps(api, ensure_ascii=False, default=str),
        ))

    for local, api, diff in alterados:
        db.session.add(IntegracaoSyncPendente(
            external_id=api.get('id'),
            nome=local.nome_projeto,
            tipo_mudanca='alterado',
            payload=json.dumps(api, ensure_ascii=False, default=str),
            diff=json.dumps(diff, ensure_ascii=False, default=str),
            projeto_id=local.id,
        ))


def _sync_registrar_log(tipo, total, novos, alterados, inalterados, erros):
    from database import IntegracaoSyncLog
    db.session.add(IntegracaoSyncLog(
        tipo=tipo,
        total_api=total,
        novos=novos,
        alterados=alterados,
        inalterados=inalterados,
        erros=len(erros),
        mensagem='; '.join(erros[:5]) if erros else None,
    ))


@app.route('/admin/integracao/sincronizar', methods=['POST'])
@login_required
@permission_required('gerenciar_integracao')
def integracao_sincronizar():
    """Dispara a sincronização manual: busca, classifica e enfileira p/ revisão."""
    import api_integracao as ai

    try:
        projetos, classes, erros, chamadas = _sync_buscar_e_classificar()
    except ai.ApiConfigError as e:
        flash(f'Configuração incompleta: {e}', 'danger')
        return redirect(url_for('integracao_config'))
    except ai.ApiAuthError as e:
        flash(f'Falha de autenticação: {e} — verifique a chave de API.', 'danger')
        return redirect(url_for('integracao_config'))
    except Exception as e:
        flash(f'Erro ao sincronizar: {e}', 'danger')
        return redirect(url_for('integracao_config'))

    novos, alterados = classes['novos'], classes['alterados']
    _sync_enfileirar_pendentes(novos, alterados)
    _sync_registrar_log('manual', len(projetos), len(novos), len(alterados),
                        classes['inalterados'], erros)
    db.session.commit()

    if not novos and not alterados:
        flash(f'Sincronização concluída: nenhuma novidade ({classes["inalterados"]} '
              f'projeto(s) inalterado(s)).', 'success')
        return redirect(url_for('integracao_config'))

    flash(f'Sincronização concluída: {len(novos)} novo(s) e {len(alterados)} '
          f'alterado(s) aguardando revisão.', 'info')
    return redirect(url_for('integracao_revisao'))


@app.route('/admin/integracao/revisao', methods=['GET'])
@login_required
@permission_required('gerenciar_integracao')
def integracao_revisao():
    """Tela de reconciliação: lista projetos novos e alterados pendentes de revisão."""
    import api_integracao as ai
    from database import IntegracaoSyncPendente

    pendentes = (IntegracaoSyncPendente.query
                 .filter_by(status='pendente')
                 .order_by(IntegracaoSyncPendente.detectado_em.desc())
                 .all())

    novos, alterados = [], []
    for p in pendentes:
        try:
            payload = json.loads(p.payload)
        except Exception:
            payload = {}
        if p.tipo_mudanca == 'novo':
            novos.append({'item': p, 'payload': payload})
        else:
            try:
                diff = json.loads(p.diff) if p.diff else {}
            except Exception:
                diff = {}
            alterados.append({'item': p, 'payload': payload, 'diff': diff})

    return render_template('admin/integracao_revisao.html',
                           novos=novos,
                           alterados=alterados,
                           rotulos_campos=ai.ROTULOS_CAMPOS)


@app.route('/admin/integracao/revisao/aplicar', methods=['POST'])
@login_required
@permission_required('gerenciar_integracao')
def integracao_revisao_aplicar():
    """Aplica as decisões marcadas pelo usuário na tela de revisão (§6.4)."""
    import api_integracao as ai
    from database import IntegracaoSyncPendente

    pendentes = IntegracaoSyncPendente.query.filter_by(status='pendente').all()
    aplicados = ignorados = 0

    for p in pendentes:
        decisao = request.form.get(f'decisao_{p.id}', 'ignorar')
        try:
            api = json.loads(p.payload)
        except Exception:
            api = None

        if decisao == 'vincular' and api is not None and p.tipo_mudanca == 'novo':
            vinc_id = request.form.get(f'vincular_projeto_{p.id}', type=int)
            projeto = ERPProjetoDB.query.get(vinc_id) if vinc_id else None
            if projeto and projeto.external_id is None:
                ai.vincular_projeto_existente(projeto, api)
                p.projeto_id = projeto.id
                p.status = 'aplicado'
                aplicados += 1
            else:
                p.status = 'ignorado'
                ignorados += 1
        elif decisao == 'aceitar' and api is not None:
            if p.tipo_mudanca == 'novo':
                ai.aplicar_novo(api)
            else:
                projeto = ERPProjetoDB.query.get(p.projeto_id)
                if projeto:
                    diff = json.loads(p.diff) if p.diff else {}
                    campos_aceitos = [campo for campo in diff
                                      if request.form.get(f'campo_{p.id}_{campo}') == 'atualizar']
                    ai.aplicar_alteracao(projeto, api, campos_aceitos)
            p.status = 'aplicado'
            aplicados += 1
        else:
            p.status = 'ignorado'
            ignorados += 1

        p.resolvido_em = datetime.now()
        p.resolvido_por = current_user.nome

    AppConfig.set('INTEGRACAO_ULTIMO_SYNC', datetime.now().strftime('%Y-%m-%d'))
    db.session.commit()

    flash(f'Revisão concluída: {aplicados} aplicado(s), {ignorados} ignorado(s).', 'success')
    return redirect(url_for('integracao_config'))


@app.route('/api/cron/sincronizar-projetos', methods=['GET'])
def integracao_cron_sincronizar():
    """Endpoint do cron (Vercel): busca, aplica novos automaticamente e
    enfileira alterados para revisão manual (§6.3). Protegido por token."""
    import api_integracao as ai

    token = request.args.get('token', '')
    cron_secret = AppConfig.get('INTEGRACAO_CRON_SECRET', '')
    if not cron_secret or token != cron_secret:
        return jsonify({'erro': 'Token inválido.'}), 401

    try:
        projetos, classes, erros, chamadas = _sync_buscar_e_classificar()
    except (ai.ApiConfigError, ai.ApiAuthError) as e:
        return jsonify({'erro': str(e)}), 400
    except Exception as e:
        return jsonify({'erro': str(e)}), 500

    novos, alterados = classes['novos'], classes['alterados']

    for api in novos:
        ai.aplicar_novo(api)

    _sync_enfileirar_pendentes([], alterados)
    _sync_registrar_log('automatico', len(projetos), len(novos), len(alterados),
                        classes['inalterados'], erros)
    AppConfig.set('INTEGRACAO_ULTIMO_SYNC', datetime.now().strftime('%Y-%m-%d'))
    db.session.commit()

    return jsonify({
        'total_api': len(projetos),
        'novos_inseridos': len(novos),
        'alterados_enfileirados': len(alterados),
        'inalterados': classes['inalterados'],
        'chamadas': chamadas,
        'erros': erros,
    })


# ─── Importador ClickUp (via planilha Excel) ─────────────────────────────────

IMPORT_FIELDS = [
    ('ignorar',               '— Ignorar coluna —'),
    ('nome_projeto',          'Nome do Projeto *'),
    ('data_aceite',           'Data de Aceite (dd/mm/aaaa)'),
    ('data_conclusao',        'Data de Conclusão (dd/mm/aaaa)'),
    ('status',                'Status'),
    ('responsavel',           'Responsável / Coordenador'),
    ('valor_mensalidades',    'Valor de Manutenção (R$)'),
    ('percentual_conclusao',  'Percentual de Conclusão (%)'),
    ('numero_unidades',       'Número de Unidades'),
    ('descricao',             'Descrição / Observações'),
]

def _parse_nome_projeto(raw):
    import re
    s = re.sub(r'\s*-?\s*\d{1,3}\s*%.*$', '', str(raw), flags=re.DOTALL)
    s = re.sub(r'\s*\d{2}[/.-]\d{2}[/.-]\d{4}.*$', '', s, flags=re.DOTALL)
    return s.strip(' -–')

def _extract_from_raw(raw):
    import re
    s = str(raw)
    data  = re.search(r'(\d{2}/\d{2}/\d{4})', s)
    valor = re.search(r'(?:Manut|Valor|MANUTENCAO)[^:]*:?\s*R?\$?\s*([\d.]+,\d{2})', s, re.I)
    pct   = re.search(r'(\d{1,3})\s*%', s)
    unid  = re.search(r'(\d+)\s*[Uu][Nn]', s)
    return {
        'data_aceite':          data.group(1)  if data  else '',
        'valor_mensalidades':   valor.group(1) if valor else '',
        'percentual_conclusao': pct.group(1)   if pct   else '',
        'numero_unidades':      unid.group(1)  if unid  else '',
    }

def _map_status_clickup(val):
    s = str(val).lower()
    if any(k in s for k in ['cancelado', 'cancel']):         return 'Cancelado'
    if any(k in s for k in ['finalizado', 'done', 'concl']): return 'Finalizado'
    if any(k in s for k in ['paralisa', 'parado', 'hold']):  return 'Paralisado'
    return 'Em andamento'

def _find_responsavel(raw, colabs):
    raw = str(raw).lower().strip()
    if not raw or raw in ('null', 'nan', ''):
        return None
    for c in colabs:
        nome = c.nome.lower()
        partes = [p for p in nome.split() if len(p) > 2]
        if partes and all(p in raw for p in partes):
            return c.id
        if raw in nome or nome in raw:
            return c.id
    return None

def _parse_date_br(s):
    try:
        return datetime.strptime(str(s).strip(), '%d/%m/%Y').date()
    except Exception:
        try:
            return datetime.strptime(str(s).strip(), '%Y-%m-%d').date()
        except Exception:
            return None

def _parse_valor(s):
    try:
        return float(str(s).replace('.', '').replace(',', '.').strip())
    except Exception:
        return 0.0


@app.route('/admin/importar-clickup', methods=['GET', 'POST'])
@login_required
@gestor_required
def importar_clickup():
    import pandas as pd, base64, io, json

    step = request.form.get('step', '1') if request.method == 'POST' else '1'

    if step == '1':
        return render_template('admin/importar_clickup.html', step='1')

    elif step == '2':
        arquivo = request.files.get('arquivo')
        if not arquivo or not arquivo.filename.endswith(('.xlsx', '.xls')):
            flash('Envie um arquivo .xlsx válido.', 'danger')
            return render_template('admin/importar_clickup.html', step='1')

        raw_bytes = arquivo.read()
        file_b64  = base64.b64encode(raw_bytes).decode()
        df = pd.read_excel(io.BytesIO(raw_bytes), header=None, dtype=str).fillna('')

        import re as _re

        def _non_empty(series):
            return series.apply(lambda x: str(x).strip() not in ('', 'nan', 'NaN', 'null')).sum()

        colunas = []

        # ── Coluna 0 expandida em sub-campos ─────────────────────
        sub_extractors = [
            # (key, label, extrator)
            ('nome_projeto',         'Nome do Projeto',        lambda s: _re.sub(r'\s*[-–]?\s*\d{1,3}\s*%.*$', '', _re.sub(r'\s*\d{2}[/.-]\d{2}[/.-]\d{4}.*$', '', str(s), flags=_re.DOTALL), flags=_re.DOTALL).strip(' -–').upper()),
            ('data_aceite',          'Data de Aceite',         lambda s: (m := _re.search(r'(\d{2}/\d{2}/\d{4})', str(s))) and m.group(1) or ''),
            ('valor_mensalidades',   'Valor de Manutenção',    lambda s: (m := _re.search(r'(?:Manut|Valor|MANUTENCAO)[^:]*:?\s*R?\$?\s*([\d.]+,\d{2})', str(s), _re.I)) and m.group(1) or ''),
            ('numero_unidades',      'Número de Unidades',     lambda s: (m := _re.search(r'(\d+)\s*[Uu][Nn]', str(s))) and m.group(1) or ''),
            ('percentual_conclusao', '% de Conclusão',         lambda s: (m := _re.search(r'(\d{1,3})\s*%', str(s))) and m.group(1) or ''),
        ]
        col0_vals = df[0].head(5).tolist()
        for sub_key, sub_label, extractor in sub_extractors:
            samples = []
            for v in col0_vals:
                extracted = extractor(str(v))
                if extracted and str(extracted).strip() not in ('', 'None', 'False'):
                    samples.append(str(extracted)[:60])
            if samples:  # só mostra se conseguiu extrair algum valor
                colunas.append({
                    'idx':     f'0:{sub_key}',   # virtual index
                    'label':   f'Coluna 1 → {sub_label}',
                    'samples': samples[:3],
                    'default': sub_key,
                    'virtual': True,
                })

        # ── Demais colunas — apenas as explicitamente úteis ────────
        useful_cols = {
            1: ('descricao',  'Descrição / Detalhes'),
            2: ('responsavel','Responsável'),
            7: ('status',     'Status / Tags'),
        }
        for idx, (default, lbl) in useful_cols.items():
            if idx >= len(df.columns):
                continue
            if _non_empty(df[idx]) < 5:
                continue
            samples = [str(v)[:70] for v in df[idx].head(5).tolist()
                       if str(v).strip() not in ('', 'nan', 'NaN', 'null', '[]', '""', ' ""')]
            if not samples:
                continue
            colunas.append({
                'idx':     idx,
                'label':   f'Coluna {idx+1} ({lbl})',
                'samples': samples[:3],
                'default': default,
                'virtual': False,
            })

        return render_template('admin/importar_clickup.html',
                               step='3', file_b64=file_b64,
                               colunas=colunas,
                               import_fields=IMPORT_FIELDS)

    elif step == '3':
        import re as _re
        file_b64 = request.form.get('file_b64', '')
        if not file_b64:
            flash('Sessão expirada. Envie o arquivo novamente.', 'danger')
            return render_template('admin/importar_clickup.html', step='1')

        # Mapeamento: chave pode ser "0:nome_projeto" (virtual) ou "7" (normal)
        mapeamento = {}   # key -> campo_sistema
        for k, v in request.form.items():
            if k.startswith('map_col_') and v != 'ignorar':
                raw_key = k.replace('map_col_', '')
                mapeamento[raw_key] = v  # e.g. "0:nome_projeto" -> "nome_projeto"

        raw_bytes = base64.b64decode(file_b64)
        df = pd.read_excel(io.BytesIO(raw_bytes), header=None, dtype=str).fillna('')
        colabs = ColaboradorDB.query.filter_by(ativo=True).all()
        colab_map_id = {c.id: c.nome for c in colabs}

        # Funções de extração para virtual cols
        _extractors = {
            'nome_projeto':         lambda s: _re.sub(r'\s*[-–]?\s*\d{1,3}\s*%.*$', '', _re.sub(r'\s*\d{2}[/.-]\d{2}[/.-]\d{4}.*$', '', str(s), flags=_re.DOTALL), flags=_re.DOTALL).strip(' -–').upper(),
            'data_aceite':          lambda s: ((m := _re.search(r'(\d{2}/\d{2}/\d{4})', str(s))) and m.group(1)) or '',
            'valor_mensalidades':   lambda s: ((m := _re.search(r'(?:Manut|Valor|MANUTENCAO)[^:]*:?\s*R?\$?\s*([\d.]+,\d{2})', str(s), _re.I)) and m.group(1)) or '',
            'numero_unidades':      lambda s: ((m := _re.search(r'(\d+)\s*[Uu][Nn]', str(s))) and m.group(1)) or '',
            'percentual_conclusao': lambda s: ((m := _re.search(r'(\d{1,3})\s*%', str(s))) and m.group(1)) or '',
        }

        previews = []
        for i, (_, row) in enumerate(df.iterrows()):
            p = {'_row': i}
            for map_key, campo in mapeamento.items():
                if ':' in str(map_key):
                    # Virtual col: "0:nome_projeto" -> col 0, extract nome_projeto
                    col_idx = int(map_key.split(':')[0])
                    extract_type = map_key.split(':')[1]
                    if col_idx >= len(row):
                        continue
                    raw_val = str(row[col_idx]).strip()
                    extractor = _extractors.get(extract_type)
                    val = extractor(raw_val) if extractor else raw_val
                else:
                    # Normal col
                    col_idx = int(map_key)
                    if col_idx >= len(row):
                        continue
                    val = str(row[col_idx]).strip()

                if not val or val in ('', 'nan', 'NaN', 'null', 'None', 'False'):
                    continue

                if campo == 'status':
                    p['status'] = _map_status_clickup(val)
                elif campo == 'responsavel':
                    rid = _find_responsavel(val, colabs)
                    p['responsavel'] = colab_map_id.get(rid, val) if rid else val
                    p['_resp_id'] = rid
                else:
                    if not p.get(campo):
                        p[campo] = val

            if p.get('nome_projeto') and str(p['nome_projeto']).strip():
                previews.append(p)

        map_json = json.dumps(mapeamento)
        return render_template('admin/importar_clickup.html',
                               step='4', file_b64=file_b64,
                               map_json=map_json, previews=previews)

    elif step == '4':
        import json
        file_b64    = request.form.get('file_b64', '')
        map_json    = request.form.get('map_json', '{}')
        selecionados = set(request.form.getlist('importar'))

        if not file_b64 or not selecionados:
            flash('Selecione ao menos um projeto.', 'warning')
            return redirect(url_for('importar_clickup'))

        import re as _re
        mapeamento   = json.loads(map_json)   # keys are strings: "0:nome_projeto" or "7"
        raw_bytes    = base64.b64decode(file_b64)
        df = pd.read_excel(io.BytesIO(raw_bytes), header=None, dtype=str).fillna('')
        colabs = ColaboradorDB.query.filter_by(ativo=True).all()

        _extractors = {
            'nome_projeto':         lambda s: _re.sub(r'\s*[-–]?\s*\d{1,3}\s*%.*$', '', _re.sub(r'\s*\d{2}[/.-]\d{2}[/.-]\d{4}.*$', '', str(s), flags=_re.DOTALL), flags=_re.DOTALL).strip(' -–').upper(),
            'data_aceite':          lambda s: ((m := _re.search(r'(\d{2}/\d{2}/\d{4})', str(s))) and m.group(1)) or '',
            'valor_mensalidades':   lambda s: ((m := _re.search(r'(?:Manut|Valor|MANUTENCAO)[^:]*:?\s*R?\$?\s*([\d.]+,\d{2})', str(s), _re.I)) and m.group(1)) or '',
            'numero_unidades':      lambda s: ((m := _re.search(r'(\d+)\s*[Uu][Nn]', str(s))) and m.group(1)) or '',
            'percentual_conclusao': lambda s: ((m := _re.search(r'(\d{1,3})\s*%', str(s))) and m.group(1)) or '',
        }

        importados = duplicados = erros = 0
        for i, (_, row) in enumerate(df.iterrows()):
            if str(i) not in selecionados:
                continue
            dados = {}
            for map_key, campo in mapeamento.items():
                if ':' in str(map_key):
                    col_idx = int(map_key.split(':')[0])
                    extract_type = map_key.split(':')[1]
                    if col_idx >= len(row): continue
                    raw_val = str(row[col_idx]).strip()
                    extractor = _extractors.get(extract_type)
                    val = extractor(raw_val) if extractor else raw_val
                else:
                    col_idx = int(map_key)
                    if col_idx >= len(row): continue
                    val = str(row[col_idx]).strip()

                if not val or val in ('', 'nan', 'NaN', 'null', 'None', 'False'):
                    continue

                if campo == 'status':
                    dados['status'] = _map_status_clickup(val)
                elif campo == 'responsavel':
                    dados['_resp_id'] = _find_responsavel(val, colabs)
                elif not dados.get(campo):
                    dados[campo] = val

            nome = dados.get('nome_projeto', '').strip()
            if not nome:
                continue
            if ERPProjetoDB.query.filter_by(nome_projeto=nome).first():
                duplicados += 1
                continue
            try:
                novo = ERPProjetoDB(
                    nome_projeto=nome,
                    data_aceite=_parse_date_br(dados.get('data_aceite','')) or date.today(),
                    data_conclusao=_parse_date_br(dados.get('data_conclusao','')),
                    status=dados.get('status', 'Em andamento'),
                    responsavel_id=dados.get('_resp_id'),
                    valor_mensalidades=_parse_valor(dados.get('valor_mensalidades','0')),
                    descricao=(dados.get('descricao','') or '')[:2000],
                    percentual_conclusao=min(100, max(0, float(str(dados.get('percentual_conclusao','0')).replace(',','.') or 0))),
                    numero_unidades=max(1, int(str(dados.get('numero_unidades','1')).strip() or 1)),
                    potencial_cliente='Medium',
                    tipo_projeto='Novo',
                )
                db.session.add(novo)
                importados += 1
            except Exception:
                erros += 1

        db.session.commit()
        if importados: flash(f'{importados} projeto(s) importado(s)!', 'success')
        if duplicados: flash(f'{duplicados} ignorado(s) — nome já existe.', 'warning')
        if erros:      flash(f'{erros} linha(s) com erro ignorada(s).', 'danger')
        return redirect(url_for('listar_projetos'))

    return render_template('admin/importar_clickup.html', step='1')


# ─── Entry point ──────────────────────────────────────────────────────────────

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
