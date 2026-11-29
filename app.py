import os
import uuid
from urllib.parse import quote
from datetime import datetime
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify
from flask_sqlalchemy import SQLAlchemy
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'chave-padrao-segura')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///database.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # Limite de 50MB para vídeos

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_FOTOS = os.path.join(BASE_DIR, 'static', 'uploads', 'fotos')
UPLOAD_VIDEOS = os.path.join(BASE_DIR, 'static', 'uploads', 'videos')

os.makedirs(UPLOAD_FOTOS, exist_ok=True)
os.makedirs(UPLOAD_VIDEOS, exist_ok=True)

ALLOWED_IMAGES = {'png', 'jpg', 'jpeg', 'webp'}
ALLOWED_VIDEOS = {'mp4', 'mov', 'webm'}
HORARIOS_PADRAO = ['09:00', '10:30', '13:00', '14:30', '16:00', '17:30', '19:00']

db = SQLAlchemy(app)
ph = PasswordHasher()

# Credenciais e dados do Studio
ADMIN_USER = os.getenv('ADMIN_USER', 'Thaislima')
ADMIN_HASH = ph.hash(os.getenv('ADMIN_PASS', 'Thais@2026'))
WHATSAPP_STUDIO = os.getenv('WHATSAPP_STUDIO', '5531992347782')
ENDERECO_STUDIO = os.getenv('ENDERECO_STUDIO', 'São Caetano, Betim - MG')


# ================= FUNÇÕES AUXILIARES =================

def limpar_fone_br(fone):
    digitos = ''.join(ch for ch in (fone or '') if ch.isdigit())
    if not digitos:
        return ''
    if not digitos.startswith('55'):
        digitos = '55' + digitos
    return digitos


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
    servico_nome = db.Column(db.String(100), nullable=False)
    data = db.Column(db.String(20), nullable=False)
    horario = db.Column(db.String(10), nullable=False)
    status = db.Column(db.String(20), default='Pendente')  # Pendente, Confirmado, Concluido, Cancelado
    enviado_whatsapp = db.Column(db.Boolean, default=False)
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

def inicializar_banco():
    db.create_all()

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
                f"🌐 *AGENDAMENTO VIA SITE* — Studio Thais Art Nails\n\n"
                f"• *Origem:* Site Oficial (Agendamento Online)\n"
                f"• *Cliente:* {ag.cliente_nome}\n"
                f"• *WhatsApp:* {ag.cliente_whatsapp}\n"
                f"• *Serviço:* {ag.servico_nome}\n"
                f"• *Data:* {ag.data}\n"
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
            'mensagem': f'O Studio Thais Art Nails está em folga na {dia_folga}. Atendimento de terça a sábado.',
            'horarios': []
        })

    ocupados = Agendamento.query.filter(
        Agendamento.data.in_([data_raw, data_iso]),
        Agendamento.status != 'Cancelado'
    ).all()
    horas_ocupadas = {ag.horario for ag in ocupados}

    lista = [
        {'hora': h, 'disponivel': h not in horas_ocupadas}
        for h in HORARIOS_PADRAO
    ]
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
    servico = request.form.get('servico_nome', '').strip()
    data = request.form.get('data', '').strip()
    horario = request.form.get('horario', '').strip()

    if not all([nome, whatsapp, servico, data, horario]):
        flash('Por favor, preencha todos os campos do agendamento.', 'danger')
        return redirect(url_for('index') + '#agendamento')

    if not data_valida_agendamento(data):
        flash('Informe uma data válida com ano completo (ex: 03/12/2026).', 'warning')
        return redirect(url_for('index') + '#agendamento')

    dia_folga = verificar_folga(data)
    if dia_folga:
        flash(f'Não há atendimento na {dia_folga} (folga do Studio). Escolha um dia de terça a sábado!', 'warning')
        return redirect(url_for('index') + '#agendamento')

    data_iso = normalizar_data_iso(data)
    ocupado = Agendamento.query.filter(
        Agendamento.data.in_([data, data_iso]),
        Agendamento.horario == horario,
        Agendamento.status != 'Cancelado'
    ).first()

    if ocupado:
        flash(f'O horário das {horario} no dia {data} já está reservado. Escolha outro horário!', 'warning')
        return redirect(url_for('index') + '#agendamento')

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
def login():
    if session.get('admin_logado'):
        return redirect(url_for('admin'))

    if request.method == 'POST':
        usuario = request.form.get('usuario', '').strip()
        senha = request.form.get('senha', '')

        if usuario == ADMIN_USER:
            try:
                if ph.verify(ADMIN_HASH, senha):
                    session['admin_logado'] = True
                    flash('Bem-vinda de volta, Thais!', 'success')
                    return redirect(url_for('admin'))
            except VerifyMismatchError:
                pass

        flash('Usuário ou senha incorretos.', 'danger')

    return render_template('login.html', endereco_studio=ENDERECO_STUDIO)


@app.route('/logout')
def logout():
    session.pop('admin_logado', None)
    flash('Você saiu do painel administrativo.', 'info')
    return redirect(url_for('index'))


@app.route('/admin')
@login_required
def admin():
    agendamentos = Agendamento.query.order_by(Agendamento.data.asc(), Agendamento.horario.asc()).all()
    midias = Midia.query.order_by(Midia.id.desc()).all()
    servicos = Servico.query.order_by(Servico.id.asc()).all()
    whatsapp_confirmacao_url = session.pop('whatsapp_confirmacao_url', None)
    whatsapp_confirmacao_cliente = session.pop('whatsapp_confirmacao_cliente', None)

    return render_template(
        'admin.html',
        agendamentos=agendamentos,
        midias=midias,
        servicos=servicos,
        endereco_studio=ENDERECO_STUDIO,
        whatsapp_confirmacao_url=whatsapp_confirmacao_url,
        whatsapp_confirmacao_cliente=whatsapp_confirmacao_cliente
    )


@app.route('/admin/upload', methods=['POST'])
@login_required
def admin_upload():
    titulo = request.form.get('titulo', '').strip() or 'Trabalho Studio Thais Art Nails'
    arquivo = request.files.get('arquivo')

    if not arquivo or arquivo.filename == '':
        flash('Selecione uma foto ou vídeo para enviar.', 'danger')
        return redirect(url_for('admin'))

    ext = arquivo.filename.rsplit('.', 1)[-1].lower() if '.' in arquivo.filename else ''
    nome_unico = f"{uuid.uuid4().hex}.{ext}"

    if ext in ALLOWED_IMAGES:
        destino = os.path.join(UPLOAD_FOTOS, nome_unico)
        arquivo.save(destino)
        caminho_relativo = f"uploads/fotos/{nome_unico}"
        tipo = 'foto'
    elif ext in ALLOWED_VIDEOS:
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
            f"Olá {agendamento.cliente_nome}! Seu agendamento via site no *Studio Thais Art Nails* está *CONFIRMADO*! 💅✨\n\n"
            f"• *Serviço:* {agendamento.servico_nome}\n"
            f"• *Data:* {agendamento.data}\n"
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
    app.run(debug=True)