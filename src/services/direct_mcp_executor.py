import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from src.services.task_language import task_text, task_language
from src.models.models import RetrievalDiagnostics, TaskPlanResponse, UserPlanSummary
from src.mcp.registry import MCPRegistry
from src.services.command_retriever import CommandRetriever
from src.services.execution_replanning import read_only_command
from src.services.membership_llm_client import membership_llm_client as llm_client

logger = logging.getLogger(__name__)


class DirectMCPExecutor:
    """Prepare a single read-only MCP step for the durable task execution lifecycle."""

    def __init__(self, command_retriever: CommandRetriever, mcp_registry: MCPRegistry):
        self.command_retriever = command_retriever
        self.mcp_registry = mcp_registry

    def _parse_mcp_command(self, command: str) -> Tuple[Optional[str], Optional[str]]:
        if not command.startswith("MCP."):
            return None, None
        parts = command.split(".")
        if len(parts) != 3:
            return None, None
        return parts[1], parts[2]

    def _get_tool_schema(self, server_name: str, tool_name: str) -> Optional[Dict[str, Any]]:
        tool_info = self.mcp_registry.get_tool_info(server_name, tool_name)
        if not tool_info:
            return None
        return tool_info.get("input_schema") or tool_info.get("inputSchema")

    def _is_safe_for_direct_execution(
        self,
        command: Dict[str, Any],
        tool_schema: Dict[str, Any],
    ) -> bool:
        if not read_only_command(str(command.get('command', '')), self.mcp_registry):
            return False
        risk_level = str(command.get("riskLevel", "normal")).lower()
        if risk_level in {"high", "critical"}:
            return False

        properties = tool_schema.get("properties", {}) if isinstance(tool_schema, dict) else {}
        required = [
            param for param in tool_schema.get("required", [])
            if param not in {"auth_token", "tenant_id"}
        ]
        if len(required) > 3:
            return False

        for param in required:
            param_schema = properties.get(param, {}) if isinstance(properties, dict) else {}
            param_type = str(param_schema.get("type", "string"))
            if param_type in {"object", "array"}:
                return False

        return True

    def _coerce_value(self, value: Any, schema: Dict[str, Any]) -> Any:
        if value is None or not isinstance(schema, dict):
            return value

        param_type = schema.get("type")
        if param_type == "integer":
            if isinstance(value, int):
                return value
            if isinstance(value, str) and value.strip():
                return int(value)
        if param_type == "number":
            if isinstance(value, (int, float)):
                return value
            if isinstance(value, str) and value.strip():
                return float(value)
        if param_type == "boolean":
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in {"true", "yes", "1"}:
                    return True
                if lowered in {"false", "no", "0"}:
                    return False
        return value

    def _sanitize_params(self, params: Dict[str, Any], tool_schema: Dict[str, Any]) -> Dict[str, Any]:
        properties = tool_schema.get("properties", {}) if isinstance(tool_schema, dict) else {}
        sanitized: Dict[str, Any] = {}
        for key, value in params.items():
            if key not in properties:
                continue
            try:
                sanitized[key] = self._coerce_value(value, properties.get(key, {}))
            except Exception:
                sanitized[key] = value
        return sanitized

    def _missing_required_params(self, params: Dict[str, Any], tool_schema: Dict[str, Any]) -> List[str]:
        required = [
            param for param in tool_schema.get("required", [])
            if param not in {"auth_token", "tenant_id"}
        ]
        missing = []
        for param in required:
            value = params.get(param)
            if value is None:
                missing.append(param)
            elif isinstance(value, str) and not value.strip():
                missing.append(param)
        return missing

    def _extract_member_query_from_goal(self, goal: str) -> Optional[str]:
        patterns = [
            r"显示(?:用户|成员)?[\"'“”]?([\u4e00-\u9fffA-Za-z0-9@._\-]{2,64})[\"'“”]?的(?:详细)?信息",
            r"(?:用户|成员)[\"'“”]?([\u4e00-\u9fffA-Za-z0-9@._\-]{2,64})[\"'“”]?(?:的)?(?:详细)?信息",
            r"[\"'“”]?([\u4e00-\u9fffA-Za-z0-9@._\-]{2,64})[\"'“”]?(?:成员)?有哪些(?:访问权|权限)",
            r"(?:list|show|get)\s+(?:all\s+)?roles\s+(?:for|of|user|member)\s+[\"']?([A-Za-z0-9@._\-]{2,64})[\"']?",
            r"(?:user|member)\s+[\"']?([A-Za-z0-9@._\-]{2,64})[\"']?\s+(?:roles|belong)",
            r"显示用户[\"'“”]?([\u4e00-\u9fffA-Za-z0-9@._\-]{2,64})[\"'“”]?",
            r"显示成员[\"'“”]?([\u4e00-\u9fffA-Za-z0-9@._\-]{2,64})[\"'“”]?",
        ]
        for pattern in patterns:
            match = re.search(pattern, goal or "")
            if match:
                return match.group(1).strip()
        return None

    def _apply_membership_param_fallback(
        self,
        goal: str,
        server_name: str,
        tool_name: str,
        params: Dict[str, Any],
    ) -> Dict[str, Any]:
        patched = dict(params)
        if server_name != "membership":
            return patched

        member_query_tools = {
            "get_member",
            "get_member_id",
            "get_member_effective_permissions",
            "get_member_roles",
        }
        if tool_name in member_query_tools and not patched.get("query") and not patched.get("member_id"):
            inferred_query = self._extract_member_query_from_goal(goal)
            if inferred_query:
                patched["query"] = inferred_query

        return patched

    async def _extract_params(
        self,
        goal: str,
        server_name: str,
        tool_name: str,
        command: Dict[str, Any],
    ) -> Dict[str, Any]:
        tool_schema = self._get_tool_schema(server_name, tool_name) or {}
        properties = tool_schema.get("properties", {})
        required = [
            param for param in tool_schema.get("required", [])
            if param not in {"auth_token", "tenant_id"}
        ]

        extraction_prompt = [
            {
                "role": "system",
                "content": (
                    "You extract parameters for one MCP tool. "
                    "Return only valid JSON with keys confidence, covers_goal, params, question. "
                    "covers_goal must be a JSON boolean: true only if this one read-only tool can satisfy the entire user goal. "
                    "Tool relevance and parameter completeness do not establish goal coverage. "
                    "Use false for a partial match, a request requiring multiple operations, any creation/change/assignment intent, "
                    "or when you cannot determine full coverage; the persistent planner will handle those requests. "
                    "Evaluate what the tool actually proves, including its documented limitations. "
                    "Use null question if enough information is present. "
                    "Do not invent values when the goal does not imply them."
                )
            },
            {
                "role": "user",
                "content": (
                    f"User goal: {goal}\n"
                    f"Tool: MCP.{server_name}.{tool_name}\n"
                    f"Current authoritative tool contract: {(self.mcp_registry.get_tool_info(server_name, tool_name) or {}).get('description', '')}\n"
                    f"Summary: {command.get('summary', '')}\n"
                    f"Description: {command.get('description', '')}\n"
                    f"Required params: {json.dumps(required, ensure_ascii=False)}\n"
                    f"Tool schema properties: {json.dumps(properties, ensure_ascii=False)}\n\n"
                    "Return JSON:\n"
                    "{\n"
                    '  "confidence": 0.0,\n'
                    '  "covers_goal": false,\n'
                    '  "params": {},\n'
                    '  "question": null\n'
                    "}"
                )
            }
        ]

        response = await llm_client.generate_response(
            messages=extraction_prompt,
            temperature=0.0,
            response_format={"type": "json_object"},
            max_tokens=800,
        )
        parsed = json.loads(response)
        return parsed

    async def try_execute(
        self,
        goal: str,
        tenant_id: int,
        auth_token: Optional[str],
        user_id: Optional[str] = None,
        candidate_limit: Optional[int] = None,
        preferred_mcp_servers: Optional[List[str]] = None,
        requested_mode: str = "mcp",
    ) -> Optional[TaskPlanResponse]:
        with task_language(goal), llm_client.request_scope(tenant_id, user_id, auth_token):
            return await self._scoped_try_execute(goal, tenant_id, auth_token, user_id, candidate_limit, preferred_mcp_servers, requested_mode)

    async def _scoped_try_execute(
        self,
        goal: str,
        tenant_id: int,
        auth_token: Optional[str],
        user_id: Optional[str] = None,
        candidate_limit: Optional[int] = None,
        preferred_mcp_servers: Optional[List[str]] = None,
        requested_mode: str = "mcp",
    ) -> Optional[TaskPlanResponse]:
        retrieval = await self.command_retriever.retrieve(
            goal=goal,
            tenant_id=tenant_id,
            candidate_limit=candidate_limit,
            source_types=["mcp_tool"],
            source_names=preferred_mcp_servers,
            user_id=user_id,
            auth_token=auth_token,
        )
        candidates = retrieval.get("prompt_candidates", [])
        diagnostics_data = retrieval.get("diagnostics", {})
        diagnostics_data.update({
            "requested_mode": requested_mode,
            "resolved_mode": "mcp",
            "system_state_loaded": False,
        })

        if not candidates:
            return None

        top_candidate = candidates[0]
        command_name = str(top_candidate.get("command", ""))
        server_name, tool_name = self._parse_mcp_command(command_name)
        if not server_name or not tool_name:
            return None

        tool_schema = self._get_tool_schema(server_name, tool_name) or {}
        if not self._is_safe_for_direct_execution(top_candidate, tool_schema):
            logger.info("Skipping direct MCP execution for %s due to safety/complexity rules", command_name)
            return None

        try:
            extracted = await self._extract_params(goal, server_name, tool_name, top_candidate)
        except Exception:
            logger.warning("Direct MCP param extraction failed for %s", command_name)
            return None

        if not isinstance(extracted, dict) or extracted.get("covers_goal") is not True:
            return None
        confidence = extracted.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0.75 <= confidence <= 1.0:
            return None
        if not isinstance(extracted.get("params"), dict):
            return None
        raw_params = extracted["params"]
        params = self._sanitize_params(raw_params, tool_schema)
        params = self._apply_membership_param_fallback(goal, server_name, tool_name, params)
        question = extracted.get("question")

        params["auth_token"] = auth_token
        params["tenant_id"] = tenant_id

        missing_required = self._missing_required_params(params, tool_schema)

        if question:
            if not isinstance(question, str) or not question.strip():
                return None
            assistant_message = question
            return TaskPlanResponse(
                type="clarification_needed",
                confidence=confidence,
                question=assistant_message,
                resolved_mode="mcp",
                retrieval_diagnostics=RetrievalDiagnostics(**diagnostics_data),
                assistant_message=assistant_message,
                user_plan=UserPlanSummary(
                    headline=task_text('need_information'),
                    summary=assistant_message,
                    steps=[],
                    nextAction=task_text('continue_read'),
                    debugHint=task_text('read_debug'),
                ),
            )

        if missing_required:
            return None

        return TaskPlanResponse(
            type="read_plan",
            confidence=confidence,
            resolved_mode="mcp",
            retrieval_diagnostics=RetrievalDiagnostics(**diagnostics_data),
            plan=[{"step": 1, "command": command_name, "description": task_text('run_read'),
                   "params": {key: value for key, value in params.items() if key not in {"auth_token", "tenant_id"}}}],
            goalReview={"covered": True, "requirements": [
                {"requirement": goal, "verification_kind": "query", "steps": [1]}]},
            assistantMessage=task_text('reading'),
            userPlan=UserPlanSummary(headline=task_text('reading_title'), summary=task_text('reading_saved'), steps=[]),
        )
