import hashlib
import hmac
import json
from unittest import TestCase
from unittest.mock import MagicMock, patch

import requests
from fastapi.testclient import TestClient

from main import app

SECRET = "segredo-de-teste-ycloud"
TIMESTAMP = "1700000000"


def assinar(body: bytes, secret: str = SECRET, timestamp: str = TIMESTAMP) -> str:
    assinatura = hmac.new(
        secret.encode(),
        f"{timestamp}.".encode() + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={timestamp},s={assinatura}"


def evento_inbound(message_id: str = "wamid.TESTE1", tipo: str = "text") -> dict:
    mensagem = {
        "id": message_id,
        "wabaId": "waba-123",
        "from": "5511988887777",
        "fromUserId": "user-abc",
        "fromParentUserId": "parent-abc",
        "customerProfile": {"name": "Joana Teste", "username": "joana"},
        "to": "+5511955575530",
        "type": tipo,
    }
    if tipo == "text":
        mensagem["text"] = {"body": "Oi"}
    return {
        "id": "evt-1",
        "type": "whatsapp.inbound_message.received",
        "whatsappInboundMessage": mensagem,
    }


def canal_fake() -> dict:
    return {
        "id": "ch-wa-ycloud",
        "workspace_id": "ws-1",
        "type": "whatsapp",
        "phone_number_id": "+5511955575530",
        "connected": True,
        "provider_status": "active",
    }


class YCloudWebhookSignatureTests(TestCase):
    """TESTE 1 e 2 - validacao da assinatura YCloud."""

    def setUp(self):
        self.client = TestClient(app)

    def test_assinatura_valida_e_aceita(self):
        body = json.dumps(evento_inbound()).encode()
        with patch("app.providers.whatsapp_ycloud.YCLOUD_WEBHOOK_SECRET", SECRET), \
             patch("app.routes.webhooks.whatsapp_service") as service:
            service.processar_webhook_ycloud.return_value = {"processed": 1}
            resposta = self.client.post(
                "/webhooks/ycloud/whatsapp",
                content=body,
                headers={"YCloud-Signature": assinar(body), "Content-Type": "application/json"},
            )

        self.assertEqual(resposta.status_code, 200)
        self.assertTrue(resposta.json()["success"])
        service.processar_webhook_ycloud.assert_called_once()

    def test_assinatura_invalida_e_rejeitada(self):
        body = json.dumps(evento_inbound()).encode()
        with patch("app.providers.whatsapp_ycloud.YCLOUD_WEBHOOK_SECRET", SECRET), \
             patch("app.routes.webhooks.whatsapp_service") as service:
            resposta = self.client.post(
                "/webhooks/ycloud/whatsapp",
                content=body,
                headers={"YCloud-Signature": f"t={TIMESTAMP},s=deadbeef"},
            )

        self.assertIn(resposta.status_code, (401, 403))
        service.processar_webhook_ycloud.assert_not_called()

    def test_assinatura_ausente_e_rejeitada(self):
        body = json.dumps(evento_inbound()).encode()
        with patch("app.providers.whatsapp_ycloud.YCLOUD_WEBHOOK_SECRET", SECRET), \
             patch("app.routes.webhooks.whatsapp_service") as service:
            resposta = self.client.post("/webhooks/ycloud/whatsapp", content=body)

        self.assertIn(resposta.status_code, (401, 403))
        service.processar_webhook_ycloud.assert_not_called()

    def test_secret_ausente_em_producao_falha_fechado(self):
        from app.providers.whatsapp_ycloud import WhatsAppYCloudProvider

        body = b"{}"
        with patch("app.providers.whatsapp_ycloud.YCLOUD_WEBHOOK_SECRET", ""), \
             patch("app.providers.whatsapp_ycloud.em_producao", return_value=True):
            self.assertFalse(WhatsAppYCloudProvider().verificar_assinatura(body, assinar(body)))


class YCloudNormalizacaoTests(TestCase):
    """TESTE 3 - normalizacao do payload YCloud para o formato do pipeline atual."""

    def test_inbound_texto_normalizado(self):
        from app.providers.whatsapp_ycloud import normalizar_inbound_ycloud

        normalizado = normalizar_inbound_ycloud(evento_inbound()["whatsappInboundMessage"])

        self.assertIsNotNone(normalizado)
        self.assertEqual(normalizado["message"]["id"], "wamid.TESTE1")
        self.assertEqual(normalizado["message"]["from"], "5511988887777")
        self.assertEqual(normalizado["message"]["type"], "text")
        self.assertEqual(normalizado["message"]["text"]["body"], "Oi")
        self.assertEqual(normalizado["contacts"]["5511988887777"], "Joana Teste")
        self.assertEqual(normalizado["to"], "+5511955575530")
        self.assertEqual(normalizado["waba_id"], "waba-123")

    def test_perfil_do_cliente_e_preservado(self):
        from app.providers.whatsapp_ycloud import normalizar_inbound_ycloud

        normalizado = normalizar_inbound_ycloud(evento_inbound()["whatsappInboundMessage"])
        perfil = normalizado["profile"]

        self.assertEqual(perfil["fromUserId"], "user-abc")
        self.assertEqual(perfil["fromParentUserId"], "parent-abc")
        self.assertEqual(perfil["username"], "joana")

    def test_mensagem_sem_remetente_e_descartada(self):
        from app.providers.whatsapp_ycloud import normalizar_inbound_ycloud

        self.assertIsNone(normalizar_inbound_ycloud({"id": "x", "type": "text"}))


class YCloudPipelineTests(TestCase):
    """TESTE 4, 5 e 9 - inbound entra no MESMO fluxo do agente."""

    def _servico(self):
        from app.services.whatsapp_service import WhatsAppService

        service = WhatsAppService()
        service.canais = MagicMock()
        service.conversas = MagicMock()
        service.mensagens = MagicMock()
        service.canais.get_canal_by_phone_number_id.return_value = canal_fake()
        service.mensagens.existe_external_id.return_value = False
        service.conversas.obter_por_thread.return_value = {"id": "conv-1", "unread_count": 0}
        return service

    def test_inbound_chega_ao_pipeline_do_agente(self):
        service = self._servico()

        with patch("app.services.chatbot_service.chatbot_service") as chatbot:
            resultado = service.processar_webhook_ycloud(evento_inbound())

        self.assertEqual(resultado["processed"], 1)
        chatbot.handle_inbound.assert_called_once_with(
            "conv-1", "Oi", "whatsapp", workspace_id="ws-1"
        )
        payload_persistido = service.mensagens.criar.call_args.args[1]
        self.assertEqual(payload_persistido["external_id"], "wamid.TESTE1")
        self.assertEqual(payload_persistido["direction"], "inbound")
        self.assertEqual(payload_persistido["sender"], "customer")

    def test_reusa_o_mesmo_metodo_inbound_da_meta(self):
        service = self._servico()

        with patch.object(service, "_processar_mensagem_inbound", return_value=True) as nucleo:
            service.processar_webhook_ycloud(evento_inbound())

        nucleo.assert_called_once()
        self.assertEqual(nucleo.call_args.args[0]["id"], "ch-wa-ycloud")
        self.assertEqual(nucleo.call_args.args[1]["id"], "wamid.TESTE1")

    def test_mesmo_message_id_duas_vezes_nao_duplica_resposta(self):
        service = self._servico()
        vistos: set[str] = set()

        def existe(_workspace_id, external_id):
            if external_id in vistos:
                return True
            vistos.add(external_id)
            return False

        service.mensagens.existe_external_id.side_effect = existe

        with patch("app.services.chatbot_service.chatbot_service") as chatbot:
            primeiro = service.processar_webhook_ycloud(evento_inbound())
            segundo = service.processar_webhook_ycloud(evento_inbound())

        self.assertEqual(primeiro["processed"], 1)
        self.assertEqual(segundo["processed"], 0)
        self.assertEqual(chatbot.handle_inbound.call_count, 1)
        self.assertEqual(service.mensagens.criar.call_count, 1)

    def test_tipo_nao_suportado_nao_derruba_o_webhook(self):
        service = self._servico()

        with patch("app.services.chatbot_service.chatbot_service"):
            resultado = service.processar_webhook_ycloud(evento_inbound(tipo="image"))

        self.assertIsInstance(resultado, dict)
        self.assertIn("processed", resultado)

    def test_evento_desconhecido_e_ignorado_sem_erro(self):
        service = self._servico()

        resultado = service.processar_webhook_ycloud({"type": "whatsapp.template.updated"})

        self.assertEqual(resultado["processed"], 0)

    def test_payload_sem_canal_nao_quebra(self):
        service = self._servico()
        service.canais.get_canal_by_phone_number_id.return_value = None

        resultado = service.processar_webhook_ycloud(evento_inbound())

        self.assertEqual(resultado["processed"], 0)

    def test_status_atualiza_provider_status_por_external_id(self):
        """Secao 14 - whatsapp.message.updated reaproveita external_id existente."""
        service = self._servico()

        resultado = service.processar_webhook_ycloud({
            "type": "whatsapp.message.updated",
            "whatsappMessage": {
                "id": "ycloud-msg-1",
                "wamid": "wamid.OUT1",
                "from": "+5511955575530",
                "to": "5511988887777",
                "status": "delivered",
            },
        })

        self.assertEqual(resultado["processed"], 1)
        service.mensagens.atualizar_por_external_id.assert_any_call(
            "ws-1", "ycloud-msg-1", {"provider_status": "delivered"}
        )


class YCloudEnvioTests(TestCase):
    """TESTE 6, 7 e 8 - envio de texto pela API YCloud."""

    def _provider(self):
        from app.providers.whatsapp_ycloud import WhatsAppYCloudProvider

        return WhatsAppYCloudProvider(api_key="chave-secreta", from_number="+5511955575530")

    def test_envio_usa_endpoint_header_e_corpo_corretos(self):
        provider = self._provider()
        resposta_http = MagicMock(status_code=200)
        resposta_http.json.return_value = {"id": "ycloud-1", "wamid": "wamid.OUT1"}

        with patch("app.providers.whatsapp_ycloud.requests.post", return_value=resposta_http) as post:
            retorno = provider.enviar_texto("5511988887777", "Resposta do agente")

        url = post.call_args.args[0] if post.call_args.args else post.call_args.kwargs["url"]
        self.assertEqual(url, "https://api.ycloud.com/v2/whatsapp/messages")

        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["X-API-Key"], "chave-secreta")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertNotIn("Authorization", headers)

        corpo = post.call_args.kwargs["json"]
        self.assertEqual(corpo["from"], "+5511955575530")
        self.assertEqual(corpo["to"], "+5511988887777")
        self.assertEqual(corpo["type"], "text")
        self.assertEqual(corpo["text"]["body"], "Resposta do agente")

        self.assertIsNotNone(post.call_args.kwargs.get("timeout"))
        self.assertEqual(retorno["messages"][0]["id"], "ycloud-1")

    def test_texto_do_agente_nao_e_alterado(self):
        provider = self._provider()
        texto = "  Ola! Posso te ajudar com o pedido 123?  "
        resposta_http = MagicMock(status_code=200)
        resposta_http.json.return_value = {"id": "ycloud-1"}

        with patch("app.providers.whatsapp_ycloud.requests.post", return_value=resposta_http) as post:
            provider.enviar_texto("5511988887777", texto)

        self.assertEqual(post.call_args.kwargs["json"]["text"]["body"], texto)

    def test_erro_401_vira_erro_controlado(self):
        from app.providers.whatsapp_ycloud import WhatsAppYCloudError

        provider = self._provider()
        resposta_http = MagicMock(status_code=401, text="unauthorized")

        with patch("app.providers.whatsapp_ycloud.requests.post", return_value=resposta_http):
            with self.assertRaises(WhatsAppYCloudError) as ctx:
                provider.enviar_texto("5511988887777", "oi")

        self.assertIn("401", str(ctx.exception))
        self.assertNotIn("chave-secreta", str(ctx.exception))

    def test_erro_429_e_5xx_viram_erro_controlado(self):
        from app.providers.whatsapp_ycloud import WhatsAppYCloudError

        provider = self._provider()
        for status in (429, 500, 503):
            resposta_http = MagicMock(status_code=status, text="erro")
            with patch("app.providers.whatsapp_ycloud.requests.post", return_value=resposta_http):
                with self.assertRaises(WhatsAppYCloudError):
                    provider.enviar_texto("5511988887777", "oi")

    def test_timeout_vira_erro_controlado(self):
        from app.providers.whatsapp_ycloud import WhatsAppYCloudError

        provider = self._provider()
        with patch("app.providers.whatsapp_ycloud.requests.post", side_effect=requests.Timeout("timeout")):
            with self.assertRaises(WhatsAppYCloudError):
                provider.enviar_texto("5511988887777", "oi")

    def test_api_key_ausente_vira_erro_controlado(self):
        from app.providers.whatsapp_ycloud import WhatsAppYCloudError, WhatsAppYCloudProvider

        provider = WhatsAppYCloudProvider(api_key="", from_number="+5511955575530")
        self.assertFalse(provider.configurado())
        with self.assertRaises(WhatsAppYCloudError):
            provider.enviar_texto("5511988887777", "oi")

    def test_erro_nao_vaza_credenciais(self):
        from app.providers.whatsapp_ycloud import WhatsAppYCloudError

        provider = self._provider()
        resposta_http = MagicMock(status_code=400, text="Bad Request chave-secreta")

        with patch("app.providers.whatsapp_ycloud.requests.post", return_value=resposta_http):
            with self.assertRaises(WhatsAppYCloudError) as ctx:
                provider.enviar_texto("5511988887777", "oi")

        self.assertNotIn("chave-secreta", str(ctx.exception))


class ProviderSelectionTests(TestCase):
    """Secao 13 - selecao de provider com default Meta preservado."""

    def _servico(self):
        from app.services.whatsapp_service import WhatsAppService

        return WhatsAppService()

    def test_default_continua_meta(self):
        from app.providers.whatsapp_meta import WhatsAppMetaProvider

        with patch("app.config.settings.WHATSAPP_PROVIDER", "meta"):
            provider = self._servico()._provider_for_canal(canal_fake())
        self.assertIsInstance(provider, WhatsAppMetaProvider)

    def test_variavel_ausente_continua_meta(self):
        from app.providers.whatsapp_meta import WhatsAppMetaProvider

        with patch("app.config.settings.WHATSAPP_PROVIDER", ""):
            provider = self._servico()._provider_for_canal(canal_fake())
        self.assertIsInstance(provider, WhatsAppMetaProvider)

    def test_ycloud_selecionado_por_env(self):
        from app.providers.whatsapp_ycloud import WhatsAppYCloudProvider

        with patch("app.config.settings.WHATSAPP_PROVIDER", "ycloud"):
            provider = self._servico()._provider_for_canal(canal_fake())
        self.assertIsInstance(provider, WhatsAppYCloudProvider)

    def test_resposta_do_agente_sai_pelo_provider_ycloud(self):
        service = self._servico()
        service.canais = MagicMock()
        service.mensagens = MagicMock()
        service.canais.get_canal.return_value = canal_fake()
        conversa = {
            "id": "conv-1",
            "workspace_id": "ws-1",
            "canal_id": "ch-wa-ycloud",
            "contact_phone": "5511988887777",
        }

        resposta_http = MagicMock(status_code=200)
        resposta_http.json.return_value = {"id": "ycloud-out-1"}

        with patch("app.config.settings.WHATSAPP_PROVIDER", "ycloud"), \
             patch("app.providers.whatsapp_ycloud.YCLOUD_API_KEY", "chave-secreta"), \
             patch("app.providers.whatsapp_ycloud.YCLOUD_WHATSAPP_FROM", "+5511955575530"), \
             patch("app.providers.whatsapp_ycloud.requests.post", return_value=resposta_http) as post:
            resultado = service.enviar_para_conversa(conversa, "Resposta do agente", "msg-1")

        self.assertTrue(resultado["sent"])
        self.assertEqual(resultado["externalId"], "ycloud-out-1")
        self.assertEqual(post.call_args.kwargs["json"]["text"]["body"], "Resposta do agente")


class MetaRegressionTests(TestCase):
    """TESTE 10 - rotas e comportamento Meta preservados."""

    def setUp(self):
        self.client = TestClient(app)

    def test_rota_meta_continua_registrada(self):
        rotas = {(r.path, m) for r in app.routes if hasattr(r, "methods") for m in r.methods}
        self.assertIn(("/webhooks/whatsapp", "POST"), rotas)
        self.assertIn(("/webhooks/whatsapp", "GET"), rotas)

    def test_rota_ycloud_registrada_sem_get(self):
        rotas = {(r.path, m) for r in app.routes if hasattr(r, "methods") for m in r.methods}
        self.assertIn(("/webhooks/ycloud/whatsapp", "POST"), rotas)
        self.assertNotIn(("/webhooks/ycloud/whatsapp", "GET"), rotas)

    def test_post_meta_continua_processando(self):
        payload = {"object": "whatsapp_business_account", "entry": []}
        with patch("app.routes.webhooks.whatsapp_service") as service, \
             patch("app.providers.whatsapp_meta.META_APP_SECRET", ""):
            service.processar_webhook.return_value = {"processed": 0}
            resposta = self.client.post("/webhooks/whatsapp", json=payload)

        self.assertEqual(resposta.status_code, 200)
        self.assertTrue(resposta.json()["success"])
        service.processar_webhook.assert_called_once()

    def test_get_meta_continua_respondendo(self):
        resposta = self.client.get("/webhooks/whatsapp")
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.json()["status"], "ok")

    def test_service_meta_continua_ignorando_payload_estranho(self):
        from app.services.whatsapp_service import WhatsAppService

        service = WhatsAppService()
        self.assertEqual(service.processar_webhook({"object": "outra_coisa"}), {"processed": 0})
