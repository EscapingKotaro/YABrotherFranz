# app/services/clients/crm_client.py
import httpx
import logging
from typing import Optional, List
from app.config import settings
from app.schemas.crm_api import (
    CreateChatRequest, CreateChatResponse,
    AddMessageRequest, AddMessageResponse,
    PendingTasksResponse, UpdateTaskStatusRequest
)
from app.core.retry import retry_with_backoff

logger = logging.getLogger(__name__)

class RealCrmClient:
    """Реальный клиент для работы с CRM API"""
    
    def __init__(self):
        self.base_url = settings.crm_api_url.rstrip("/")
        self.api_key = settings.crm_api_key
        self.timeout = httpx.Timeout(10.0, connect=5.0)
        
        # HTTP-клиент с пулингом соединений
        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout,
            headers={
                "X-API-Key": self.api_key,
                "Content-Type": "application/json"
            }
        )
    
    # RealCrmClient
    async def create_chat(self, payload: dict) -> dict:
        r = await self.client.post("/api/chats/create/", json=payload); r.raise_for_status(); return r.json()
    async def add_message(self, payload: dict) -> dict:
        r = await self.client.post("/api/chats/add-message/", json=payload); r.raise_for_status(); return r.json()
    async def add_messages_batch(self, messages: list) -> dict:
        r = await self.client.post("/api/chats/add-messages-batch/", json={"messages": messages}); r.raise_for_status(); return r.json()
    async def get_pending_tasks(self, marketplace: str, limit: int = 50) -> dict:
        r = await self.client.get("/api/tasks/pending/", params={"marketplace": marketplace, "limit": limit}); r.raise_for_status(); return r.json()
    async def update_task_status(self, payload: dict) -> dict:
        r = await self.client.post("/api/tasks/update-status/", json=payload); r.raise_for_status(); return r.json()

    async def add_message_with_media(
        self, payload: dict, *, kind: str, filename: str, content: bytes, mime: str
    ) -> dict:
        """Одиночный эндпоинт с файлом. kind = 'image' | 'video'."""
        r = await self.client.post(
            "/api/chats/add-message/",
            data=payload,
            files={kind: (filename, content, mime)},
            headers={"Content-Type": None},  # 🔥 иначе дефолтный application/json убьёт multipart
        )
        r.raise_for_status()
        return r.json()
    
    async def close(self):
        """Закрытие HTTP-клиента"""
        await self.client.aclose()


class MockCrmClient:
    """Мок-клиент для тестирования (🔥 РЕЖИМ ЕБАША В КОНСОЛЬ)"""
    
    async def create_chat(self, request: CreateChatRequest) -> CreateChatResponse:
        logger.info(f"[MOCK_CRM] POST /api/chats/create/")
        logger.info(f"[MOCK_CRM] Payload: {request.model_dump()}")
        logger.info("[MOCK_CRM] ✅ Chat 'created' with id=99999, public_token='mock_token_123'")
        
        return CreateChatResponse(
            success=True,
            action="chat_created",
            message="Mock chat created",
            chat_id=99999,
            public_token="mock_token_123",
            external_chat_id=request.external_chat_id,
            chat_url=f"https://chats.mock.local/c/mock_token_123"
        )
    
    async def add_message(self, request: AddMessageRequest) -> AddMessageResponse:
        logger.info(f"[MOCK_CRM] POST /api/chats/add-message/")
        logger.info(f"[MOCK_CRM] Payload: {request.model_dump()}")
        logger.info("[MOCK_CRM] ✅ Message 'added' with id=88888")
        
        return AddMessageResponse(
            success=True,
            message="Mock message added",
            message_id=88888,
            chat_id=99999
        )
    
    async def get_pending_tasks(self, marketplace: str, limit: int = 50) -> PendingTasksResponse:
        logger.info(f"[MOCK_CRM] GET /api/tasks/pending/?marketplace={marketplace}&limit={limit}")
        logger.info("[MOCK_CRM] ✅ Returning 0 pending tasks (mock)")
        
        return PendingTasksResponse(
            success=True,
            marketplace=marketplace,
            count=0,
            tasks=[]
        )
    
    async def update_task_status(self, request: UpdateTaskStatusRequest) -> dict:
        logger.info(f"[MOCK_CRM] POST /api/tasks/update-status/")
        logger.info(f"[MOCK_CRM] Payload: {request.model_dump()}")
        logger.info("[MOCK_CRM] ✅ Task status 'updated'")
        
        return {"success": True, "message": "Mock task updated"}
    
    async def close(self):
        logger.info("[MOCK_CRM] Client closed")
