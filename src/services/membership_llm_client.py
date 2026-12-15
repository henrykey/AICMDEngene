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


class MembershipChatError(HTTPException):
    def __init__(self, status_code, code=None):
        self.code = code if code in (
            'LLM_OUTPUT_NOT_JSON', 'LLM_SCHEMA_VALIDATION_FAILED', 'STRUCTURED_LLM_INPUT_TOO_LARGE') else None
        super().__init__(status_code, 'Membership Chat request failed')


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
        except httpx.RequestError:
            raise HTTPException(503, "Membership Chat configuration unavailable") from None
        if not response.is_success:
            raise MembershipChatError(response.status_code)
        try:
            data = response.json()
            providers = data['providers']
            if data['purpose'] != 'membership.assistant' or not isinstance(providers, list) or not providers:
                raise ValueError()
            return providers
        except (ValueError, TypeError, KeyError):
            raise HTTPException(503, "Membership Chat configuration unavailable") from None

    async def planning_context_window(self, tenant_id, user_id, auth_token):
        providers = await self._resolved_providers(tenant_id, user_id, auth_token)
        windows = [p.get('contextWindow') for p in providers if isinstance(p, dict)]
        if len(windows) != len(providers) or any(type(n) is not int or n <= 0 for n in windows):
            raise HTTPException(503, "Membership Chat context window unavailable")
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
            raise HTTPException(503, "Membership Chat configuration unavailable") from None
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
        except httpx.RequestError:
            raise HTTPException(503, "Membership Chat transport unavailable") from None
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
            raise HTTPException(502, "Membership Chat returned invalid structured output") from None
        output = json.dumps(data['output'], ensure_ascii=False)
        logger.info('Membership Chat output size: chars=%s root_fields=%s', len(output), len(data['output']))
        return output


membership_llm_client = MembershipLLMClient()
