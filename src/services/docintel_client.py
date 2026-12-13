import httpx
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class DocIntelClient:
    """Client for Membership DocIntel command corpus APIs."""

    def __init__(
        self,
        base_url: str,
        search_path: str = "/v2/documents/search",
        command_sync_path: str = "/v2/documents/commands/sync/batch",
        command_delete_path: str = "/v2/documents/commands/delete",
        api_key: str = "",
        timeout_ms: int = 10000,
        category_prefix: str = "cmdengine.command",
    ):
        self.base_url = base_url.rstrip("/")
        self.search_path = search_path
        self.command_sync_path = command_sync_path
        self.command_delete_path = command_delete_path
        self.api_key = api_key
        self.timeout = max(timeout_ms / 1000.0, 1.0)
        self.category_prefix = category_prefix.rstrip(".")

    def _headers(
        self,
        tenant_id: int,
        user_id: Optional[str] = None,
        auth_token: Optional[str] = None,
    ) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "X-Tenant-ID": str(tenant_id),
        }
        if user_id:
            headers["X-User-ID"] = str(user_id)
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"
        elif self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _categories_for_source_types(self, source_types: Optional[List[str]]) -> List[str]:
        if not source_types:
            return [f"{self.category_prefix}.membership", f"{self.category_prefix}.mcp"]
        categories: List[str] = []
        if "command" in source_types:
            categories.append(f"{self.category_prefix}.membership")
        if "mcp_tool" in source_types:
            categories.append(f"{self.category_prefix}.mcp")
        return categories or [self.category_prefix]

    @staticmethod
    def _raise_for_status_with_body(response: httpx.Response, operation: str) -> None:
        if response.is_success:
            return
        logger.error("DocIntel %s failed status=%s", operation, response.status_code)
        response.raise_for_status()

    async def search_commands(
        self,
        query: str,
        tenant_id: int,
        top_k: int = 20,
        source_types: Optional[List[str]] = None,
        source_names: Optional[List[str]] = None,
        user_id: Optional[str] = None,
        auth_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "query": query,
            "searchMode": "TWO_STAGE",
            "topK": top_k,
            "n2": max(5, top_k),
            "searchChunks": False,
            "categories": self._categories_for_source_types(source_types),
            "entityType": "command",
            "metadataFilters": {"entity_type": "command"},
        }
        if source_types:
            payload["metadataFilters"]["source_type"] = source_types
        if source_names:
            payload["metadataFilters"]["source_name"] = source_names
        if self.search_path.rstrip('/').endswith('/search/commands'):
            payload = {'query': query, 'searchMode': 'TWO_STAGE', 'topK': top_k, 'n2': max(5, top_k),
                       'sourceTypes': source_types, 'sourceNames': source_names,
                       'categories': self._categories_for_source_types(source_types)}

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{self.base_url}{self.search_path}",
                headers=self._headers(tenant_id, user_id, auth_token),
                json=payload,
            )
            self._raise_for_status_with_body(response, 'search_commands')
        return response.json()

    async def system_publication_status(self, user_id=None, auth_token=None):
        if not auth_token:
            raise ValueError('Root session token required')
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(f'{self.base_url}/v2/documents/commands/system/publication',
                                        headers=self._headers(0, user_id, auth_token))
            response.raise_for_status()
        return response.json()

    async def set_system_library_enabled(self, enabled, user_id=None, auth_token=None):
        if not auth_token:
            raise ValueError('Root session token required')
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.put(f'{self.base_url}/v2/documents/commands/system/enabled',
                                        headers=self._headers(0, user_id, auth_token), json={'enabled': enabled})
            response.raise_for_status()
        return response.json()

    async def begin_system_publication(self, publication_id, revision, source_hash, command_count,
                                       user_id=None, auth_token=None):
        return await self._system_publication_request(
            '/publication/begin', {'publicationId': publication_id, 'revision': revision,
                                   'sourceHash': source_hash, 'commandCount': command_count},
            publication_id, 'SYNCING', user_id, auth_token)

    async def finish_system_publication(self, publication_id, success, user_id=None, auth_token=None):
        action = 'complete' if success else 'fail'
        return await self._system_publication_request(
            f'/publication/{publication_id}/{action}', None, publication_id,
            'READY' if success else 'FAILED', user_id, auth_token)

    async def _system_publication_request(self, path, payload, publication_id, expected_status, user_id, auth_token):
        if not auth_token:
            raise ValueError('Root session token required for system command publication')
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f'{self.base_url}/v2/documents/commands/system{path}',
                headers=self._headers(0, user_id, auth_token), json=payload)
            response.raise_for_status()
        body = response.json()
        if body.get('publication_id') != publication_id or body.get('status') != expected_status:
            raise ValueError('Invalid system publication acknowledgment')
        return body

    async def search_system_commands(self, query, tenant_id, top_k=20, source_types=None,
                                     user_id=None, auth_token=None):
        if not auth_token or isinstance(tenant_id, bool) or not isinstance(tenant_id, int) or tenant_id <= 0:
            raise ValueError('Authenticated business tenant required for shared command retrieval')
        payload = {'query': query, 'searchMode': 'TWO_STAGE', 'topK': top_k, 'n2': max(5, top_k)}
        if source_types:
            payload['sourceTypes'] = source_types
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f'{self.base_url}/v2/documents/commands/system/search',
                headers=self._headers(tenant_id, user_id, auth_token), json=payload)
            response.raise_for_status()
        return response.json()

    async def bulk_upsert_command_documents(
        self,
        tenant_id: int,
        documents: List[Dict[str, Any]],
        user_id: Optional[str] = None,
        auth_token: Optional[str] = None,
    ) -> int:
        if not documents:
            return 0

        # System publication indexes a batch synchronously, including embeddings.
        timeout = max(self.timeout, 120.0) if tenant_id == 0 else self.timeout
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{self.base_url}{self.command_sync_path}",
                headers=self._headers(tenant_id, user_id, auth_token),
                json={"documents": documents},
            )
            self._raise_for_status_with_body(response, 'bulk_upsert_command_documents')
        body = response.json() if response.content else {}
        if tenant_id == 0 and (type(body.get("synced")) is not int or body["synced"] != len(documents)):
            raise ValueError("Incomplete system command synchronization response")
        return int(body.get("synced", len(documents)))

    async def delete_command_documents(
        self,
        tenant_id: int,
        external_ids: List[str],
        user_id: Optional[str] = None,
        auth_token: Optional[str] = None,
    ) -> int:
        if not external_ids:
            return 0

        timeout = max(self.timeout, 120.0) if tenant_id == 0 else self.timeout
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{self.base_url}{self.command_delete_path}",
                headers=self._headers(tenant_id, user_id, auth_token),
                json={"externalIds": external_ids},
            )
            self._raise_for_status_with_body(response, 'delete_command_documents')
        body = response.json() if response.content else {}
        return int(body.get("deleted", len(external_ids)))

    async def has_command_source(
        self,
        tenant_id: int,
        source_name: str,
        user_id: Optional[str] = None,
        auth_token: Optional[str] = None,
    ) -> bool:
        response = await self.search_commands(
            query="Command",
            tenant_id=tenant_id,
            top_k=1,
            source_types=["command"],
            source_names=[source_name],
            user_id=user_id,
            auth_token=auth_token,
        )
        results = response.get("results", []) or []
        return len(results) > 0

    async def load_membership_skill(self, tenant_id, user_id=None, auth_token=None, reference=None):
        """Read fixed business guidance through Membership's authorized Skill reader."""
        from fastapi import HTTPException
        import re
        name = 'membership-management'
        if not auth_token or isinstance(tenant_id, bool) or not isinstance(tenant_id, int) or tenant_id <= 0:
            raise HTTPException(401, 'Authenticated business tenant required for system Skill')

        def valid(value):
            return (isinstance(value, dict) and value.get('name') == name
                and isinstance(value.get('version'), str)
                and re.fullmatch(r'[A-Za-z0-9._-]{1,64}', value['version']) and value['version'] not in ('.', '..')
                and isinstance(value.get('hash'), str) and re.fullmatch(r'[0-9a-f]{64}', value['hash']))

        if reference is not None and not valid(reference):
            raise HTTPException(409, 'Invalid saved system Skill reference')
        params = {key: reference[key] for key in ('version', 'hash')} if reference else None
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(self.base_url + '/v2/skills/system/membership-management/instructions',
                    headers=self._headers(tenant_id, user_id, auth_token), params=params)
                response.raise_for_status()
                body = response.json()
        except httpx.HTTPStatusError as error:
            code = error.response.status_code
            raise HTTPException(code if code in (401, 403) else 503, 'System Skill is unavailable') from None
        except (httpx.HTTPError, ValueError):
            raise HTTPException(503, 'System Skill could not be read') from None
        if not valid(body):
            raise HTTPException(502, 'Invalid system Skill identity')
        selected = {key: body[key] for key in ('name', 'version', 'hash')}
        if reference is not None and selected != reference:
            raise HTTPException(409, 'Saved system Skill identity changed')
        if (not isinstance(body.get('text'), str) or not body['text'].strip()
                or len(body['text'].encode('utf-8')) > 65536):
            raise HTTPException(502, 'System Skill instructions are invalid or exceed 64 KiB')
        return {'reference': selected, 'text': body['text']}
