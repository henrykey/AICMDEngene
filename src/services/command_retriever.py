import logging
from typing import Any, Dict, List, Optional

from src.services.docintel_client import DocIntelClient
from src.services.system_command_library import LIBRARY_NAME

logger = logging.getLogger(__name__)

# Member readbacks verify org affiliation and role assignment after writes.
MEMBER_READBACK_COMMANDS = ('GET /v2/members/{id}/orgs', 'GET /v2/members/{id}/roles')


class CommandRetriever:
    """Retrieve the most relevant commands/tools from DocIntel."""

    def __init__(
        self,
        docintel_client: Optional[DocIntelClient] = None,
        retrieval_top_k: int = 30,
        prompt_top_k: int = 15,
        remote_min_results: int = 1,
        remote_min_top_score: float = 0.0,
        timeout: int = 30,
        system_library=None,
    ):
        self.docintel_client = docintel_client
        self.system_library = system_library
        self.retrieval_top_k = retrieval_top_k
        self.prompt_top_k = prompt_top_k
        self.remote_min_results = remote_min_results
        self.remote_min_top_score = remote_min_top_score
        self.timeout = timeout

    def _to_planner_command_from_remote(self, result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        metadata = result.get("metadata", {}) or {}
        command = metadata.get("command")
        if not command:
            return None
        parameter_names = metadata.get("parameter_names") or []
        return {
            "command": command,
            "summary": result.get("title", ""),
            "description": result.get("chunkText") or result.get("content") or result.get("title", ""),
            "parameters": [{"name": name} for name in parameter_names if name],
            "riskLevel": metadata.get("risk_level", "normal"),
            "sourceType": metadata.get("source_type"),
            "sourceName": metadata.get("source_name"),
            "tags": metadata.get("tags", []),
        }

    @staticmethod
    def _ensure_member_readbacks(candidates: List[Dict[str, Any]], inventory: Dict[str, Any]) -> List[Dict[str, Any]]:
        # Readbacks must reach the rerank pool: supplements appended after the prompt cut never get selected.
        if not inventory or not any('/v2/members' in str(candidate.get('command', '')) for candidate in candidates):
            return candidates
        present = {candidate.get('command') for candidate in candidates}
        missing = [inventory[name] for name in MEMBER_READBACK_COMMANDS if name in inventory and name not in present]
        return candidates + missing

    @staticmethod
    def _grant_contracts(candidates, inventory, source_types):
        if not inventory or (source_types and 'command' not in source_types):
            return candidates
        names = {row['command'] for row in candidates if row.get('sourceName') == LIBRARY_NAME}
        needed = []
        if names.intersection({'POST /v2/permissions', 'POST /v2/permissions/grant',
                               'POST /v2/roles/{id}/permissions'}):
            needed.extend(['POST /v2/permissions', 'GET /v2/permissions'])
        elif names.intersection({'GET /v2/roles/{id}/permissions', 'GET /v2/permissions/{id}'}):
            needed.append('GET /v2/permissions')
        if 'POST /v2/permissions/check' in names:
            needed.append('POST /v2/authz/check')
        if names.intersection({'GET /api/v1/resources/{systemCode}', 'POST /v2/resources'}):
            needed.append('GET /v2/resources')
        return candidates + [inventory[name] for name in needed if name not in names and name in inventory
                             and inventory[name]['sourceType'] == 'command'
                             and inventory[name].get('available') is not False]

    def _supplement_membership_commands(self, candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not any(str(candidate.get("command", "")).startswith("MCP.membership.") for candidate in candidates):
            return candidates

        existing = {candidate.get("command") for candidate in candidates}
        supplemented = list(candidates)
        helpers = [
            "MCP.membership.list_orgs",
            "MCP.membership.lookup_org",
            "MCP.membership.render_org_chart",
            "MCP.membership.list_roles",
            "MCP.membership.list_members",
            "MCP.membership.get_member_roles",
        ]
        for helper in helpers:
            if helper not in existing:
                supplemented.append({
                    "command": helper,
                    "summary": f"Helper command for {helper}",
                    "description": "Supplemented helper command for membership planning",
                    "parameters": [],
                    "riskLevel": "normal",
                    "sourceType": "mcp_tool",
                    "sourceName": "membership",
                    "tags": ["membership", "mcp", "helper"],
                })
        return supplemented

    def _matches_org_chart_intent(self, goal: str) -> bool:
        text = str(goal or "").strip().lower()
        if not text:
            return False
        keywords = [
            "organization structure",
            "organization chart",
            "org chart",
            "org tree",
            "organizational tree",
            "mermaid",
            "组织结构",
            "组织机构",
            "组织关系",
            "组织树",
            "机构关系",
            "机构结构",
        ]
        return any(keyword in text for keyword in keywords)

    def _prioritize_membership_commands_by_intent(self, candidates: List[Dict[str, Any]], goal: str) -> List[Dict[str, Any]]:
        if not self._matches_org_chart_intent(goal):
            return candidates

        preferred = []
        others = []
        preferred_commands = {
            "MCP.membership.render_org_chart",
            "MCP.membership.get_org_hierarchy",
            "MCP.membership.list_orgs",
            "MCP.membership.lookup_org",
        }
        for candidate in candidates:
            command = str(candidate.get("command", ""))
            if command in preferred_commands:
                preferred.append(candidate)
            else:
                others.append(candidate)
        return preferred + others

    @staticmethod
    def _system_contract(command):
        return {**{k: command[k] for k in ('command', 'summary', 'description', 'parameters', 'response_schema',
                                            'request_body', 'responses', 'components', 'security', 'tags', 'examples', 'input_schema',
                                            'output_description', 'use_cases', 'riskLevel', 'available') if k in command},
                'sourceType': command['source_type'], 'sourceName': LIBRARY_NAME}

    async def _system_and_tenant_results(self, client, goal, tenant_id, limit, source_types, source_names, user_id, auth_token):
        wants_system = not source_names or bool({'membership', LIBRARY_NAME}.intersection(source_names))
        if not wants_system:
            response = await client.search_commands(query=goal, tenant_id=tenant_id, top_k=limit, source_types=source_types,
                                                    source_names=source_names, user_id=user_id, auth_token=auth_token)
            return response.get('results', []) or [], {}
        state = await self.system_library.state()
        if state.get('sync_status') != 'synced' or not state.get('publication_id'):
            raise RuntimeError('System command library is not synchronized')
        shared = await client.search_system_commands(query=goal, tenant_id=tenant_id, top_k=limit,
                                                     source_types=source_types, user_id=user_id, auth_token=auth_token)
        commands = await self.system_library.commands(state)
        inventory = {command['command']: self._system_contract(command) for command in commands}
        results = []
        for hit in shared.get('results', []) or []:
            metadata = hit.get('metadata') or {}
            name = metadata.get('command')
            if (metadata.get('source_name') != LIBRARY_NAME or metadata.get('library_source_hash') != state['source_hash']
                    or metadata.get('library_revision') != state['revision'] or metadata.get('library_publication') != state['publication_id']
                    or name not in inventory):
                raise RuntimeError('System command retrieval returned a stale or foreign contract')
            if inventory[name].get('available') is not False:
                results.append(dict(hit, system_contract=inventory[name]))
        # Preserve explicit non-Membership tool sources; stale tenant Membership copies never override the system contract.
        others = [name for name in source_names or [] if name not in ('membership', LIBRARY_NAME)]
        if not source_names or others:
            response = await client.search_commands(query=goal, tenant_id=tenant_id, top_k=limit,
                                                    source_types=['mcp_tool'] if not source_types else source_types,
                                                    source_names=others or None, user_id=user_id, auth_token=auth_token)
            results.extend(hit for hit in response.get('results', []) or []
                           if (hit.get('metadata') or {}).get('source_name') not in ('membership', LIBRARY_NAME)
                           and (hit.get('metadata') or {}).get('command') not in inventory)
        after = await self.system_library.state()
        if after.get('sync_status') != 'synced' or after.get('publication_id') != state['publication_id'] or after.get('source_hash') != state['source_hash']:
            raise RuntimeError('System command library changed during retrieval')
        results.sort(key=lambda hit: float(hit.get('totalScore') or 0), reverse=True)
        return results, inventory

    async def _retrieve_remote(
        self,
        client: DocIntelClient,
        backend_name: str,
        goal: str,
        tenant_id: int,
        candidate_limit: Optional[int] = None,
        source_types: Optional[List[str]] = None,
        source_names: Optional[List[str]] = None,
        user_id: Optional[str] = None,
        auth_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not client:
            raise ValueError(f"{backend_name} client is not configured")

        limit = candidate_limit or self.retrieval_top_k
        inventory = {}
        if self.system_library is not None:
            results, inventory = await self._system_and_tenant_results(client, goal, tenant_id, limit, source_types, source_names, user_id, auth_token)
        else:
            response = await client.search_commands(
                query=goal, tenant_id=tenant_id, top_k=limit, source_types=source_types,
                source_names=source_names, user_id=user_id, auth_token=auth_token)
            results = response.get("results", []) or []
        raw_candidates = []
        seen = set()
        top_score = None
        for index, result in enumerate(results):
            if index == 0:
                try:
                    top_score = float(result.get("totalScore", 0.0))
                except Exception:
                    top_score = 0.0
            candidate = result.get("system_contract") or self._to_planner_command_from_remote(result)
            if candidate and candidate['command'] not in seen:
                seen.add(candidate['command'])
                raw_candidates.append(candidate)

        if len(raw_candidates) < self.remote_min_results:
            raise ValueError(f"DocIntel returned insufficient results: {len(raw_candidates)}")
        if top_score is not None and top_score < self.remote_min_top_score:
            raise ValueError(f"DocIntel top score below threshold: {top_score}")

        raw_candidates = self._ensure_member_readbacks(raw_candidates, inventory)
        raw_candidates = self._grant_contracts(raw_candidates, inventory, source_types)
        supplemented = self._supplement_membership_commands(raw_candidates)
        if inventory:
            supplemented = [inventory.get(command['command'], command) for command in supplemented
                            if not command['command'].startswith('MCP.membership.') or command['command'] in inventory]
        prompt_limit = candidate_limit if candidate_limit is not None else self.prompt_top_k
        prompt_candidates = self._prioritize_membership_commands_by_intent(supplemented, goal)[:prompt_limit]
        return {
            "raw_candidates": raw_candidates,
            "prompt_candidates": prompt_candidates,
            "diagnostics": {
                "retrieval_backend": backend_name,
                "remote_candidate_count": len(raw_candidates),
                "remote_top_score": top_score,
                "raw_candidate_count": len(raw_candidates),
                "prompt_candidate_count": len(prompt_candidates),
                "search_query_count": 1,
                "embedding_provider": backend_name,
                "embedding_model": f"{backend_name}-managed",
                "top_commands": [candidate.get("command", "") for candidate in prompt_candidates[:5]],
            }
        }

    async def retrieve(
        self,
        goal: str,
        tenant_id: int,
        candidate_limit: Optional[int] = None,
        source_types: Optional[List[str]] = None,
        source_names: Optional[List[str]] = None,
        user_id: Optional[str] = None,
        auth_token: Optional[str] = None,
        preferred_backend: Optional[str] = None,
        search_queries: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if preferred_backend not in (None, "auto", "docintel"):
            raise ValueError(f"Unsupported command retrieval backend: {preferred_backend}")
        if not self.docintel_client:
            raise RuntimeError("DocIntel command retrieval is not configured")
        queries = [goal] if search_queries is None else search_queries
        if (not isinstance(queries, list) or not 1 <= len(queries) <= 8
                or any(not isinstance(query, str) or not query.strip() or len(query) > 4000 for query in queries)):
            raise ValueError('Invalid command search queries')
        try:
            if len(queries) > 1:
                return await self._retrieve_multiple(goal, queries, tenant_id, candidate_limit, source_types,
                    source_names, user_id, auth_token)
            return await self._retrieve_remote(
                self.docintel_client,
                "docintel",
                queries[0],
                tenant_id,
                candidate_limit,
                source_types,
                source_names,
                user_id,
                auth_token,
            )
        except Exception as e:
            logger.error("DocIntel command retrieval failed tenant=%s error_type=%s", tenant_id, type(e).__name__)
            raise RuntimeError(f"DocIntel command retrieval is unavailable: {e}") from e

    async def _retrieve_multiple(self, goal, queries, tenant_id, candidate_limit, source_types,
                                 source_names, user_id, auth_token):
        shared = self.system_library is not None and (
            not source_names or bool({'membership', LIBRARY_NAME}.intersection(source_names)))
        before = await self.system_library.state() if shared else None
        batches = []
        for query in queries:
            batches.append(await self._retrieve_remote(self.docintel_client, 'docintel', query, tenant_id,
                candidate_limit, source_types, source_names, user_id, auth_token))
        if shared:
            after = await self.system_library.state()
            if after.get('sync_status') != 'synced' or any(before.get(key) != after.get(key)
                    for key in ('publication_id', 'source_hash', 'revision')):
                raise RuntimeError('System command library changed during multi-query retrieval')
        # Reciprocal rank fusion balances independently scored business outcomes.
        candidates, scores, raw = {}, {}, {}
        for batch in batches:
            raw.update({row['command']: row for row in batch['raw_candidates']})
            for rank, row in enumerate(batch['prompt_candidates'], 1):
                name = row['command']
                candidates.setdefault(name, row)
                scores[name] = scores.get(name, 0) + 1 / (60 + rank)
        ranked = sorted(candidates.values(), key=lambda row: scores[row['command']], reverse=True)
        limit = candidate_limit if candidate_limit is not None else self.prompt_top_k
        selected = self._prioritize_membership_commands_by_intent(ranked, goal)[:limit]
        diagnostics = dict(batches[0]['diagnostics'])
        diagnostics.update(search_query_count=len(queries),
            remote_candidate_count=sum(batch['diagnostics']['remote_candidate_count'] for batch in batches),
            raw_candidate_count=len(raw), prompt_candidate_count=len(selected),
            top_commands=[row['command'] for row in selected[:5]])
        return {'raw_candidates': list(raw.values()), 'prompt_candidates': selected, 'diagnostics': diagnostics}
