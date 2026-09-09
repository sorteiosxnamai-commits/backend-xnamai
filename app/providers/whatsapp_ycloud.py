"""Adaptador de transporte WhatsApp via YCloud.

Responsabilidade exclusiva de provider: autenticação HTTP, envio de texto,
validação de assinatura do webhook e normalização do payload YCloud para o
formato que o pipeline WhatsApp atual já consome.

Nada de agente, persona, regra comercial ou lógica de conversa mora aqui.
"""

import hashlib
import hmac
import logging

import requests

from app.config.settings import (
    YCLOUD_API_KEY,
    YCLOUD_BASE_URL,
    YCLOUD_WEBHOOK_SECRET,
    YCLOUD_WHATSAPP_FROM,
    em_producao,
)

logger = logging.getLogger(__name__)

TIMEOUT_SEGUNDOS = 30
EVENTO_INBOUND = "whatsapp.inbound_message.received"
EVENTO_STATUS = "whatsapp.message.updated"


class WhatsAppYCloudError(RuntimeError):
    """Erro controlado do transporte YCloud (nunca carrega credenciais)."""


def whatsapp_ycloud_configurado() -> bool:
    return bool(YCLOUD_API_KEY and YCLOUD_WHATSAPP_FROM)


def _e164(numero: str | None) -> str:
    digitos = "".join(ch for ch in str(numero or "") if ch.isdigit())
    return f"+{digitos}" if digitos else ""


def normalizar_inbound_ycloud(inbound: dict | None) -> dict | None:
    """Converte whatsappInboundMessage no formato do webhook Meta já suportado.

    Retorna None quando o payload não tem remetente utilizável.
    """
    inbound = inbound or {}
    remetente = str(inbound.get("from") or "").strip()
    if not remetente:
        return None

    tipo = inbound.get("type") or "text"
    message: dict = {
        "id": inbound.get("id"),
        "from": remetente,
        "type": tipo,
    }
    # Copia apenas o bloco do próprio tipo; _extrair_conteudo do serviço já sabe
    # ler text/button/interactive e degrada com segurança nos demais.
    if isinstance(inbound.get(tipo), dict):
        message[tipo] = inbound[tipo]

    perfil = inbound.get("customerProfile") or {}
    nome = perfil.get("name") or perfil.get("username")

    return {
        "message": message,
        "contacts": {remetente: nome},
        "to": inbound.get("to"),
        "waba_id": inbound.get("wabaId"),
        "profile": {
            "fromUserId": inbound.get("fromUserId"),
            "fromParentUserId": inbound.get("fromParentUserId"),
            "username": perfil.get("username"),
            "name": perfil.get("name"),
        },
    }


class WhatsAppYCloudProvider:

    def __init__(
        self,
        *,
        api_key: str | None = None,
        from_number: str | None = None,
    ):
        self.api_key = YCLOUD_API_KEY if api_key is None else api_key
        self.from_number = YCLOUD_WHATSAPP_FROM if from_number is None else from_number
        self.base_url = (YCLOUD_BASE_URL or "https://api.ycloud.com/v2").rstrip("/")

    def configurado(self) -> bool:
        return bool(self.api_key and self.from_number)

    def verificar_assinatura(self, payload: bytes, signature_header: str | None) -> bool:
        """HMAC-SHA256 sobre timestamp + "." + corpo cru, conforme YCloud.

        Header: ``YCloud-Signature: t=<timestamp>,s=<assinatura>``.
        Sem segredo configurado: fail closed em produção, aberto em dev local.
        """
        if not YCLOUD_WEBHOOK_SECRET:
            if em_producao():
                logger.error("Webhook ycloud rejeitado: YCLOUD_WEBHOOK_SECRET ausente em producao")
                return False
            logger.warning("Webhook ycloud sem YCLOUD_WEBHOOK_SECRET (permitido fora de producao)")
            return True

        timestamp, recebida = self._partes_assinatura(signature_header)
        if not timestamp or not recebida:
            return False

        esperada = hmac.new(
            YCLOUD_WEBHOOK_SECRET.encode(),
            f"{timestamp}.".encode() + payload,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(esperada, recebida)

    def _partes_assinatura(self, signature_header: str | None) -> tuple[str | None, str | None]:
        if not signature_header:
            return None, None
        timestamp = assinatura = None
        for parte in signature_header.split(","):
            chave, _, valor = parte.strip().partition("=")
            if chave == "t":
                timestamp = valor.strip()
            elif chave == "s":
                assinatura = valor.strip()
        return timestamp, assinatura

    def enviar_texto(self, to_phone: str, body: str) -> dict:
        """Transporta o texto já pronto do agente. Não altera o conteúdo."""
        if not self.configurado():
            raise WhatsAppYCloudError(
                "WhatsApp YCloud não configurado. Defina YCLOUD_API_KEY e YCLOUD_WHATSAPP_FROM."
            )

        destino = _e164(to_phone)
        if not destino:
            raise WhatsAppYCloudError("Número de telefone inválido")

        try:
            response = requests.post(
                f"{self.base_url}/whatsapp/messages",
                headers={
                    "X-API-Key": self.api_key,
                    "Content-Type": "application/json",
                },
                json={
                    "from": self.from_number,
                    "to": destino,
                    "type": "text",
                    "text": {"body": body},
                },
                timeout=TIMEOUT_SEGUNDOS,
            )
        except requests.RequestException as exc:
            raise WhatsAppYCloudError(f"Falha de rede ao chamar YCloud: {type(exc).__name__}") from exc

        if response.status_code >= 400:
            raise WhatsAppYCloudError(self._mensagem_erro(response.status_code))

        try:
            dados = response.json() or {}
        except ValueError:
            dados = {}

        external_id = dados.get("id") or dados.get("wamid")
        logger.info(
            "provider=ycloud direction=outbound message_id=%s status=%s",
            external_id,
            dados.get("status") or response.status_code,
        )
        # Formato Meta-like para reaproveitar enviar_para_conversa sem alteração.
        return {"messages": [{"id": external_id}], "ycloud": dados}

    def _mensagem_erro(self, status_code: int) -> str:
        conhecidos = {
            400: "requisição inválida",
            401: "credencial YCloud inválida",
            403: "acesso negado pela YCloud",
            429: "limite de envio da YCloud atingido",
        }
        detalhe = conhecidos.get(status_code) or ("erro interno da YCloud" if status_code >= 500 else "erro")
        # Sem corpo da resposta: evita ecoar credencial refletida pela API.
        return f"YCloud API respondeu {status_code}: {detalhe}"

    def testar_conexao(self) -> dict:
        if not self.configurado():
            return {"ok": False, "message": "Credenciais YCloud não configuradas no servidor"}
        return {
            "ok": True,
            "message": f"WhatsApp YCloud configurado ({self.from_number})",
            "displayPhone": self.from_number,
        }
