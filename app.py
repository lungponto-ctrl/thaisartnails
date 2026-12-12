import io
import os
import re
import uuid
from urllib.parse import quote
from datetime import datetime, timedelta
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect, generate_csrf
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import inspect, text
from dotenv import load_dotenv

load_dotenv()


def obter_env_obrigatorio(nome_var):
    """Retorna variável de ambiente obrigatória ou lança erro explícito se ausente."""
    valor = (os.getenv(nome_var) or '').strip()
    if not valor:
        raise RuntimeError(
            f"Variável de ambiente obrigatória '{nome_var}' não configurada. "
            f"Defina '{nome_var}' no .env ou nas variáveis de ambiente do servidor."
        )
    return valor


app = Flask(__name__)
app.config['SECRET_KEY'] = obter_env_obrigatorio('SECRET_KEY')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///database.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # Limite de 50MB para vídeos
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.getenv('FLASK_ENV') == 'production'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=12)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_FOTOS = os.path.join(BASE_DIR, 'static', 'uploads', 'fotos')
UPLOAD_VIDEOS = os.path.join(BASE_DIR, 'static', 'uploads', 'videos')

os.makedirs(UPLOAD_FOTOS, exist_ok=True)
os.makedirs(UPLOAD_VIDEOS, exist_ok=True)

ALLOWED_IMAGES = {'png', 'jpg', 'jpeg', 'webp'}
ALLOWED_VIDEOS = {'mp4', 'mov', 'webm'}
HORARIOS_PADRAO = ['08:30', '09:00', '10:30', '13:00', '14:30', '16:00', '17:30', '19:00']
HORARIOS_BLOQUEIO = [f"{h:02d}:00" for h in range(7, 20)]

db = SQLAlchemy(app)
csrf = CSRFProtect(app)
limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    default_limits=[],
    storage_uri=os.getenv('RATELIMIT_STORAGE_URI', 'memory://'),
)
ph = PasswordHasher()

# Credenciais e dados do Studio (hash Argon2 pré-gerado no ambiente)
ADMIN_USER = obter_env_obrigatorio('ADMIN_USER')
ADMIN_HASH = obter_env_obrigatorio('ADMIN_HASH')
WHATSAPP_STUDIO = os.getenv('WHATSAPP_STUDIO', '5531992347782')
ENDERECO_STUDIO = os.getenv('ENDERECO_STUDIO', 'São Caetano, Betim - MG')


@app.context_processor
def inject_csrf_token():
    return dict(csrf_token=generate_csrf)


# ================= FUNÇÕES AUXILIARES =================

def limpar_fone_br(fone):
    digitos = ''.join(ch for ch in (fone or '') if ch.isdigit())
    if not digitos:
        return ''
    if not digitos.startswith('55'):
        digitos = '55' + digitos
    return digitos


def normalizar_nome_cliente(nome):
    return ' '.join((nome or '').strip().lower().split())


def montar_link_whatsapp(fone_raw, mensagem):
    fone = limpar_fone_br(fone_raw)
    if not fone:
        return None
    return f"https://wa.me/{fone}?text={quote(mensagem)}"


def normalizar_data_iso(data_str):
    data_limpa = (data_str or '').strip()
    if '/' in data_limpa:
        partes = data_limpa.split('/')
        if len(partes) == 3:
            return f"{partes[2].zfill(4)}-{partes[1].zfill(2)}-{partes[0].zfill(2)}"
    if '-' in data_limpa:
        partes = data_limpa.split('-')
        if len(partes) == 3:
            return f"{partes[0].zfill(4)}-{partes[1].zfill(2)}-{partes[2].zfill(2)}"
    return data_limpa


def formatar_data_br(valor):
    if not valor:
        return ''
    if isinstance(valor, datetime):
        return valor.strftime('%d/%m/%Y')
    data_iso = normalizar_data_iso(str(valor))
    try:
        return datetime.strptime(data_iso, '%Y-%m-%d').strftime('%d/%m/%Y')
    except ValueError:
        return str(valor)


app.jinja_env.filters['data_br'] = formatar_data_br


def data_valida_agendamento(data_str):
    data_iso = normalizar_data_iso(data_str)
    try:
        dt = datetime.strptime(data_iso, '%Y-%m-%d')
    except (ValueError, TypeError):
        return False
    return 2026 <= dt.year <= 2035


def verificar_folga(data_str):
    """Retorna 'domingo' ou 'segunda-feira' se for dia de folga, ou None caso contrário."""
    data_iso = normalizar_data_iso(data_str)
    try:
        dt = datetime.strptime(data_iso, '%Y-%m-%d')
    except (ValueError, TypeError):
        return None

    if dt.weekday() == 6:  # Domingo
        return 'domingo'
    if dt.weekday() == 0:  # Segunda-feira
        return 'segunda-feira'
    return None


def verificar_bloqueio(data_str, horario=None):
    """
    Retorna o objeto BloqueioHorario se houver bloqueio para a data
    e para o horário informado (incluindo intervalos [hora_inicio, hora_fim) ou 'DIA_TODO').
    """
    data_iso = normalizar_data_iso(data_str)
    if not data_iso:
        return None

    bloqueios_dia = BloqueioHorario.query.filter_by(data=data_iso).all()
    if not bloqueios_dia:
        return None

    slot_min = horario_para_minutos(horario) if horario else None

    for b in bloqueios_dia:
        if getattr(b, 'horario', None) == 'DIA_TODO':
            return b

        ini_b = horario_para_minutos(getattr(b, 'hora_inicio', None) or getattr(b, 'horario', None))
        fim_b = horario_para_minutos(getattr(b, 'hora_fim', None))

        if slot_min is not None and ini_b is not None:
            if fim_b is not None:
                if ini_b <= slot_min < fim_b:
                    return b
            elif slot_min == ini_b:
                return b
        elif horario and getattr(b, 'horario', None) == horario.strip():
            return b

    return None


def extrair_valor_moeda(texto_preco):
    """Converte strings como 'R$ 150,00' ou '150.00' em float."""
    if not texto_preco:
        return 0.0
    match = re.search(r'(\d+(?:[.,]\d{1,2})?)', str(texto_preco))
    if not match:
        return 0.0
    bruto = match.group(1)
    if ',' in bruto and '.' in bruto:
        bruto = bruto.replace('.', '').replace(',', '.')
    elif ',' in bruto:
        bruto = bruto.replace(',', '.')
    try:
        return float(bruto)
    except ValueError:
        return 0.0


def formatar_real_br(valor):
    """Formata float para padrão brasileiro, ex: 150.0 -> 'R$ 150,00'."""
    inteiro_milhar = f"{valor:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')
    return f"R$ {inteiro_milhar}"


def resolver_servicos_selecionados(form_data, servicos_cadastrados):
    """
    Lê serviços enviados por checkboxes (`servicos_nomes` ou `servicos[]`)
    ou campo único (`servico_nome`). Retorna string formatada com ' + ' ou None.
    """
    selecionados = []
    for chave in ('servicos_nomes', 'servicos[]', 'servicos'):
        valores = [v.strip() for v in form_data.getlist(chave) if v and v.strip()]
        if valores:
            selecionados.extend(valores)

    if not selecionados:
        unico = (form_data.get('servico_nome') or '').strip()
        if unico:
            selecionados.append(unico)

    if not selecionados:
        return None

    unicos = []
    vistos = set()
    for item in selecionados:
        chave_norm = item.lower()
        if chave_norm not in vistos:
            vistos.add(chave_norm)
            unicos.append(item)

    mapa_nomes = {s.nome.strip().lower(): s.nome.strip() for s in servicos_cadastrados}
    nomes_finais = [mapa_nomes.get(item.lower(), item) for item in unicos]
    return ' + '.join(nomes_finais)


def extrair_duracao_minutos(texto_duracao):
    """Converte textos como '2h30', '1h', '45min', '90' em minutos."""
    if not texto_duracao:
        return 60
    t = str(texto_duracao).strip().lower()
    minutos = 0
    match_h = re.search(r'(\d+)\s*h', t)
    match_m = re.search(r'(\d+)\s*(?:m|min)', t)

    if match_h:
        minutos += int(match_h.group(1)) * 60
        resto_apos_h = t[match_h.end():].strip()
        if match_m:
            minutos += int(match_m.group(1))
        elif resto_apos_h.isdigit():
            minutos += int(resto_apos_h)
    elif match_m:
        minutos += int(match_m.group(1))
    elif t.isdigit():
        minutos += int(t)

    return minutos if minutos > 0 else 60


def horario_para_minutos(horario_str):
    """Converte 'HH:MM' para minutos desde 00:00."""
    match = re.search(r'(\d{1,2}):(\d{2})', str(horario_str or '').strip())
    if not match:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def calcular_duracao_servicos_texto(servico_texto, servicos_cadastrados):
    """Soma a duração (em minutos) de todos os serviços presentes em 'Serv 1 + Serv 2'."""
    if not servico_texto:
        return 60
    mapa_duracoes = {
        s.nome.strip().lower(): extrair_duracao_minutos(s.duracao)
        for s in servicos_cadastrados
    }
    partes = [p.strip() for p in servico_texto.split(' + ') if p.strip()]
    total = 0
    for parte in partes:
        nome_exato = parte.strip().lower()
        nome_sem_parenteses = re.sub(r'\s*\([^)]*\)\s*$', '', parte).strip().lower()
        if nome_exato in mapa_duracoes:
            total += mapa_duracoes[nome_exato]
        else:
            total += mapa_duracoes.get(nome_sem_parenteses, 60)
    return total if total > 0 else 60


def calcular_intervalos_ocupados(data_raw, data_iso, servicos_cadastrados):
    """Retorna lista de tuplas (inicio_min, fim_min) de agendamentos ativos no dia."""
    ocupados = Agendamento.query.filter(
        Agendamento.data.in_([data_raw, data_iso]),
        Agendamento.status != 'Cancelado'
    ).all()

    intervalos = []
    for ag in ocupados:
        ini = horario_para_minutos(ag.horario)
        if ini is not None:
            dur = calcular_duracao_servicos_texto(ag.servico_nome, servicos_cadastrados)
            intervalos.append((ini, ini + dur))
    return intervalos


def intervalo_tem_conflito(inicio_min, duracao_min, intervalos_ocupados):
    """Verifica se [inicio_min, inicio_min + duracao_min) sobrepõe algum intervalo ocupado."""
    if inicio_min is None:
        return False
    fim_min = inicio_min + max(1, duracao_min)
    for ini_oc, fim_oc in intervalos_ocupados:
        if inicio_min < fim_oc and ini_oc < fim_min:
            return True
    return False


def obter_valor_agendamento(agendamento, mapa_servicos=None):
    """
    Retorna o valor personalizado do agendamento, se definido;
    caso contrário, soma os serviços a partir do cadastro ou do texto.
    """
    if getattr(agendamento, 'valor_personalizado', None) is not None:
        return float(agendamento.valor_personalizado)

    texto = (agendamento.servico_nome or '').strip()
    if not texto:
        return 0.0

    partes = [p.strip() for p in texto.split(' + ') if p.strip()]
    total = 0.0

    for parte in partes:
        nome_exato = parte.strip().lower()
        nome_sem_parenteses = re.sub(r'\s*\([^)]*\)\s*$', '', parte).strip().lower()

        if mapa_servicos and nome_exato in mapa_servicos and mapa_servicos[nome_exato] > 0:
            total += mapa_servicos[nome_exato]
        elif mapa_servicos and nome_sem_parenteses in mapa_servicos and mapa_servicos[nome_sem_parenteses] > 0:
            total += mapa_servicos[nome_sem_parenteses]
        else:
            total += extrair_valor_moeda(parte)

    return total


def salvar_imagem_validada(arquivo_storage, destino_sem_extensao):
    """
    Valida e regrava imagem usando Pillow, retornando extensao_final.
    Levanta ValueError se não for uma imagem válida e segura.
    """
    raw_bytes = arquivo_storage.read()
    if not raw_bytes:
        raise ValueError('Arquivo vazio.')

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img_check:
            img_check.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError('Imagem inválida ou corrompida.') from exc

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            fmt = (img.format or '').upper()
            mapa_formato = {
                'JPEG': ('jpg', 'JPEG'),
                'JPG': ('jpg', 'JPEG'),
                'PNG': ('png', 'PNG'),
                'WEBP': ('webp', 'WEBP'),
            }
            if fmt not in mapa_formato:
                raise ValueError('Formato de imagem não suportado.')

            ext_final, pil_format = mapa_formato[fmt]
            if pil_format == 'JPEG' and img.mode in ('RGBA', 'LA', 'P'):
                img = img.convert('RGB')

            caminho_final = f"{destino_sem_extensao}.{ext_final}"
            save_kwargs = {'quality': 88, 'optimize': True} if pil_format in ('JPEG', 'WEBP') else {'optimize': True}
            img.save(caminho_final, format=pil_format, **save_kwargs)
            return ext_final
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError('Falha ao processar imagem com segurança.') from exc


def interpretar_data_hora_agendamento(data_str, horario_str):
    """Tenta converter data e horário do agendamento em datetime."""
    data_iso = normalizar_data_iso(data_str)
    hora_limpa = (horario_str or '').strip()
    match_hora = re.search(r'(\d{1,2}):(\d{2})', hora_limpa)
    if not match_hora:
        return None
    hora_formatada = f"{int(match_hora.group(1)):02d}:{int(match_hora.group(2)):02d}"
    try:
        return datetime.strptime(f"{data_iso} {hora_formatada}", '%Y-%m-%d %H:%M')
    except ValueError:
        return None


def buscar_pendencia_aberta(nome, whatsapp):
    """Retorna um registro ContaReceber 'Em aberto' se nome ou telefone baterem."""
    fone_limpo = limpar_fone_br(whatsapp)
    nome_norm = normalizar_nome_cliente(nome)

    contas_abertas = ContaReceber.query.filter_by(status='Em aberto').all()
    for conta in contas_abertas:
        fone_conta = limpar_fone_br(conta.cliente_whatsapp)
        nome_conta = normalizar_nome_cliente(conta.cliente_nome)

        mesmo_fone = bool(fone_limpo and fone_conta and fone_limpo == fone_conta)
        mesmo_nome = bool(nome_norm and nome_conta and nome_norm == nome_conta)
        if mesmo_fone or mesmo_nome:
            return conta
    return None


def processar_contas_receber_admin():
    """Prepara lista de Contas a Receber, total a receber e alerta de vencidas."""
    hoje_str = datetime.now().strftime('%Y-%m-%d')
    contas = ContaReceber.query.order_by(
        ContaReceber.status.asc(),
        ContaReceber.data_prevista.asc(),
        ContaReceber.id.desc()
    ).all()

    total_a_receber = 0.0
    total_vencido = 0.0
    qtd_vencidos = 0
    itens = []

    for conta in contas:
        valor = float(conta.valor or 0.0)
        data_iso = normalizar_data_iso(conta.data_prevista)
        em_aberto = (conta.status or '').strip() == 'Em aberto'
        vencido = bool(em_aberto and data_iso and data_iso < hoje_str)

        if em_aberto:
            total_a_receber += valor
            if vencido:
                total_vencido += valor
                qtd_vencidos += 1

        msg_lembrete = (
            f"Olá {conta.cliente_nome}! Passando para lembrar sobre o valor pendente de "
            f"*{formatar_real_br(valor)}* com previsão para *{formatar_data_br(conta.data_prevista)}* "
            f"em *Thais Lima | Nail Designer* 💅✨."
        )

        itens.append({
            'obj': conta,
            'data_iso': data_iso,
            'valor_fmt': formatar_real_br(valor),
            'vencido': vencido,
            'wa_cobranca_url': montar_link_whatsapp(conta.cliente_whatsapp, msg_lembrete),
        })

    return {
        'contas_receber': itens,
        'total_a_receber_fmt': formatar_real_br(total_a_receber),
        'total_vencido_fmt': formatar_real_br(total_vencido),
        'qtd_contas_vencidas': qtd_vencidos,
    }


def calcular_metricas_e_alertas_admin(agendamentos, servicos, contas_receber=None):
    """Calcula atendidas, canceladas, fechamento semanal/mensal e alertas de 24h."""
    agora = datetime.now()
    inicio_semana = (agora - timedelta(days=agora.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    fim_semana = inicio_semana + timedelta(days=7)
    inicio_mes = agora.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if agora.month == 12:
        inicio_proximo_mes = agora.replace(year=agora.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        inicio_proximo_mes = agora.replace(month=agora.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)

    mapa_servicos = {s.nome.strip().lower(): extrair_valor_moeda(s.preco) for s in servicos}

    total_atendidas = 0
    total_canceladas = 0
    recebido_semana = 0.0
    recebido_mes = 0.0
    alertas_24h = {}
    valores_agendamentos = {}
    ids_agendamentos_pagos_em_conta = set()

    if contas_receber:
        for conta in contas_receber:
            if (conta.status or '').strip() == 'Pago':
                valor_pago = float(conta.valor or 0.0)
                dt_pag = interpretar_data_hora_agendamento(conta.data_pagamento, '12:00') or conta.criado_em
                if dt_pag:
                    if inicio_semana <= dt_pag < fim_semana:
                        recebido_semana += valor_pago
                    if inicio_mes <= dt_pag < inicio_proximo_mes:
                        recebido_mes += valor_pago
                if conta.agendamento_id:
                    ids_agendamentos_pagos_em_conta.add(conta.agendamento_id)

    for ag in agendamentos:
        status_norm = (ag.status or '').strip()
        dt_ag = interpretar_data_hora_agendamento(ag.data, ag.horario)
        valor = obter_valor_agendamento(ag, mapa_servicos)
        tem_valor_custom = getattr(ag, 'valor_personalizado', None) is not None
        valores_agendamentos[ag.id] = {
            'valor_num': valor,
            'valor_fmt': formatar_real_br(valor),
            'valor_custom': tem_valor_custom,
            'valor_custom_input': f"{valor:.2f}".replace('.', ',') if tem_valor_custom else '',
        }

        if status_norm == 'Concluido':
            total_atendidas += 1
            if ag.id not in ids_agendamentos_pagos_em_conta:
                data_ref = dt_ag or ag.criado_em
                if data_ref:
                    if inicio_semana <= data_ref < fim_semana:
                        recebido_semana += valor
                    if inicio_mes <= data_ref < inicio_proximo_mes:
                        recebido_mes += valor
        elif status_norm == 'Cancelado':
            total_canceladas += 1

        if status_norm not in ['Concluido', 'Cancelado', 'Aguardando Pagamento'] and dt_ag is not None:
            horas_restantes = (dt_ag - agora).total_seconds() / 3600.0
            if horas_restantes <= 24.0:
                msg_confirmar = (
                    f"Olá {ag.cliente_nome}! Passando para confirmar o seu atendimento em *Thais Lima | Nail Designer* 💅✨\n"
                    f"_Beleza em cada detalhe! Unhas impecáveis, cuidado e dedicação._\n\n"
                    f"• *Serviço(s):* {ag.servico_nome}\n"
                    f"• *Data:* {formatar_data_br(ag.data)}\n"
                    f"• *Horário:* {ag.horario}\n"
                    f"• *Local:* {ENDERECO_STUDIO}\n\n"
                    f"Podemos confirmar sua presença?"
                )
                msg_cancelar = (
                    f"Olá {ag.cliente_nome}! Tudo bem? Sobre o seu agendamento em *Thais Lima | Nail Designer*:\n\n"
                    f"• *Serviço(s):* {ag.servico_nome}\n"
                    f"• *Data:* {formatar_data_br(ag.data)}\n"
                    f"• *Horário:* {ag.horario}\n\n"
                    f"Precisaremos cancelar ou reagendar este horário. Me avise por aqui para combinarmos um novo momento!"
                )
                alertas_24h[ag.id] = {
                    'em_alerta': True,
                    'horas_restantes': round(horas_restantes, 1),
                    'wa_confirmar_url': montar_link_whatsapp(ag.cliente_whatsapp, msg_confirmar),
                    'wa_cancelar_url': montar_link_whatsapp(ag.cliente_whatsapp, msg_cancelar),
                }

    return {
        'total_atendidas': total_atendidas,
        'total_canceladas': total_canceladas,
        'recebido_semana': recebido_semana,
        'recebido_mes': recebido_mes,
        'recebido_semana_fmt': formatar_real_br(recebido_semana),
        'recebido_mes_fmt': formatar_real_br(recebido_mes),
        'alertas_24h': alertas_24h,
        'qtd_alertas_24h': len(alertas_24h),
        'valores_agendamentos': valores_agendamentos,
    }


# ================= MODELOS DO BANCO DE DADOS =================

class Servico(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(100), nullable=False)
    preco = db.Column(db.String(30), nullable=False)
    duracao = db.Column(db.String(30), nullable=False)


class Midia(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    titulo = db.Column(db.String(120), nullable=False)
    tipo = db.Column(db.String(10), nullable=False)  # 'foto' ou 'video'
    caminho = db.Column(db.String(255), nullable=False)  # Caminho relativo dentro de static/
    origem = db.Column(db.String(20), default='upload')  # 'inicial' ou 'upload'
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)


class Agendamento(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    cliente_nome = db.Column(db.String(100), nullable=False)
    cliente_whatsapp = db.Column(db.String(30), nullable=False)
    servico_nome = db.Column(db.String(300), nullable=False)
    data = db.Column(db.String(20), nullable=False)
    horario = db.Column(db.String(10), nullable=False)
    valor_personalizado = db.Column(db.Float, nullable=True)
    status = db.Column(db.String(20), default='Pendente')  # Pendente, Confirmado, Concluido, Cancelado, Aguardando Pagamento
    enviado_whatsapp = db.Column(db.Boolean, default=False)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)


class BloqueioHorario(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    data = db.Column(db.String(20), nullable=False)          # YYYY-MM-DD
    hora_inicio = db.Column(db.String(10), nullable=True)   # Ex: '17:00'
    hora_fim = db.Column(db.String(10), nullable=True)      # Ex: '19:00'
    horario = db.Column(db.String(20), nullable=False)       # Ex: '17:00-19:00' ou 'DIA_TODO'
    motivo = db.Column(db.String(120), nullable=True)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)


class ContaReceber(db.Model):
    __tablename__ = 'conta_receber'
    id = db.Column(db.Integer, primary_key=True)
    agendamento_id = db.Column(db.Integer, db.ForeignKey('agendamento.id'), nullable=True)
    cliente_nome = db.Column(db.String(120), nullable=False)
    cliente_whatsapp = db.Column(db.String(30), nullable=False)
    valor = db.Column(db.Float, nullable=False, default=0.0)
    data_prevista = db.Column(db.String(20), nullable=False)  # YYYY-MM-DD
    descricao = db.Column(db.String(200), nullable=True)
    status = db.Column(db.String(20), default='Em aberto')  # 'Em aberto' ou 'Pago'
    data_pagamento = db.Column(db.String(20), nullable=True)
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)


# ================= DECORATOR DE SEGURANÇA =================

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('admin_logado'):
            flash('Faça login para acessar o painel administrativo.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function


# ================= INICIALIZAÇÃO DOS DADOS =================

def garantir_colunas_schema():
    """Adiciona colunas novas em tabelas existentes de forma segura."""
    insp = inspect(db.engine)
    if 'agendamento' in insp.get_table_names():
        colunas = {col['name'] for col in insp.get_columns('agendamento')}
        if 'valor_personalizado' not in colunas:
            with db.engine.begin() as conn:
                conn.execute(text('ALTER TABLE agendamento ADD COLUMN valor_personalizado FLOAT'))


def inicializar_banco():
    db.create_all()
    garantir_colunas_schema()

    if Servico.query.count() == 0:
        servicos_iniciais = [
            Servico(nome='Alongamento em Fibra de Vidro', preco='R$ 150,00', duracao='2h30'),
            Servico(nome='Manutenção de Alongamento', preco='R$ 95,00', duracao='1h30'),
            Servico(nome='Banho de Gel', preco='R$ 85,00', duracao='1h30'),
            Servico(nome='Esmaltação em Gel', preco='R$ 60,00', duracao='1h00'),
            Servico(nome='Manicure & Pedicure Tradicional', preco='R$ 55,00', duracao='1h30'),
            Servico(nome='Nail Art / Decoração Especial', preco='R$ 25,00', duracao='30min'),
        ]
        db.session.bulk_save_objects(servicos_iniciais)

    if Midia.query.count() == 0:
        for i in range(1, 11):
            nome_arquivo = f"{i}.png"
            caminho_fisico = os.path.join(BASE_DIR, 'static', 'img', nome_arquivo)
            if os.path.exists(caminho_fisico):
                nova_midia = Midia(
                    titulo=f'Trabalho Exclusivo #{i}',
                    tipo='foto',
                    caminho=f'img/{nome_arquivo}',
                    origem='inicial'
                )
                db.session.add(nova_midia)

    db.session.commit()


with app.app_context():
    inicializar_banco()


# ================= ROTAS PÚBLICAS =================

@app.route('/')
def index():
    servicos = Servico.query.order_by(Servico.id.asc()).all()
    midias = Midia.query.order_by(Midia.id.desc()).all()

    agendamento_pendente_wa = None
    pendente_id = request.args.get('pendente_wa', type=int) or session.get('agendamento_pendente_wa_id')
    if pendente_id:
        ag = Agendamento.query.get(pendente_id)
        if ag and not ag.enviado_whatsapp and ag.status != 'Cancelado':
            mensagem_studio = (
                f"🌐 *AGENDAMENTO VIA SITE* — Thais Lima | Nail Designer\n"
                f"_Beleza em cada detalhe! Unhas impecáveis, cuidado e dedicação._\n\n"
                f"• *Origem:* Site Oficial (Agendamento Online)\n"
                f"• *Cliente:* {ag.cliente_nome}\n"
                f"• *WhatsApp:* {ag.cliente_whatsapp}\n"
                f"• *Serviço(s):* {ag.servico_nome}\n"
                f"• *Data:* {formatar_data_br(ag.data)}\n"
                f"• *Horário:* {ag.horario}\n"
                f"• *Local:* {ENDERECO_STUDIO}"
            )
            agendamento_pendente_wa = {
                'id': ag.id,
                'cliente_nome': ag.cliente_nome,
                'servico_nome': ag.servico_nome,
                'data': ag.data,
                'horario': ag.horario,
                'wa_url': montar_link_whatsapp(WHATSAPP_STUDIO, mensagem_studio)
            }
        else:
            session.pop('agendamento_pendente_wa_id', None)

    return render_template(
        'index.html',
        servicos=servicos,
        midias=midias,
        horarios=HORARIOS_PADRAO,
        whatsapp_studio=WHATSAPP_STUDIO,
        endereco_studio=ENDERECO_STUDIO,
        agendamento_pendente_wa=agendamento_pendente_wa
    )


@app.route('/api/horarios-disponiveis')
def horarios_disponiveis():
    data_raw = request.args.get('data', '').strip()
    if not data_raw:
        return jsonify({
            'folga': False,
            'mensagem': 'Selecione uma data para ver os horários livres e ocupados.',
            'horarios': [{'hora': h, 'disponivel': True} for h in HORARIOS_PADRAO]
        })

    data_iso = normalizar_data_iso(data_raw)
    dia_folga = verificar_folga(data_iso)
    if dia_folga:
        return jsonify({
            'data': data_iso,
            'folga': True,
            'mensagem': f'Thais Lima | Nail Designer está em folga na {dia_folga}. Atendimento de terça a sábado.',
            'horarios': []
        })

    servicos_cadastrados = Servico.query.order_by(Servico.id.asc()).all()
    intervalos_ocupados = calcular_intervalos_ocupados(data_raw, data_iso, servicos_cadastrados)
    servicos_query = request.args.get('servicos', '').strip()
    duracao_desejada = calcular_duracao_servicos_texto(servicos_query, servicos_cadastrados) if servicos_query else 1

    lista = []
    for h in HORARIOS_PADRAO:
        ini_slot = horario_para_minutos(h)
        conflito_agenda = intervalo_tem_conflito(ini_slot, duracao_desejada, intervalos_ocupados)
        bloqueado_manual = verificar_bloqueio(data_iso, h) is not None
        lista.append({
            'hora': h,
            'disponivel': (not conflito_agenda) and (not bloqueado_manual)
        })
    return jsonify({
        'data': data_iso,
        'folga': False,
        'mensagem': '',
        'horarios': lista
    })


@app.route('/agendar', methods=['POST'])
def agendar():
    nome = request.form.get('cliente_nome', '').strip()
    whatsapp = request.form.get('cliente_whatsapp', '').strip()
    servicos_cadastrados = Servico.query.order_by(Servico.id.asc()).all()
    servico = resolver_servicos_selecionados(request.form, servicos_cadastrados)
    data = request.form.get('data', '').strip()
    horario = request.form.get('horario', '').strip()

    if not all([nome, whatsapp, servico, data, horario]):
        flash('Por favor, preencha todos os campos e escolha pelo menos um serviço.', 'danger')
        return redirect(url_for('index') + '#mensagens-sistema')

    pendencia = buscar_pendencia_aberta(nome, whatsapp)
    if pendencia:
        valor_fmt = formatar_real_br(float(pendencia.valor or 0.0))
        flash(
            f'Oi, {nome}! Que bom ter você por aqui. 💅✨ Antes de confirmarmos um novo horário online, '
            f'notamos que ficou um acerto em aberto de {valor_fmt} (previsto para {formatar_data_br(pendencia.data_prevista)}). '
            f'Chama a Thais no WhatsApp para combinarmos direitinho e já deixarmos sua agenda liberada!',
            'info'
        )
        return redirect(url_for('index') + '#mensagens-sistema')

    if not data_valida_agendamento(data):
        flash('Informe uma data válida com ano completo (ex: 09/12/2026).', 'warning')
        return redirect(url_for('index') + '#mensagens-sistema')

    dia_folga = verificar_folga(data)
    if dia_folga:
        flash(f'Não há atendimento na {dia_folga} (folga). Escolha um dia de terça a sábado!', 'warning')
        return redirect(url_for('index') + '#mensagens-sistema')

    data_iso = normalizar_data_iso(data)
    intervalos_ocupados = calcular_intervalos_ocupados(data, data_iso, servicos_cadastrados)
    inicio_novo = horario_para_minutos(horario)
    duracao_nova = calcular_duracao_servicos_texto(servico, servicos_cadastrados)

    if intervalo_tem_conflito(inicio_novo, duracao_nova, intervalos_ocupados):
        flash(
            f'O horário das {horario} no dia {formatar_data_br(data)} entra em conflito com outro atendimento em andamento '
            f'(duração estimada de {duracao_nova} min). Escolha outro horário!',
            'warning'
        )
        return redirect(url_for('index') + '#mensagens-sistema')

    bloqueio = verificar_bloqueio(data_iso, horario)
    if bloqueio:
        motivo_texto = f" ({bloqueio.motivo})" if bloqueio.motivo else ""
        flash(f'O horário das {horario} no dia {formatar_data_br(data)} está indisponível{motivo_texto}. Escolha outro horário!', 'warning')
        return redirect(url_for('index') + '#mensagens-sistema')

    novo = Agendamento(
        cliente_nome=nome,
        cliente_whatsapp=whatsapp,
        servico_nome=servico,
        data=data_iso,
        horario=horario,
        enviado_whatsapp=False
    )
    db.session.add(novo)
    db.session.commit()

    session['agendamento_pendente_wa_id'] = novo.id
    return redirect(url_for('index', pendente_wa=novo.id) + '#agendamento')


@app.route('/agendamento/<int:agendamento_id>/concluir-whatsapp', methods=['POST'])
def concluir_whatsapp_agendamento(agendamento_id):
    ag = Agendamento.query.get_or_404(agendamento_id)
    ag.enviado_whatsapp = True
    db.session.commit()
    session.pop('agendamento_pendente_wa_id', None)
    flash('Etapa de envio no WhatsApp concluída! Seu agendamento foi registrado.', 'success')
    return jsonify({'ok': True})


# ================= ROTAS DE AUTENTICAÇÃO E ADMIN =================

@app.route('/login', methods=['GET', 'POST'])
@limiter.limit("10 per minute; 30 per hour", methods=['POST'])
def login():
    if session.get('admin_logado'):
        return redirect(url_for('admin'))

    if request.method == 'POST':
        usuario = request.form.get('usuario', '').strip()
        senha = request.form.get('senha', '')

        if usuario == ADMIN_USER and senha:
            try:
                if ph.verify(ADMIN_HASH, senha):
                    session.clear()
                    session['admin_logado'] = True
                    session.permanent = True
                    flash('Bem-vinda de volta, Thais!', 'success')
                    return redirect(url_for('admin'))
            except VerifyMismatchError:
                pass

        flash('Usuário ou senha incorretos.', 'danger')

    return render_template('login.html', endereco_studio=ENDERECO_STUDIO)


@app.errorhandler(429)
def tratar_rate_limit(e):
    flash('Muitas tentativas em sequência. Aguarde alguns instantes antes de tentar novamente.', 'warning')
    if request.path.startswith('/login'):
        return render_template('login.html', endereco_studio=ENDERECO_STUDIO), 429
    return redirect(url_for('index') + '#mensagens-sistema'), 429


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    flash('Você saiu do painel administrativo.', 'info')
    return redirect(url_for('index'))


@app.route('/admin')
@login_required
def admin():
    todos_agendamentos = Agendamento.query.order_by(Agendamento.data.asc(), Agendamento.horario.asc()).all()
    agendamentos = (
        Agendamento.query
        .filter(Agendamento.status.notin_(['Concluido', 'Aguardando Pagamento']))
        .order_by(Agendamento.data.asc(), Agendamento.horario.asc())
        .all()
    )
    agendamentos_concluidos = (
        Agendamento.query
        .filter(Agendamento.status == 'Concluido')
        .order_by(Agendamento.data.desc(), Agendamento.horario.desc())
        .all()
    )
    abrir_concluidos = request.args.get('abrir_concluidos', '').strip() in ('1', 'true', 'sim')
    midias = Midia.query.order_by(Midia.id.desc()).all()
    servicos = Servico.query.order_by(Servico.id.asc()).all()
    bloqueios = BloqueioHorario.query.order_by(BloqueioHorario.data.asc(), BloqueioHorario.horario.asc()).all()
    todas_contas = ContaReceber.query.all()
    whatsapp_confirmacao_url = session.pop('whatsapp_confirmacao_url', None)
    whatsapp_confirmacao_cliente = session.pop('whatsapp_confirmacao_cliente', None)
    metricas = calcular_metricas_e_alertas_admin(todos_agendamentos, servicos, todas_contas)
    contas_info = processar_contas_receber_admin()

    mapa_servicos_cal = {s.nome.strip().lower(): extrair_valor_moeda(s.preco) for s in servicos}
    valores_cal = metricas.get('valores_agendamentos', {})
    agendamentos_calendario_json = []

    for ag in todos_agendamentos:
        data_iso = normalizar_data_iso(ag.data) or (ag.data or '').strip()
        val_info = valores_cal.get(ag.id)
        if val_info:
            valor_fmt = val_info.get('valor_fmt', 'R$ 0,00')
            valor_custom_input = val_info.get('valor_custom_input', '')
        else:
            valor_fmt = formatar_real_br(obter_valor_agendamento(ag, mapa_servicos_cal))
            valor_custom_input = ''

        agendamentos_calendario_json.append({
            'id': ag.id,
            'cliente_nome': ag.cliente_nome or '',
            'cliente_whatsapp': ag.cliente_whatsapp or '',
            'servico_nome': ag.servico_nome or '',
            'data': data_iso,
            'horario': (ag.horario or '').strip(),
            'status': (ag.status or 'Pendente').strip(),
            'valor_fmt': valor_fmt,
            'valor_custom_input': valor_custom_input,
            'editar_valor_url': url_for('editar_valor_agendamento', agendamento_id=ag.id),
            'editar_detalhes_url': url_for('editar_detalhes_agendamento', agendamento_id=ag.id),
            'excluir_url': url_for('excluir_agendamento', agendamento_id=ag.id),
        })

    return render_template(
        'admin.html',
        agendamentos_calendario_json=agendamentos_calendario_json,
        agendamentos=agendamentos,
        agendamentos_concluidos=agendamentos_concluidos,
        abrir_concluidos=abrir_concluidos,
        midias=midias,
        servicos=servicos,
        bloqueios=bloqueios,
        horarios=HORARIOS_PADRAO,
        horarios_bloqueio=HORARIOS_BLOQUEIO,
        endereco_studio=ENDERECO_STUDIO,
        whatsapp_confirmacao_url=whatsapp_confirmacao_url,
        whatsapp_confirmacao_cliente=whatsapp_confirmacao_cliente,
        **metricas,
        **contas_info
    )


@app.route('/admin/agendamento/<int:agendamento_id>/editar-valor', methods=['POST'])
@login_required
def editar_valor_agendamento(agendamento_id):
    agendamento = Agendamento.query.get_or_404(agendamento_id)
    valor_raw = (request.form.get('valor_personalizado') or '').strip()
    voltar_concluidos = (request.form.get('voltar_concluidos') or '').strip() in ('1', 'true', 'sim')
    destino = url_for('admin', abrir_concluidos=1) if voltar_concluidos else url_for('admin')

    if not valor_raw:
        agendamento.valor_personalizado = None
        db.session.commit()
        flash(
            f'Valor personalizado removido para {agendamento.cliente_nome}; '
            f'voltou ao valor padrão do serviço.',
            'info'
        )
        return redirect(destino)

    novo_valor = extrair_valor_moeda(valor_raw)
    if novo_valor <= 0:
        flash(
            'Informe um valor maior que zero (ex: 120,00) ou deixe em branco para usar o valor padrão.',
            'warning'
        )
        return redirect(destino)

    agendamento.valor_personalizado = novo_valor
    db.session.commit()
    flash(
        f'Valor do atendimento de {agendamento.cliente_nome} atualizado para {formatar_real_br(novo_valor)}!',
        'success'
    )
    return redirect(destino)


@app.route('/admin/agendamento/<int:agendamento_id>/editar-detalhes', methods=['POST'])
@login_required
def editar_detalhes_agendamento(agendamento_id):
    """Permite editar serviço, data, horário, valor ou status de um atendimento (incluindo concluídos)."""
    agendamento = Agendamento.query.get_or_404(agendamento_id)
    voltar_concluidos = (request.form.get('voltar_concluidos') or '').strip() in ('1', 'true', 'sim')

    servicos_cadastrados = Servico.query.order_by(Servico.id.asc()).all()
    servico_novo = resolver_servicos_selecionados(request.form, servicos_cadastrados)
    data_raw = (request.form.get('data') or '').strip()
    horario_novo = (request.form.get('horario') or '').strip()
    status_novo = (request.form.get('status') or '').strip()
    valor_raw = request.form.get('valor_personalizado')

    if servico_novo:
        agendamento.servico_nome = servico_novo

    if data_raw:
        if not data_valida_agendamento(data_raw):
            flash('Informe uma data válida com ano completo (ex: 11/12/2026).', 'warning')
            return redirect(url_for('admin', abrir_concluidos=1) if voltar_concluidos else url_for('admin'))
        agendamento.data = normalizar_data_iso(data_raw)

    if horario_novo:
        agendamento.horario = horario_novo

    if valor_raw is not None:
        valor_limpo = valor_raw.strip()
        if not valor_limpo:
            agendamento.valor_personalizado = None
        else:
            novo_valor = extrair_valor_moeda(valor_limpo)
            if novo_valor <= 0:
                flash('Informe um valor maior que zero ou deixe em branco para usar o valor padrão.', 'warning')
                return redirect(url_for('admin', abrir_concluidos=1) if voltar_concluidos else url_for('admin'))
            agendamento.valor_personalizado = novo_valor

    if status_novo in ['Pendente', 'Confirmado', 'Concluido', 'Cancelado', 'Aguardando Pagamento']:
        agendamento.status = status_novo

    db.session.commit()
    flash(f'Atendimento de {agendamento.cliente_nome} atualizado com sucesso!', 'success')

    manter_modal = voltar_concluidos and agendamento.status == 'Concluido'
    return redirect(url_for('admin', abrir_concluidos=1) if manter_modal else url_for('admin'))


@app.route('/admin/agendamento/<int:agendamento_id>/excluir', methods=['POST'])
@login_required
def excluir_agendamento(agendamento_id):
    agendamento = Agendamento.query.get_or_404(agendamento_id)
    ContaReceber.query.filter_by(agendamento_id=agendamento.id).delete(synchronize_session=False)
    db.session.delete(agendamento)
    db.session.commit()
    flash(f'Agendamento de {agendamento.cliente_nome} excluído com sucesso.', 'info')
    return redirect(url_for('admin'))


@app.route('/admin/contas-receber/adicionar', methods=['POST'])
@login_required
def adicionar_conta_receber():
    agendamento_id_raw = request.form.get('agendamento_id', '').strip()
    agendamento = None
    if agendamento_id_raw.isdigit():
        agendamento = Agendamento.query.get(int(agendamento_id_raw))

    nome = request.form.get('cliente_nome', '').strip()
    whatsapp = request.form.get('cliente_whatsapp', '').strip()
    valor_raw = request.form.get('valor', '').strip()
    data_prevista = normalizar_data_iso(request.form.get('data_prevista', '').strip())
    descricao = request.form.get('descricao', '').strip()

    if agendamento:
        if not nome:
            nome = agendamento.cliente_nome
        if not whatsapp:
            whatsapp = agendamento.cliente_whatsapp
        if not descricao:
            descricao = f"{agendamento.servico_nome} ({formatar_data_br(agendamento.data)} {agendamento.horario})"

    valor = extrair_valor_moeda(valor_raw)
    if valor <= 0 and agendamento:
        servicos_cadastrados = Servico.query.order_by(Servico.id.asc()).all()
        mapa_servicos = {s.nome.strip().lower(): extrair_valor_moeda(s.preco) for s in servicos_cadastrados}
        valor = obter_valor_agendamento(agendamento, mapa_servicos)

    if not all([nome, whatsapp, data_prevista]) or valor <= 0:
        flash('Preencha nome, telefone/WhatsApp, valor maior que zero e data prevista de pagamento.', 'danger')
        return redirect(url_for('admin'))

    nova_conta = ContaReceber(
        agendamento_id=agendamento.id if agendamento else None,
        cliente_nome=nome,
        cliente_whatsapp=whatsapp,
        valor=valor,
        data_prevista=data_prevista,
        descricao=descricao,
        status='Em aberto'
    )
    db.session.add(nova_conta)

    if agendamento and agendamento.status != 'Concluido':
        agendamento.status = 'Aguardando Pagamento'

    db.session.commit()
    flash(f'Lançado em Contas a Receber para {nome} ({formatar_real_br(valor)}).', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/contas-receber/pagar/<int:conta_id>', methods=['POST'])
@login_required
def pagar_conta_receber(conta_id):
    conta = ContaReceber.query.get_or_404(conta_id)
    conta.status = 'Pago'
    conta.data_pagamento = datetime.now().strftime('%Y-%m-%d')
    db.session.commit()
    flash(f'Pendência de {conta.cliente_nome} marcada como Paga! Novos agendamentos liberados.', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/contas-receber/excluir/<int:conta_id>', methods=['POST'])
@login_required
def excluir_conta_receber(conta_id):
    conta = ContaReceber.query.get_or_404(conta_id)
    db.session.delete(conta)
    db.session.commit()
    flash('Registro de Contas a Receber removido.', 'info')
    return redirect(url_for('admin'))


@app.route('/admin/bloqueio/adicionar', methods=['POST'])
@login_required
def adicionar_bloqueio():
    data_raw = request.form.get('data', '').strip()
    hora_inicio = request.form.get('hora_inicio', '').strip()
    hora_fim = request.form.get('hora_fim', '').strip()
    motivo = request.form.get('motivo', '').strip()

    if not data_raw or not hora_inicio or not hora_fim:
        flash('Selecione a data e os horários de início e término do bloqueio.', 'danger')
        return redirect(url_for('admin'))

    if not data_valida_agendamento(data_raw):
        flash('Informe uma data válida com ano completo (ex: 09/12/2026).', 'warning')
        return redirect(url_for('admin'))

    if hora_inicio not in HORARIOS_BLOQUEIO or hora_fim not in HORARIOS_BLOQUEIO:
        flash('Os horários de bloqueio devem estar entre 07:00 e 19:00.', 'danger')
        return redirect(url_for('admin'))

    min_ini = horario_para_minutos(hora_inicio)
    min_fim = horario_para_minutos(hora_fim)
    if min_ini is None or min_fim is None or min_fim <= min_ini:
        flash('O horário de término deve ser maior que o horário de início.', 'warning')
        return redirect(url_for('admin'))

    data_iso = normalizar_data_iso(data_raw)
    bloqueios_dia = BloqueioHorario.query.filter_by(data=data_iso).all()
    for b in bloqueios_dia:
        if getattr(b, 'horario', None) == 'DIA_TODO':
            flash('Esse dia já está bloqueado por inteiro.', 'warning')
            return redirect(url_for('admin'))
        b_ini = horario_para_minutos(getattr(b, 'hora_inicio', None) or getattr(b, 'horario', None))
        b_fim = horario_para_minutos(getattr(b, 'hora_fim', None))
        if b_ini is not None and b_fim is not None:
            if min_ini < b_fim and min_fim > b_ini:
                flash(
                    f'Já existe um bloqueio nesse dia entre {b.hora_inicio} e {b.hora_fim}.',
                    'warning'
                )
                return redirect(url_for('admin'))

    novo = BloqueioHorario(
        data=data_iso,
        hora_inicio=hora_inicio,
        hora_fim=hora_fim,
        horario=f"{hora_inicio}-{hora_fim}",
        motivo=motivo or 'Indisponível'
    )
    db.session.add(novo)
    db.session.commit()
    flash(
        f'Bloqueio adicionado para {formatar_data_br(data_iso)} das {hora_inicio} às {hora_fim}!',
        'success'
    )
    return redirect(url_for('admin'))


@app.route('/admin/bloqueio/excluir/<int:bloqueio_id>', methods=['POST'])
@login_required
def excluir_bloqueio(bloqueio_id):
    bloqueio = BloqueioHorario.query.get_or_404(bloqueio_id)
    db.session.delete(bloqueio)
    db.session.commit()
    flash('Bloqueio removido! O horário voltou a ficar disponível.', 'info')
    return redirect(url_for('admin'))


@app.route('/admin/upload', methods=['POST'])
@login_required
def admin_upload():
    titulo = request.form.get('titulo', '').strip() or 'Trabalho Thais Lima | Nail Designer'
    arquivo = request.files.get('arquivo')

    if not arquivo or arquivo.filename == '':
        flash('Selecione uma foto ou vídeo para enviar.', 'danger')
        return redirect(url_for('admin'))

    ext = arquivo.filename.rsplit('.', 1)[-1].lower() if '.' in arquivo.filename else ''
    id_arquivo = uuid.uuid4().hex

    if ext in ALLOWED_IMAGES:
        destino_sem_ext = os.path.join(UPLOAD_FOTOS, id_arquivo)
        try:
            ext_validada = salvar_imagem_validada(arquivo, destino_sem_ext)
        except ValueError as exc:
            flash(str(exc), 'danger')
            return redirect(url_for('admin'))

        nome_unico = f"{id_arquivo}.{ext_validada}"
        caminho_relativo = f"uploads/fotos/{nome_unico}"
        tipo = 'foto'
    elif ext in ALLOWED_VIDEOS:
        if not (arquivo.mimetype or '').startswith('video/'):
            flash('Vídeo inválido.', 'danger')
            return redirect(url_for('admin'))
        nome_unico = f"{id_arquivo}.{ext}"
        destino = os.path.join(UPLOAD_VIDEOS, nome_unico)
        arquivo.save(destino)
        caminho_relativo = f"uploads/videos/{nome_unico}"
        tipo = 'video'
    else:
        flash('Formato inválido! Envie imagens (PNG, JPG, WEBP) ou vídeos (MP4, MOV, WEBM).', 'danger')
        return redirect(url_for('admin'))

    nova_midia = Midia(titulo=titulo, tipo=tipo, caminho=caminho_relativo, origem='upload')
    db.session.add(nova_midia)
    db.session.commit()

    flash('Publicação adicionada com sucesso ao site público!', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/midia/excluir/<int:midia_id>', methods=['POST'])
@login_required
def excluir_midia(midia_id):
    midia = Midia.query.get_or_404(midia_id)

    if midia.origem == 'upload':
        caminho_fisico = os.path.join(BASE_DIR, 'static', midia.caminho.replace('/', os.sep))
        if os.path.exists(caminho_fisico):
            os.remove(caminho_fisico)

    db.session.delete(midia)
    db.session.commit()
    flash('Mídia removida da galeria.', 'info')
    return redirect(url_for('admin'))


@app.route('/admin/agendamento/adicionar', methods=['POST'])
@login_required
def admin_adicionar_agendamento():
    nome = request.form.get('cliente_nome', '').strip()
    whatsapp = request.form.get('cliente_whatsapp', '').strip()
    servicos_cadastrados = Servico.query.order_by(Servico.id.asc()).all()
    servico = resolver_servicos_selecionados(request.form, servicos_cadastrados)
    data = request.form.get('data', '').strip()
    horario = request.form.get('horario', '').strip()
    status_inicial = request.form.get('status', 'Confirmado').strip()

    if status_inicial not in ['Pendente', 'Confirmado']:
        status_inicial = 'Confirmado'

    if not all([nome, whatsapp, servico, data, horario]):
        flash('Preencha nome, WhatsApp, pelo menos um serviço, data e horário para lançar o agendamento.', 'danger')
        return redirect(url_for('admin'))

    if not data_valida_agendamento(data):
        flash('Informe uma data válida com ano completo (ex: 09/12/2026).', 'warning')
        return redirect(url_for('admin'))

    data_iso = normalizar_data_iso(data)

    intervalos_ocupados = calcular_intervalos_ocupados(data, data_iso, servicos_cadastrados)
    inicio_novo = horario_para_minutos(horario)
    duracao_nova = calcular_duracao_servicos_texto(servico, servicos_cadastrados)

    if intervalo_tem_conflito(inicio_novo, duracao_nova, intervalos_ocupados):
        flash(
            f'Atenção: o horário das {horario} no dia {formatar_data_br(data_iso)} (duração de {duracao_nova} min) '
            f'sobrepõe outro atendimento ativo no mesmo dia.',
            'warning'
        )
        return redirect(url_for('admin'))

    novo = Agendamento(
        cliente_nome=nome,
        cliente_whatsapp=whatsapp,
        servico_nome=servico,
        data=data_iso,
        horario=horario,
        status=status_inicial,
        enviado_whatsapp=True
    )
    db.session.add(novo)
    db.session.commit()

    dia_folga = verificar_folga(data_iso)
    aviso_extra = f' (lançado em dia de folga: {dia_folga})' if dia_folga else ''
    flash(f'Agendamento de {nome} lançado para {formatar_data_br(data_iso)} às {horario}{aviso_extra}!', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/agendamento/<int:agendamento_id>/<string:novo_status>', methods=['POST'])
@login_required
def atualizar_agendamento(agendamento_id, novo_status):
    if novo_status not in ['Confirmado', 'Concluido', 'Cancelado']:
        return redirect(url_for('admin'))

    agendamento = Agendamento.query.get_or_404(agendamento_id)
    agendamento.status = novo_status
    db.session.commit()

    if novo_status == 'Confirmado':
        mensagem_cliente = (
            f"Olá {agendamento.cliente_nome}! Seu agendamento via site em *Thais Lima | Nail Designer* está *CONFIRMADO*! 💅✨\n"
            f"_Beleza em cada detalhe! Unhas impecáveis, cuidado e dedicação._\n\n"
            f"• *Serviço(s):* {agendamento.servico_nome}\n"
            f"• *Data:* {formatar_data_br(agendamento.data)}\n"
            f"• *Horário:* {agendamento.horario}\n"
            f"• *Local:* {ENDERECO_STUDIO}\n\n"
            f"Qualquer dúvida, estamos à disposição!"
        )
        link_cliente = montar_link_whatsapp(agendamento.cliente_whatsapp, mensagem_cliente)
        if link_cliente:
            session['whatsapp_confirmacao_url'] = link_cliente
            session['whatsapp_confirmacao_cliente'] = agendamento.cliente_nome
        flash(f'Agendamento de {agendamento.cliente_nome} confirmado! Envie a confirmação no WhatsApp.', 'success')
    else:
        flash(f'Agendamento atualizado para {novo_status}.', 'success')

    return redirect(url_for('admin'))


# ================= ROTAS DE SERVIÇOS (ADMIN) =================

@app.route('/admin/servico/adicionar', methods=['POST'])
@login_required
def adicionar_servico():
    nome = request.form.get('nome', '').strip()
    preco = request.form.get('preco', '').strip()
    duracao = request.form.get('duracao', '').strip()

    if not all([nome, preco, duracao]):
        flash('Preencha nome, valor e duração do serviço.', 'danger')
        return redirect(url_for('admin'))

    novo = Servico(nome=nome, preco=preco, duracao=duracao)
    db.session.add(novo)
    db.session.commit()
    flash('Novo serviço adicionado ao catálogo!', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/servico/editar/<int:servico_id>', methods=['POST'])
@login_required
def editar_servico(servico_id):
    servico = Servico.query.get_or_404(servico_id)
    nome = request.form.get('nome', '').strip()
    preco = request.form.get('preco', '').strip()
    duracao = request.form.get('duracao', '').strip()

    if all([nome, preco, duracao]):
        servico.nome = nome
        servico.preco = preco
        servico.duracao = duracao
        db.session.commit()
        flash(f'Serviço "{servico.nome}" atualizado com sucesso!', 'success')
    else:
        flash('Nome, valor e duração são obrigatórios para salvar.', 'danger')

    return redirect(url_for('admin'))


@app.route('/admin/servico/excluir/<int:servico_id>', methods=['POST'])
@login_required
def excluir_servico(servico_id):
    servico = Servico.query.get_or_404(servico_id)
    db.session.delete(servico)
    db.session.commit()
    flash('Serviço removido do catálogo.', 'info')
    return redirect(url_for('admin'))


if __name__ == '__main__':
    with app.app_context():
        inicializar_banco()
    app.run(debug=os.getenv('FLASK_DEBUG', 'false').lower() == 'true')