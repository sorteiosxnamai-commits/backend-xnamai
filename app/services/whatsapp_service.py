import logging
import uuid
from datetime import datetime

from fastapi import HTTPException

from app.config.settings import (
    META_ACCESS_TOKEN,
    META_PHONE_NUMBER_ID,
    META_WEBHOOK_VERIFY_TOKEN,
    PUBLIC_API_URL,
    whatsapp_provider_ativo,
)
from app.providers.whatsapp_meta import WhatsAppMetaProvider, whatsapp_meta_configurado
from app.providers.whatsapp_ycloud import (
    EVENTO_INBOUND,
    EVENTO_STATUS,
    WhatsAppYCloudProvider,
    normalizar_inbound_ycloud,
)
from app.repositories.conversa_repository import ConversaRepository
from app.repositories.mensagem_repository import MensagemRepository
from app.repositories.platform_repository import PlatformRepository

logger = logging.getLogger(__name__)


def _mask(value: str | None, visible: int = 4) -> str | None:
    if not value:
        return None
    if len(value) <= visible:
        return "*" * len(value)
    return f"{'*' * (len(value) - visible)}{value[-visible:]}"


class WhatsAppService:

    def __init__(self):
        self.canais = PlatformRepository()
        self.conversas = ConversaRepository()
        self.mensagens = MensagemRepository()

    def _provider_for_canal(self, canal: dict | None) -> WhatsAppMetaProvider | WhatsAppYCloudProvider:
        if whatsapp_provider_ativo() == "ycloud":
            return WhatsAppYCloudProvider()
        token = (canal or {}).get("access_token") or META_ACCESS_TOKEN
        phone_id = (canal or {}).get("phone_number_id") or META_PHONE_NUMBER_ID
        return WhatsAppMetaProvider(access_token=token, phone_number_id=phone_id)

    def _resolve_canal(self, phone_number_id: str | None = None, workspace_id: str | None = None) -> dict | None:
        if phone_number_id:
            canal = self.canais.get_canal_by_phone_number_id(phone_number_id)
            if canal:
                return canal

        if not workspace_id:
            return None
        canais = self.canais.list_canais(workspace_id)
        whatsapp = [c for c in canais if c.get("type") == "whatsapp"]
        active = [c for c in whatsapp if c.get("provider_status") == "active" or c.get("connected")]
        return active[0] if len(active) == 1 else None

    def status(self, workspace_id: str) -> dict:
        canal = self._resolve_canal(META_PHONE_NUMBER_ID)
        if canal and str(canal.get("workspace_id") or "") != workspace_id:
            canal = None
        provider = self._provider_for_canal(canal)
        test = provider.testar_conexao() if provider.configurado() else {"ok": False, "message": "Não configurado"}

        return {
            "configured": provider.configurado(),
            "connected": bool(test.get("ok")),
            "provider": "meta",
            "webhookUrl": f"{PUBLIC_API_URL.rstrip('/')}/webhooks/whatsapp",
            "phoneNumberId": _mask(canal.get("phone_number_id") if canal else META_PHONE_NUMBER_ID),
            "displayPhone": canal.get("display_phone") if canal else test.get("displayPhone"),
            "canalId": canal.get("id") if canal else None,
            "providerStatus": (canal or {}).get("provider_status") or ("active" if test.get("ok") else "pending"),
            "message": test.get("message"),
        }

    def conectar_canal(
        self,
        *,
        workspace_id: str,
        name: str,
        phone_number_id: str | None = None,
        access_token: str | None = None,
        display_phone: str | None = None,
        waba_id: str | None = None,
    ) -> dict:
        ativo = whatsapp_provider_ativo()
        token = access_token or META_ACCESS_TOKEN
        if ativo == "ycloud":
            provider = WhatsAppYCloudProvider()
            # canais.phone_number_id guarda o número de negócio usado no roteamento inbound.
            phone_id = phone_number_id or provider.from_number
        else:
            phone_id = phone_number_id or META_PHONE_NUMBER_ID
            provider = WhatsAppMetaProvider(access_token=token, phone_number_id=phone_id)
        test = provider.testar_conexao() if provider.configurado() else {"ok": False}

        canal_existente = self._resolve_canal(phone_id)
        dados = {
            "type": "whatsapp",
            "name": name.strip(),
            "provider": ativo,
            "provider_status": "active" if test.get("ok") else "pending",
            "connected": bool(test.get("ok")),
            "phone_number_id": phone_id,
            "access_token": token,
            "display_phone": display_phone or test.get("displayPhone"),
            "waba_id": waba_id,
            "last_activity": datetime.utcnow().isoformat(),
        }

        if canal_existente:
            if str(canal_existente.get("workspace_id") or "") != workspace_id:
                raise ValueError("Canal não pertence ao workspace atual")
            row = self.canais.update_canal(workspace_id, canal_existente["id"], dados)
        else:
            dados["id"] = f"ch-wa-{uuid.uuid4().hex[:8]}"
            dados["messages_today"] = 0
            row = self.canais.create_canal(workspace_id, dados)

        return self._map_canal_publico(row or dados)

    def testar_conexao(self, workspace_id: str) -> dict:
        canal = self._resolve_canal(workspace_id=workspace_id)
        if canal and str(canal.get("workspace_id") or "") != workspace_id:
            return {"ok": False, "message": "Canal não pertence ao workspace atual"}
        provider = self._provider_for_canal(canal)
        result = provider.testar_conexao()
        if result.get("ok") and canal:
            self.canais.update_canal(workspace_id, canal["id"], {
                "connected": True,
                "provider_status": "active",
                "display_phone": result.get("displayPhone") or canal.get("display_phone"),
                "last_activity": datetime.utcnow().isoformat(),
            })
        return result

    def verificar_webhook(self, mode: str | None, token: str | None, challenge: str | None) -> str:
        if mode == "subscribe" and token == META_WEBHOOK_VERIFY_TOKEN:
            return challenge or ""
        raise HTTPException(status_code=403, detail="Verificação do webhook falhou")

    def processar_webhook(self, payload: dict) -> dict:
        if payload.get("object") != "whatsapp_business_account":
            return {"processed": 0}

        processed = 0
        for entry in payload.get("entry") or []:
            for change in entry.get("changes") or []:
                value = change.get("value") or {}
                metadata = value.get("metadata") or {}
                phone_number_id = metadata.get("phone_number_id")
                canal = self._resolve_canal(phone_number_id)
                if not canal:
                    logger.warning("Webhook WhatsApp sem canal para phone_number_id=%s", phone_number_id)
                    continue
                workspace_id = str(canal.get("workspace_id") or "").strip()
                if not workspace_id:
                    logger.error("Webhook WhatsApp rejeitado: canal sem workspace_id")
                    continue

                contacts = {
                    c.get("wa_id"): (c.get("profile") or {}).get("name")
                    for c in (value.get("contacts") or [])
                }

                for message in value.get("messages") or []:
                    if self._processar_mensagem_inbound(canal, message, contacts, workspace_id):
                        processed += 1

                for status in value.get("statuses") or []:
                    self._processar_status(status, workspace_id)

        return {"processed": processed}

    def _processar_mensagem_inbound(
        self,
        canal: dict,
        message: dict,
        contacts: dict[str, str | None],
        workspace_id: str,
    ) -> bool:
        external_id = message.get("id")
        if external_id and self.mensagens.existe_external_id(workspace_id, external_id):
            return False

        wa_id = str(message.get("from") or "")
        if not wa_id:
            return False

        content = self._extrair_conteudo(message)
        if not content:
            return False

        conversa = self.conversas.obter_por_thread(workspace_id, str(canal["id"]), wa_id)
        customer_name = contacts.get(wa_id) or f"WhatsApp {wa_id[-4:]}"

        if not conversa:
            conversa = self.conversas.criar(workspace_id, {
                "canal_id": str(canal["id"]),
                "external_thread_id": wa_id,
                "contact_phone": wa_id,
                "customer_name": customer_name,
                "channel": "whatsapp",
                "status": "active",
                "unread_count": 1,
                "last_message": content,
                "last_message_at": datetime.utcnow().isoformat(),
                "protocol": f"PD-{datetime.utcnow().strftime('%Y%m%d')}-{wa_id[-4:]}",
            })
        else:
            unread = int(conversa.get("unread_count") or 0) + 1
            self.conversas.atualizar(workspace_id, str(conversa["id"]), {
                "customer_name": customer_name,
                "unread_count": unread,
                "last_message": content,
                "last_message_at": datetime.utcnow().isoformat(),
                "status": "active",
            })

        self.mensagens.criar(workspace_id, {
            "conversa_id": str(conversa["id"]),
            "content": content,
            "sender": "customer",
            "status": "delivered",
            "direction": "inbound",
            "external_id": external_id,
            "provider_status": "received",
        })

        try:
            from app.services.chatbot_service import chatbot_service

            chatbot_service.handle_inbound(str(conversa["id"]), content, "whatsapp", workspace_id=workspace_id)
        except Exception as exc:
            logger.warning("Chatbot runtime falhou no WhatsApp: %s", exc)

        return True

    def _processar_status(self, status: dict, workspace_id: str) -> None:
        external_id = status.get("id")
        if not external_id:
            return
        provider_status = status.get("status")
        if provider_status:
            self.mensagens.atualizar_por_external_id(workspace_id, external_id, {"provider_status": provider_status})

    # --- YCloud: parsing próprio, pipeline compartilhado com a Meta ---

    def processar_webhook_ycloud(self, payload: dict) -> dict:
        event_type = str(payload.get("type") or "")

        if event_type == EVENTO_INBOUND:
            return self._processar_inbound_ycloud(payload)
        if event_type == EVENTO_STATUS:
            return self._processar_status_ycloud(payload)

        logger.info("provider=ycloud event_type=%s ignorado", event_type or "desconhecido")
        return {"processed": 0, "ignored": event_type or "desconhecido"}

    def _processar_inbound_ycloud(self, payload: dict) -> dict:
        normalizado = normalizar_inbound_ycloud(payload.get("whatsappInboundMessage"))
        if not normalizado:
            logger.warning("provider=ycloud direction=inbound descartado: payload sem remetente")
            return {"processed": 0}

        message = normalizado["message"]
        canal = self._resolve_canal_ycloud(normalizado.get("to"))
        if not canal:
            logger.warning(
                "provider=ycloud direction=inbound sem canal para to=%s",
                _mask(str(normalizado.get("to") or "")),
            )
            return {"processed": 0}

        workspace_id = str(canal.get("workspace_id") or "").strip()
        if not workspace_id:
            logger.error("provider=ycloud direction=inbound rejeitado: canal sem workspace_id")
            return {"processed": 0}

        logger.info(
            "provider=ycloud direction=inbound event_type=%s message_id=%s type=%s",
            EVENTO_INBOUND,
            message.get("id"),
            message.get("type"),
        )

        # Mesmo núcleo usado pela Meta: idempotência, conversa, persistência e chatbot.
        processado = self._processar_mensagem_inbound(
            canal,
            message,
            normalizado["contacts"],
            workspace_id,
        )
        return {"processed": 1 if processado else 0}

    def _processar_status_ycloud(self, payload: dict) -> dict:
        mensagem = payload.get("whatsappMessage") or {}
        provider_status = mensagem.get("status")
        if not provider_status:
            return {"processed": 0}

        canal = self._resolve_canal_ycloud(mensagem.get("from")) or self._resolve_canal_ycloud(
            mensagem.get("to")
        )
        workspace_id = str((canal or {}).get("workspace_id") or "").strip()
        if not workspace_id:
            logger.info("provider=ycloud event_type=%s sem canal correspondente", EVENTO_STATUS)
            return {"processed": 0}

        atualizados = 0
        # O external_id gravado no envio é o id YCloud; wamid entra como alternativa.
        for external_id in (mensagem.get("id"), mensagem.get("wamid")):
            if not external_id:
                continue
            self.mensagens.atualizar_por_external_id(
                workspace_id, str(external_id), {"provider_status": provider_status}
            )
            atualizados = 1

        logger.info(
            "provider=ycloud event_type=%s message_id=%s status=%s",
            EVENTO_STATUS,
            mensagem.get("id"),
            provider_status,
        )
        return {"processed": atualizados}

    def _resolve_canal_ycloud(self, numero: str | None) -> dict | None:
        """Casa o número de negócio da YCloud com canais.phone_number_id."""
        bruto = str(numero or "").strip()
        if not bruto:
            return None

        digitos = "".join(ch for ch in bruto if ch.isdigit())
        candidatos = [bruto]
        if digitos:
            candidatos += [f"+{digitos}", digitos]

        for candidato in dict.fromkeys(c for c in candidatos if c):
            canal = self.canais.get_canal_by_phone_number_id(candidato)
            if canal:
                return canal
        return None

    def _extrair_conteudo(self, message: dict) -> str:
        msg_type = message.get("type")
        if msg_type == "text":
            return (message.get("text") or {}).get("body") or ""
        if msg_type == "button":
            return (message.get("button") or {}).get("text") or ""
        if msg_type == "interactive":
            interactive = message.get("interactive") or {}
            if interactive.get("type") == "button_reply":
                return (interactive.get("button_reply") or {}).get("title") or ""
            if interactive.get("type") == "list_reply":
                return (interactive.get("list_reply") or {}).get("title") or ""
        return f"[{msg_type or 'mensagem'} recebida]"

    def enviar_para_conversa(self, conversa: dict, content: str, mensagem_id: str | None = None) -> dict:
        workspace_id = str(conversa.get("workspace_id") or "").strip()
        if not workspace_id:
            return {"sent": False, "reason": "Conversa sem workspace validado"}
        phone = conversa.get("contact_phone") or conversa.get("external_thread_id")
        if not phone:
            return {"sent": False, "reason": "Conversa sem telefone"}

        canal = None
        if conversa.get("canal_id"):
            canal = self.canais.get_canal(str(conversa.get("workspace_id") or ""), str(conversa["canal_id"]))
        canal = canal or self._resolve_canal(workspace_id=workspace_id)

        provider = self._provider_for_canal(canal)
        if not provider.configurado() or not (canal or {}).get("connected", True):
            return {"sent": False, "reason": "WhatsApp não conectado"}

        try:
            resposta = provider.enviar_texto(str(phone), content)
        except Exception as exc:
            logger.exception("Falha ao enviar WhatsApp: %s", exc)
            if mensagem_id:
                self.mensagens.atualizar(workspace_id, mensagem_id, {
                    "status": "failed",
                    "provider_status": "failed",
                })
            return {"sent": False, "reason": str(exc)}

        messages = (resposta.get("messages") or [{}])
        external_id = messages[0].get("id")
        if mensagem_id and external_id:
            self.mensagens.atualizar(workspace_id, mensagem_id, {
                "external_id": external_id,
                "provider_status": "sent",
                "status": "sent",
            })

        if canal:
            self.canais.update_canal(workspace_id, canal["id"], {
                "last_activity": datetime.utcnow().isoformat(),
            })

        return {"sent": True, "externalId": external_id}

    def _map_canal_publico(self, row: dict) -> dict:
        return {
            "id": str(row["id"]),
            "type": row["type"],
            "name": row["name"],
            "connected": bool(row.get("connected")),
            "provider": row.get("provider") or "meta",
            "providerStatus": row.get("provider_status") or "pending",
            "phoneNumberId": _mask(row.get("phone_number_id")),
            "displayPhone": row.get("display_phone") or row.get("phone"),
            "phone": row.get("display_phone") or row.get("phone"),
        }


whatsapp_service = WhatsAppService()
