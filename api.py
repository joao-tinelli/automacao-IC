import logging
import asyncio
from fastapi import FastAPI, File, UploadFile, HTTPException

# Importando os serviços do script original
from correcao_prova import init_services, processar_arquivo

# Configuração de Logs
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger(__name__)

app = FastAPI(
    title="Correção Automática de Provas API",
    description="API para correção de gabaritos utilizando Google Gemini Vision e Google Sheets.",
    version="1.0.0"
)

# Inicializa serviços globalmente (Sheets e Gmail) na inicialização do módulo
try:
    sheets_service, gmail_service = init_services()
    log.info("Serviços do Google inicializados com sucesso.")
except Exception as e:
    log.error(f"Erro ao inicializar serviços Google: {e}")
    sheets_service, gmail_service = None, None


@app.get("/health", summary="Verifica a saúde da API")
async def health_check():
    """
    Retorna o status do servidor e das integrações.
    """
    return {
        "status": "online",
        "google_services_ready": sheets_service is not None and gmail_service is not None
    }


@app.post("/corrigir", summary="Enviar prova para correção")
async def corrigir_prova(file: UploadFile = File(...)):
    """
    Recebe um arquivo de imagem (prova), envia para o Gemini corrigir,
    salva no Google Sheets e envia e-mail de notificação (se configurado).
    """
    if sheets_service is None or gmail_service is None:
        raise HTTPException(status_code=503, detail="Serviços Google não estão disponíveis no momento.")

    # Lê os bytes da imagem de forma assíncrona
    imagem_bytes = await file.read()
    mime_type = file.content_type
    nome_arquivo = file.filename

    log.info(f"Requisição recebida para corrigir o arquivo: {nome_arquivo} ({mime_type})")

    # O processamento da imagem envolve I/O bloqueante (requests HTTP/gRPC do Gemini e Google APIs).
    # Enviamos a execução para um pool de threads do asyncio (to_thread) para não travar o event loop do FastAPI.
    try:
        dados = await asyncio.to_thread(
            processar_arquivo,
            imagem_bytes,
            mime_type,
            nome_arquivo,
            sheets_service,
            gmail_service
        )
    except Exception as e:
        log.exception(f"Erro interno no servidor: {e}")
        raise HTTPException(status_code=500, detail="Erro interno no servidor durante o processamento da imagem.")

    if not dados.get("sucesso"):
        # Retorna o detalhe do erro se a extração ou o modelo falharem
        raise HTTPException(
            status_code=400, 
            detail=dados.get("erro_detalhe", "Erro desconhecido ao processar a prova.")
        )

    return {
        "mensagem": "Prova corrigida com sucesso.",
        "dados": dados
    }
