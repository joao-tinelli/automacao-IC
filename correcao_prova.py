"""
Automação de Correção de Prova v2 — Python
==========================================
Equivalente ao workflow n8n: Automacao_Correcao_Prova_v2.json

Dependências:
    pip install google-api-python-client google-auth-httplib2 google-auth-oauthlib \
                google-generativeai

Configuração:
    1. Crie um projeto no Google Cloud Console e ative as APIs:
       - Google Drive API
       - Google Sheets API
       - Gmail API
       - Generative Language API (Gemini)
    2. Baixe as credenciais OAuth2 como 'credentials.json' na mesma pasta.
    3. Ajuste as constantes da seção CONFIG abaixo.
    4. Na primeira execução, uma janela do browser abrirá para autorização OAuth.
"""

import base64
import io
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from google import genai
from google.genai import types
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload

# ---------------------------------------------------------------------------
# CONFIGURAÇÕES — alterar apenas esta seção
# ---------------------------------------------------------------------------
CONFIG = {
    # Gabarito oficial (equivalente ao nó "Definir Configurações")
    "gabarito": {
        "1": "E", "2": "E", "3": "B", "4": "A", "5": "B", "6": "D",
    },
    "nome_prova": os.environ.get("NOME_PROVA", "P1"),
    # Modelo Gemini a usar
    "modelo_ia": os.environ.get("MODELO_IA", "gemini-3.5-flash"),
    # E-mail do professor (destinatário dos alertas de erro)
    "email_professor": os.environ.get("EMAIL_PROFESSOR", "joaotifra403@gmail.com"),
    # ID da pasta do Google Drive a monitorar
    "drive_folder_id": os.environ.get("DRIVE_FOLDER_ID", "1pfrVW9O7dz7GpDGLYfX9l_LJjRY4KOic"),
    # ID da planilha Google Sheets
    "sheets_id": os.environ.get("SHEETS_ID", "1slwAipO8Zv2G1ajowacXGF31cfbKRpFpe1weCZ8IPQk"),
    # Nome das abas da planilha
    "aba_notas": os.environ.get("ABA_NOTAS", "Página1"),
    "aba_log_erros": os.environ.get("ABA_LOG_ERROS", "Log de Erros"),
    # Intervalo de polling em segundos (equivale ao trigger "everyMinute")
    "intervalo_polling_seg": int(os.environ.get("INTERVALO_POLLING_SEG", 60)),
    # Arquivo de token OAuth2 (gerado automaticamente na 1ª execução)
    "token_file": os.environ.get("TOKEN_FILE", "token.json"),
    "credentials_file": os.environ.get("CREDENTIALS_FILE", "credentials.json"),
}

SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/gmail.send",
]

MIMES_PERMITIDOS = {
    "image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# AUTENTICAÇÃO (OAuth2 — mesmo fluxo usado pelo n8n)
# ---------------------------------------------------------------------------

def autenticar() -> Credentials:
    """Retorna credenciais OAuth2 válidas, renovando o token se necessário."""
    creds = None
    token_file = CONFIG["token_file"]

    if os.path.exists(token_file):
        creds = Credentials.from_authorized_user_file(token_file, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(
                CONFIG["credentials_file"], SCOPES
            )
            creds = flow.run_local_server(port=0)
        with open(token_file, "w") as f:
            f.write(creds.to_json())

    return creds


# ---------------------------------------------------------------------------
# NÓ: Filtrar Tipo de Arquivo
# ---------------------------------------------------------------------------

def filtrar_tipo_arquivo(mime: str, nome: str) -> None:
    """
    Lança ValueError se o arquivo não for uma imagem suportada.
    """
    if mime not in MIMES_PERMITIDOS:
        raise ValueError(
            f"Arquivo ignorado: \"{nome}\" possui tipo \"{mime}\", "
            f"que não é uma imagem suportada. "
            f"Tipos aceitos: {', '.join(sorted(MIMES_PERMITIDOS))}."
        )


# ---------------------------------------------------------------------------
# NÓ: Analisar Imagem (Google Gemini)
# ---------------------------------------------------------------------------

PROMPT_ANALISE = """Você é um assistente especializado em correção de provas acadêmicas. \
Analise com atenção a imagem em anexo, que contém o gabarito manuscrito de um aluno.

Sua tarefa é extrair com precisão:
1. Nome completo do aluno
2. RA (Registro Acadêmico) — exatamente 7 dígitos numéricos
3. As respostas marcadas nas questões de 1 a 6 (apenas a letra: A, B, C, D ou E)

Se algum campo estiver ilegível, rasurado ou ausente, retorne null para aquele campo.

Retorne APENAS um objeto JSON válido no formato abaixo, sem nenhum texto adicional, \
comentário ou formatação markdown:
{
  "nome": "Nome Completo do Aluno",
  "ra": "1234567",
  "respostas": {"1": "A", "2": "B", "3": "C", "4": "D", "5": "E", "6": "A"}
}"""


def analisar_imagem(imagem_bytes: bytes, mime_type: str) -> str:
    """
    Equivalente ao nó 'Analisar Imagem'.
    Envia a imagem ao Gemini e retorna o texto bruto da resposta.
    """
    gemini_key = os.environ.get("GEMINI_API_KEY", "")
    client = genai.Client(api_key=gemini_key)
    
    response = client.models.generate_content(
        model=CONFIG["modelo_ia"],
        contents=[
            PROMPT_ANALISE,
            types.Part.from_bytes(data=imagem_bytes, mime_type=mime_type)
        ],
        config=types.GenerateContentConfig(
            temperature=0,
        )
    )
    return response.text


# ---------------------------------------------------------------------------
# NÓ: Extrair e Validar Dados
# ---------------------------------------------------------------------------

def extrair_e_validar(
    texto_bruto: str,
    gabarito: dict,
    nome_arquivo: str,
    link_arquivo: str,
    modelo_ia: str,
    ts_inicio: datetime,
) -> dict:
    """
    Equivalente ao nó 'Extrair e Validar Dados'.
    Retorna dict com sucesso=True/False e todos os campos necessários.
    """
    ts_agora = datetime.now(timezone.utc)
    latencia_ms = int((ts_agora - ts_inicio).total_seconds() * 1000)
    timestamp_log = ts_agora.isoformat()

    base_log = {
        "_log_arquivo": nome_arquivo,
        "_log_modelo": modelo_ia,
        "_log_latencia_ms": latencia_ms,
        "_log_timestamp": timestamp_log,
    }

    try:
        # 1. Limpeza do texto bruto
        texto_limpo = (
            texto_bruto
            .replace("```json", "")
            .replace("```", "")
            .strip()
        )
        resposta_bruta = texto_limpo

        # 2. Parse do JSON
        aluno = json.loads(texto_limpo)

        # 3. Validação de campos obrigatórios
        if not aluno.get("nome") or not aluno.get("ra") or not aluno.get("respostas"):
            raise ValueError(
                "A IA não retornou os campos obrigatórios (nome, RA ou respostas). "
                f"Resposta recebida: {resposta_bruta[:200]}"
            )

        # 4. Validação do RA
        ra_limpo = re.sub(r"\s", "", str(aluno["ra"]))
        if not re.fullmatch(r"\d{7}", ra_limpo):
            raise ValueError(
                f"RA inválido ou rasurado detectado: \"{aluno['ra']}\". "
                "O RA deve conter exatamente 7 dígitos numéricos."
            )

        # 5. Validação e normalização das respostas
        letras_validas = {"A", "B", "C", "D", "E"}
        respostas_norm: dict[str, str | None] = {}
        invalidas = []

        for i in range(1, 7):
            chave = str(i)
            resp = aluno["respostas"].get(chave)
            resp_norm = resp.upper().strip() if resp else None
            if resp_norm and resp_norm not in letras_validas:
                invalidas.append(f'Q{chave}:"{resp}"')
            respostas_norm[chave] = resp_norm

        if invalidas:
            raise ValueError(
                f"Respostas com valor inválido detectadas: {', '.join(invalidas)}. "
                "Esperado: A, B, C, D ou E."
            )

        # 6. Cálculo da pontuação com detalhamento por questão
        pontuacao = 0
        detalhe: dict[str, dict] = {}

        for i in range(1, 7):
            chave = str(i)
            resp_aluno = respostas_norm[chave]
            resp_correta = gabarito[chave]
            acertou = resp_aluno == resp_correta
            if acertou:
                pontuacao += 1
            detalhe[chave] = {
                "resposta": resp_aluno,
                "gabarito": resp_correta,
                "acertou": acertou,
            }

        # 7. Texto das questões erradas para o e-mail de feedback
        questoes_erradas_linhas = [
            f"  • Questão {k}: você marcou {v['resposta'] or 'em branco'}, gabarito: {v['gabarito']}"
            for k, v in detalhe.items()
            if not v["acertou"]
        ]
        questoes_erradas = "\n".join(questoes_erradas_linhas) or "Nenhuma — parabéns!"

        return {
            "sucesso": True,
            "nome": aluno["nome"],
            "ra": ra_limpo,
            "notaFinal": pontuacao,
            "detalheQuestoes": json.dumps(detalhe, ensure_ascii=False),
            "questoesErradas": questoes_erradas,
            **base_log,
            "_log_resposta_bruta": resposta_bruta,
        }

    except Exception as erro:
        return {
            "sucesso": False,
            "erro_detalhe": str(erro),
            "arquivo_nome": nome_arquivo,
            "arquivo_link": link_arquivo,
            **base_log,
        }


# ---------------------------------------------------------------------------
# NÓ: Buscar Registros Existentes / Verificar Duplicata
# ---------------------------------------------------------------------------

def buscar_ras_existentes(sheets_service) -> set[str]:
    """
    Equivalente ao nó 'Buscar Registros Existentes'.
    Retorna o conjunto de RAs já cadastrados na planilha.
    """
    try:
        resultado = sheets_service.spreadsheets().values().get(
            spreadsheetId=CONFIG["sheets_id"],
            range=f"{CONFIG['aba_notas']}!B:B",  # coluna RA
        ).execute()
        valores = resultado.get("values", [])
        # Pula o cabeçalho (linha 1) e retorna os RAs como strings
        return {str(row[0]).strip() for row in valores[1:] if row}
    except HttpError as e:
        log.error("Erro ao buscar registros existentes: %s", e)
        return set()


# ---------------------------------------------------------------------------
# NÓ: Inserir Dados e Helpers
# ---------------------------------------------------------------------------

_SHEET_IDS = {}

def obter_sheet_id(sheets_service, nome_aba: str) -> int:
    """Obtém o ID numérico da aba a partir do nome, com cache em memória."""
    if nome_aba in _SHEET_IDS:
        return _SHEET_IDS[nome_aba]
        
    try:
        sheet_metadata = sheets_service.spreadsheets().get(
            spreadsheetId=CONFIG["sheets_id"]
        ).execute()
        for aba in sheet_metadata.get('sheets', []):
            title = aba.get("properties", {}).get("title", "")
            _SHEET_IDS[title] = aba.get("properties", {}).get("sheetId", 0)
    except Exception as e:
        log.error("Erro ao buscar metadados da planilha: %s", e)
        
    return _SHEET_IDS.get(nome_aba, 0)

def inserir_na_linha_2(sheets_service, nome_aba: str, linha: list) -> None:
    """Insere uma linha em branco na posição 2 e preenche com os dados fornecidos."""
    sheet_id = obter_sheet_id(sheets_service, nome_aba)
    
    # 1. Desloca as linhas para baixo criando uma nova linha 2 vazia
    sheets_service.spreadsheets().batchUpdate(
        spreadsheetId=CONFIG["sheets_id"],
        body={
            "requests": [
                {
                    "insertDimension": {
                        "range": {
                            "sheetId": sheet_id,
                            "dimension": "ROWS",
                            "startIndex": 1,
                            "endIndex": 2
                        },
                        "inheritFromBefore": False
                    }
                }
            ]
        }
    ).execute()

    # 2. Atualiza a nova linha 2 com os dados
    sheets_service.spreadsheets().values().update(
        spreadsheetId=CONFIG["sheets_id"],
        range=f"{nome_aba}!A2",
        valueInputOption="RAW",
        body={"values": linha},
    ).execute()


def inserir_dados(sheets_service, dados: dict) -> None:
    """
    Equivalente ao nó 'Inserir Dados'.
    Adiciona uma linha com os dados do aluno no topo da aba de notas (linha 2).
    """
    linha = [[
        dados.get("nome", ""),
        dados.get("ra", ""),
        dados.get("notaFinal", ""),
        dados.get("detalheQuestoes", ""),
        dados.get("_log_arquivo", ""),
        dados.get("_log_timestamp", ""),
        dados.get("_log_modelo", ""),
        dados.get("_log_latencia_ms", ""),
    ]]
    try:
        inserir_na_linha_2(sheets_service, CONFIG["aba_notas"], linha)
        log.info("Dados inseridos na planilha para RA %s.", dados.get("ra"))
    except Exception as e:
        log.error("Erro ao inserir dados no Sheets: %s", e)


# ---------------------------------------------------------------------------
# NÓ: Registrar Erro no Log
# ---------------------------------------------------------------------------

def registrar_erro_no_log(sheets_service, dados: dict) -> None:
    """
    Equivalente ao nó 'Registrar Erro no Log'.
    Insere o erro no topo da aba 'Log de Erros' (linha 2).
    """
    linha = [[
        dados.get("_log_arquivo", ""),
        dados.get("erro_detalhe", ""),
        dados.get("arquivo_link", ""),
        dados.get("_log_modelo", ""),
        dados.get("_log_latencia_ms", ""),
        dados.get("_log_timestamp", ""),
    ]]
    try:
        inserir_na_linha_2(sheets_service, CONFIG["aba_log_erros"], linha)
        log.info("Erro registrado no log da planilha.")
    except Exception as e:
        log.error("Falha ao registrar erro no Sheets: %s", e)


# ---------------------------------------------------------------------------
# NÓ: Feedback das Notas (e-mail ao aluno)
# ---------------------------------------------------------------------------

def _construir_email_html(para: str, assunto: str, corpo_html: str) -> dict:
    """Monta a estrutura de mensagem para a Gmail API."""
    msg = MIMEMultipart("alternative")
    msg["To"] = para
    msg["Subject"] = assunto
    msg.attach(MIMEText(corpo_html, "html"))
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
    return {"raw": raw}


def enviar_feedback_aluno(gmail_service, dados: dict, nome_prova: str) -> None:
    """
    Equivalente ao nó 'Feedback das Notas'.
    Envia e-mail HTML ao aluno com o resultado e o detalhamento das questões.
    """
    email = dados.get("email")
    if not email or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        log.warning(
            "E-mail ausente ou inválido ('%s'). Feedback não enviado ao aluno.", email
        )
        return

    nota = dados.get("notaFinal", 0)

    if nota < 6:
        secao_erros = (
            "<p><strong>Questões com resposta diferente do gabarito:</strong></p>"
            f"<pre>{dados.get('questoesErradas', '')}</pre>"
        )
    else:
        secao_erros = "<p>🎉 Parabéns — acerto total!</p>"

    corpo = f"""
    <p>Olá, <strong>{dados['nome']}</strong>!</p>
    <p>O resultado da sua avaliação <strong>{nome_prova}</strong>
       foi processado automaticamente.</p>
    <table style="border-collapse:collapse;width:300px;">
      <tr style="background:#f0f0f0;">
        <td style="padding:8px;border:1px solid #ccc;"><strong>RA</strong></td>
        <td style="padding:8px;border:1px solid #ccc;">{dados['ra']}</td>
      </tr>
      <tr>
        <td style="padding:8px;border:1px solid #ccc;"><strong>Nota Final</strong></td>
        <td style="padding:8px;border:1px solid #ccc;">{nota} / 6</td>
      </tr>
    </table>
    {secao_erros}
    <p>Em caso de dúvidas sobre a correção, entre em contato com o professor.</p>
    <p>Atenciosamente,<br><em>Sistema de Correção Automática — UTFPR</em></p>
    """

    mensagem = _construir_email_html(
        para=email,
        assunto=f"Resultado da {nome_prova} — UTFPR",
        corpo_html=corpo,
    )
    gmail_service.users().messages().send(userId="me", body=mensagem).execute()
    log.info("E-mail de resultado enviado para %s.", email)


# ---------------------------------------------------------------------------
# NÓ: Feedback de Erro (e-mail ao professor)
# ---------------------------------------------------------------------------

def enviar_feedback_erro(gmail_service, dados: dict) -> None:
    """
    Equivalente ao nó 'Feedback de Erro'.
    Envia e-mail HTML ao professor avisando sobre falha no processamento.
    """
    destinatario = CONFIG["email_professor"]
    arquivo_nome = dados.get("arquivo_nome", "desconhecido")

    corpo = f"""
    <p>Olá,</p>
    <p>O sistema não conseguiu processar automaticamente uma das imagens enviadas.</p>
    <table style="border-collapse:collapse;width:100%;max-width:500px;">
      <tr style="background:#fff3cd;">
        <td style="padding:8px;border:1px solid #ccc;"><strong>Arquivo</strong></td>
        <td style="padding:8px;border:1px solid #ccc;">{arquivo_nome}</td>
      </tr>
      <tr>
        <td style="padding:8px;border:1px solid #ccc;"><strong>Motivo</strong></td>
        <td style="padding:8px;border:1px solid #ccc;">{dados.get('erro_detalhe', '')}</td>
      </tr>
      <tr style="background:#f8f9fa;">
        <td style="padding:8px;border:1px solid #ccc;"><strong>Modelo IA</strong></td>
        <td style="padding:8px;border:1px solid #ccc;">{dados.get('_log_modelo', '')}</td>
      </tr>
      <tr>
        <td style="padding:8px;border:1px solid #ccc;"><strong>Timestamp</strong></td>
        <td style="padding:8px;border:1px solid #ccc;">{dados.get('_log_timestamp', '')}</td>
      </tr>
    </table>
    <p><a href="{dados.get('arquivo_link', '#')}">
       Clique aqui para abrir a imagem no Google Drive</a>
       e realizar a correção manual.</p>
    <p>Atenciosamente,<br><em>Sistema de Correção Automática — UTFPR</em></p>
    """

    mensagem = _construir_email_html(
        para=destinatario,
        assunto=f"[Aviso] Falha ao corrigir prova — {arquivo_nome}",
        corpo_html=corpo,
    )
    gmail_service.users().messages().send(userId="me", body=mensagem).execute()
    log.info("E-mail de erro enviado para o professor (%s).", destinatario)


# ---------------------------------------------------------------------------
# PROCESSAMENTO DE UM ARQUIVO (equivale a uma iteração do Loop)
# ---------------------------------------------------------------------------

def processar_arquivo(
    imagem_bytes: bytes,
    mime_type: str,
    nome_arquivo: str,
    sheets_service,
    gmail_service,
) -> dict:
    """
    Executa todos os nós do workflow para um único arquivo recebido via API.
    Retorna os dados finais processados ou detalhes de erro.
    """
    link_arquivo = "Upload via API"
    ts_inicio = datetime.now(timezone.utc)

    log.info("Processando: %s", nome_arquivo)

    # --- Filtrar Tipo de Arquivo ---
    try:
        filtrar_tipo_arquivo(mime_type, nome_arquivo)
    except ValueError as e:
        log.warning(str(e))
        return {"sucesso": False, "erro_detalhe": str(e)}

    # --- Analisar Imagem ---
    try:
        texto_bruto = analisar_imagem(imagem_bytes, mime_type)
    except Exception as e:
        log.error("Falha na análise com Gemini para '%s': %s", nome_arquivo, e)
        dados_erro = {
            "sucesso": False,
            "erro_detalhe": f"Falha na API Gemini: {e}",
            "arquivo_nome": nome_arquivo,
            "arquivo_link": link_arquivo,
            "_log_arquivo": nome_arquivo,
            "_log_modelo": CONFIG["modelo_ia"],
            "_log_latencia_ms": 0,
            "_log_timestamp": datetime.now(timezone.utc).isoformat(),
        }
        registrar_erro_no_log(sheets_service, dados_erro)
        enviar_feedback_erro(gmail_service, dados_erro)
        return dados_erro

    # --- Extrair e Validar Dados ---
    dados = extrair_e_validar(
        texto_bruto=texto_bruto,
        gabarito=CONFIG["gabarito"],
        nome_arquivo=nome_arquivo,
        link_arquivo=link_arquivo,
        modelo_ia=CONFIG["modelo_ia"],
        ts_inicio=ts_inicio,
    )

    # --- Verificar Êxito ---
    if not dados["sucesso"]:
        log.warning("Falha na extração de '%s': %s", nome_arquivo, dados.get("erro_detalhe"))
        registrar_erro_no_log(sheets_service, dados)
        enviar_feedback_erro(gmail_service, dados)
        return dados

    # --- Buscar Registros Existentes / Verificar Duplicata ---
    ras_existentes = buscar_ras_existentes(sheets_service)
    ra_novo = dados["ra"]

    if ra_novo in ras_existentes:
        msg = f"RA {ra_novo} já possui registro. Inserção ignorada (duplicata)."
        log.info(msg)
        return {"sucesso": False, "erro_detalhe": msg}

    # --- Inserir Dados ---
    try:
        inserir_dados(sheets_service, dados)
    except HttpError as e:
        log.error("Falha ao inserir dados no Sheets: %s", e)
        dados["sucesso"] = False
        dados["erro_detalhe"] = f"Falha ao inserir dados: {e}"

    # --- Validar Email / Enviar Feedback das Notas ---
    enviar_feedback_aluno(gmail_service, dados, CONFIG["nome_prova"])

    return dados


# ---------------------------------------------------------------------------
# INICIALIZAÇÃO DE SERVIÇOS
# ---------------------------------------------------------------------------

def init_services():
    """
    Autentica nos serviços Google e configura a API do Gemini.
    Retorna instâncias do Sheets e Gmail.
    """
    gemini_key = os.environ.get("GEMINI_API_KEY", "")
    if not gemini_key:
        log.warning(
            "GEMINI_API_KEY não definida. "
            "Certifique-se de que as credenciais OAuth suportam a Generative Language API."
        )

    creds = autenticar()
    sheets_service = build("sheets", "v4", credentials=creds)
    gmail_service = build("gmail", "v1", credentials=creds)
    
    return sheets_service, gmail_service