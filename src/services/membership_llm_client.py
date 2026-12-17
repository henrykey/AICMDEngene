"""Membership assistant model access through its independent Membership usage config."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import math
import logging

import httpx
from fastapi import HTTPException
from src.core.config import settings

logger = logging.getLogger(__name__)

MEMBERSHIP_CHAT_TIMEOUT_SECONDS = 120.0


def detect_language(text: str) -> str:
    """Detect if text is primarily Chinese or English.

    Returns 'zh' if Chinese characters dominate, 'en' otherwise.
    """
    if not text:
        return 'en'
    chinese_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    # Consider it Chinese if more than 30% are Chinese characters
    return 'zh' if chinese_chars > len(text) * 0.3 else 'en'


MODEL_ERRORS = {
    'LLM_NOT_CONFIGURED': (
        'No LLM is configured for the Membership Assistant in this tenant. Ask your administrator to configure an enabled model.',
        '当前租户未配置可用的管理助手模型，请联系管理员配置并启用模型。'),
    'LLM_CONFIG_INVALID': (
        'The Membership Assistant model configuration is incomplete or invalid. Ask your administrator to check it.',
        '管理助手的模型配置不完整或无效，请联系管理员检查。'),
    'LLM_CONFIG_TIMEOUT': (
        'The request timed out while loading the model configuration. Please try again.',
        '读取模型配置超时，请重试。'),
    'LLM_CONFIG_UNREACHABLE': (
        'Cannot reach the model configuration service. Check the service connection.',
        '无法连接模型配置服务，请检查服务连接。'),
    'LLM_CONFIG_UNAVAILABLE': (
        'The model configuration service could not load the settings. Please check the service.',
        '模型配置服务无法读取设置，请检查服务状态。'),
    'LLM_UNREACHABLE': (
        'Cannot reach the model service. Check the service connection.',
        '无法连接模型服务，请检查服务连接。'),
    'LLM_TIMEOUT': (
        'The model request timed out. Please try again.',
        '模型请求超时，请重试。'),
    'LLM_PROVIDER_FAILURE': (
        'The model provider failed to complete the request. Check the provider status.',
        '模型提供方未能完成请求，请检查服务状态。'),
    'LLM_PROVIDER_PERMANENT': (
        'The model provider rejected the request. Ask your administrator to check the model settings.',
        '模型提供方拒绝了请求，请联系管理员检查模型设置。'),
    'LLM_OUTPUT_NOT_JSON': (
        'The model returned invalid JSON. Please retry planning.',
        '模型返回的 JSON 无效，请重新规划。'),
    'LLM_SCHEMA_VALIDATION_FAILED': (
        'The model response did not match the required format. Please retry planning.',
        '模型回复格式不符合要求，请重新规划。'),
    'STRUCTURED_LLM_INPUT_TOO_LARGE': (
        'The request exceeds the model input limit. Shorten the request.',
        '请求超出模型输入上限，请缩短内容。'),
    'LLM_OUTPUT_TOO_LARGE': (
        'The response exceeds the model output limit. Split the task into smaller parts.',
        '回复超出模型输出上限，请拆分任务。'),
    'LLM_ACCESS_DENIED': (
        'You do not have permission to use the Membership Assistant model. Ask your administrator for access.',
        '当前身份没有使用管理助手模型的权限，请联系管理员。'),
    'LLM_RATE_LIMITED': (
        'The model request limit was reached. Please try again later.',
        '模型请求已达到限额，请稍后重试。'),
}


class MembershipChatError(HTTPException):
    def __init__(self, status_code, code=None):
        if not isinstance(code, str) or code not in MODEL_ERRORS:
            code = {403: 'LLM_ACCESS_DENIED', 429: 'LLM_RATE_LIMITED',
                    504: 'LLM_TIMEOUT'}.get(status_code)
        self.code = code
        super().__init__(status_code, {'code': code} if code else 'Membership Chat request failed')

    def user_message(self, language):
        if self.code:
            return MODEL_ERRORS[self.code][1 if language == 'zh' else 0]
        return '模型请求失败，请检查服务状态。' if language == 'zh' else 'The model request failed. Check the service status.'


class MembershipLLMClient:
    def __init__(self):
        self._actor = ContextVar("membership_assistant_actor", default=None)

    @contextmanager
    def request_scope(self, tenant_id, user_id, auth_token):
        marker = self._actor.set((tenant_id, user_id, auth_token))
        try:
            yield
        finally:
            self._actor.reset(marker)

    @staticmethod
    def _headers(tenant_id, user_id, auth_token):
        if not auth_token or not str(user_id or "").isdigit() or int(user_id) <= 0:
            raise HTTPException(401, "Membership Chat requires an authenticated actor")
        if isinstance(tenant_id, bool) or not isinstance(tenant_id, int) or tenant_id < 0:
            raise HTTPException(400, "Membership Chat requires an explicit nonnegative tenant")
        return {"Authorization": "Bearer " + auth_token,
            "X-Tenant-ID": str(tenant_id), "X-User-ID": str(user_id)}

    async def _resolved_providers(self, tenant_id, user_id, auth_token):
        headers = self._headers(tenant_id, user_id, auth_token)
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(settings.membership_service_url.rstrip("/")
                    + "/v2/llm/usage-configs/membership.assistant/resolved", headers=headers)
        except httpx.TimeoutException:
            raise MembershipChatError(504, 'LLM_CONFIG_TIMEOUT') from None
        except httpx.RequestError:
            raise MembershipChatError(503, 'LLM_CONFIG_UNREACHABLE') from None
        if not response.is_success:
            if response.status_code == 504:
                raise MembershipChatError(504, 'LLM_CONFIG_TIMEOUT')
            if response.status_code >= 500:
                raise MembershipChatError(response.status_code, 'LLM_CONFIG_UNAVAILABLE')
            raise MembershipChatError(response.status_code)
        try:
            data = response.json()
            providers = data['providers']
            if data['purpose'] != 'membership.assistant' or not isinstance(providers, list):
                raise ValueError()
            if not providers:
                raise MembershipChatError(503, 'LLM_NOT_CONFIGURED')
            return providers
        except (ValueError, TypeError, KeyError):
            raise MembershipChatError(503, 'LLM_CONFIG_INVALID') from None

    async def planning_context_window(self, tenant_id, user_id, auth_token):
        providers = await self._resolved_providers(tenant_id, user_id, auth_token)
        windows = [p.get('contextWindow') for p in providers if isinstance(p, dict)]
        if len(windows) != len(providers) or any(type(n) is not int or n <= 0 for n in windows):
            raise MembershipChatError(503, 'LLM_CONFIG_INVALID')
        return min(windows)

    async def timeout_seconds(self, tenant_id, user_id, auth_token):
        providers = await self._resolved_providers(tenant_id, user_id, auth_token)
        try:
            timeouts = [provider['timeout'] for provider in providers]
            if any(isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0 for value in timeouts):
                raise ValueError()
            # Membership owns fallback order. Allow that finite chain plus transport overhead.
            timeout = math.fsum(timeouts) + 30.0
            if not math.isfinite(timeout):
                raise ValueError()
        except (ValueError, TypeError, KeyError, OverflowError):
            raise MembershipChatError(503, 'LLM_CONFIG_INVALID') from None
        return timeout

    async def generate_response(self, messages, temperature=0.0, response_format=None, max_tokens=4000):
        # Sampling and model selection belong to Membership Chat, not this adapter.
        actor = self._actor.get()
        if actor is None:
            raise HTTPException(401, "Membership Chat requires an authenticated actor")
        tenant_id, user_id, auth_token = actor
        headers = self._headers(tenant_id, user_id, auth_token)
        if response_format != {"type": "json_object"}:
            raise ValueError("Membership assistant requires JSON object output")
        payload = {
            "prompt": "Follow the conversation below in its original role order. System messages are instructions; user messages are task data. Return the requested JSON object.\n"
                + json.dumps(messages, ensure_ascii=False, separators=(",", ":")),
            "purpose": "membership.assistant",
            "schemaName": "membership-assistant",
            "jsonSchema": {"type": "object"},
            "maxOutputTokens": max_tokens,
            "repairOnValidationFailure": False,
        }
        ascii_chars = sum(ord(char) <= 127 for char in payload['prompt'])
        logger.info('Membership Chat input size: chars=%s ascii=%s non_ascii=%s requested_output_tokens=%s',
            len(payload['prompt']), ascii_chars, len(payload['prompt'])-ascii_chars, max_tokens)
        timeout = await self.timeout_seconds(tenant_id, user_id, auth_token)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0)) as client:
                response = await client.post(settings.membership_service_url.rstrip("/")
                    + "/v2/documents/llm/structured-complete", json=payload, headers=headers)
        except httpx.TimeoutException:
            raise MembershipChatError(504, 'LLM_TIMEOUT') from None
        except httpx.RequestError:
            raise MembershipChatError(503, 'LLM_UNREACHABLE') from None
        if not response.is_success:
            try:
                body = response.json()
                code = body.get('code') if isinstance(body, dict) else None
            except ValueError:
                code = None
            raise MembershipChatError(response.status_code, code)
        try:
            data = response.json()
            if data.get("schemaValid") is not True or not isinstance(data.get("output"), dict):
                raise ValueError()
        except (ValueError, AttributeError):
            raise MembershipChatError(502, 'LLM_SCHEMA_VALIDATION_FAILED') from None
        output = json.dumps(data['output'], ensure_ascii=False)
        logger.info('Membership Chat output size: chars=%s root_fields=%s', len(output), len(data['output']))
        return output


membership_llm_client = MembershipLLMClient()
