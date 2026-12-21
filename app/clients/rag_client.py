import asyncio
import logging

import httpx
from opentelemetry import propagate

from app.core.settings import RagClientSettings
from app.exceptions.rag import RagUnavailableError

logger = logging.getLogger('vera_mcp_service')

SEARCH_PATH = '/api/v1/search'
HEALTH_PATH = '/api/v1/health'


class RagClient:
    """Клиент RAG Service (`POST /api/v1/search`, `vera_rag_service/README.md`).

    Не ретраит сам — Agent Service уже ретраит вызов тула целиком, а RAG
    Service ретраит embedding/reranker внутри себя; собственный слой
    ретраев здесь был бы "ретраями в квадрате" (MCP_SERVICE_PLAN.md, раздел 0.1).
    """

    def __init__(self, httpx_client: httpx.AsyncClient, settings: RagClientSettings) -> None:
        self._httpx_client = httpx_client
        self._settings = settings

    async def search(self, query: str, top_k: int) -> dict:
        """Семантический поиск по базе знаний.

        Args:
            query: текст запроса пользователя.
            top_k: сколько чанков вернуть после переранжирования.

        Returns:
            `{"chunks": [...]}` — пустой список `chunks` валиден ("нет ответа
            на этот вопрос"), не ошибка.

        Raises:
            RagUnavailableError: сеть/таймаут/`5xx`/`429`/неожиданный формат
                ответа — единое исключение для вызывающего тула, который
                должен пробросить его дальше, не превращать в `dict` с
                полем ошибки (MCP_SERVICE_PLAN.md, раздел 0.1).
        """
        # Не логируем текст query на INFO — потенциально чувствительные
        # данные о здоровье/инвалидности (MCP_SERVICE_PLAN.md, раздел 0.3).
        logger.info('🔍 Запрос к RAG Service: query_length=%d top_k=%d', len(query), top_k)

        timeout = self._settings.rag_search_timeout_seconds
        try:
            headers = {'X-API-Key': self._settings.rag_service_api_key.get_secret_value()}
            propagate.inject(headers)
            async with asyncio.timeout(timeout):
                response = await self._httpx_client.post(
                    f'{self._settings.rag_service_url}{SEARCH_PATH}',
                    json={'query': query, 'top_k': top_k},
                    headers=headers,
                    timeout=timeout,
                )
        except (TimeoutError, httpx.TimeoutException) as error:
            logger.warning('⚠️ RAG Service не завершил поиск за %g с', timeout)
            raise RagUnavailableError(f'Таймаут поиска RAG ({timeout:g} с)') from error
        except httpx.HTTPError as error:
            logger.warning('⚠️ RAG Service недоступен (сетевая ошибка): %s', error)
            raise RagUnavailableError(str(error)) from error

        if response.status_code >= 400:
            # Тело ошибки не логируем и не вкладываем в исключение: FastAPI
            # validation response может повторять пользовательский input, а
            # исключение дополнительно записывается в Phoenix MCP-span.
            logger.warning('⚠️ RAG Service вернул ошибку HTTP %d', response.status_code)
            raise RagUnavailableError(f'RAG Service вернул HTTP {response.status_code}')

        try:
            payload = response.json()
        except ValueError as error:
            logger.warning('⚠️ RAG Service вернул невалидный JSON: %s', error)
            raise RagUnavailableError(f'Невалидный JSON в ответе: {error}') from error

        if not isinstance(payload, dict) or 'chunks' not in payload:
            logger.warning('⚠️ RAG Service вернул ответ без поля chunks')
            raise RagUnavailableError('Неожиданный формат ответа RAG Service')

        logger.info('✅ RAG Service вернул %d чанков', len(payload['chunks']))
        return payload

    async def check_health(self) -> bool:
        """`GET /api/v1/health` — используется реестром health-check'ов
        (`app/health.py`, MCP_SERVICE_PLAN.md, Этап 4). Без авторизации,
        как и на стороне RAG Service (`vera_rag_service/README.md`).

        Любой сбой (сеть/таймаут/не-200) трактуется как недоступность —
        `GET /health` этого сервиса не должен падать из-за деталей ошибки,
        только знать факт "недоступен".
        """
        timeout = self._settings.rag_health_timeout_seconds
        try:
            async with asyncio.timeout(timeout):
                response = await self._httpx_client.get(
                    f'{self._settings.rag_service_url}{HEALTH_PATH}',
                    timeout=timeout,
                )
        except (TimeoutError, httpx.HTTPError) as error:
            logger.warning('⚠️ RAG Service health-check не прошёл: %s', type(error).__name__)
            return False
        return response.status_code == httpx.codes.OK
