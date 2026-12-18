from typing import List, Optional, Dict, Any, Literal
from pydantic import BaseModel, Field, ConfigDict, model_validator, PrivateAttr

class TaskRequestContext(BaseModel):
    tenant_id: Optional[str] = Field(None, alias="tenantId")
    command_set_names: Optional[List[str]] = Field(None, alias="commandSetNames") 
    user_id: Optional[str] = Field(None, alias="userId")
    planning_mode: Optional[str] = Field(None, alias="planningMode")
    retrieval_backend: Optional[str] = Field(None, alias="retrievalBackend")
    candidate_limit: Optional[int] = Field(None, alias="candidateLimit", ge=1, le=100)
    include_system_state: Optional[bool] = Field(None, alias="includeSystemState")
    preferred_sources: Optional[List[str]] = Field(None, alias="preferredSources")
    preferred_mcp_servers: Optional[List[str]] = Field(None, alias="preferredMcpServers")

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

class ConversationMessage(BaseModel):
    role: str  # "user" or "assistant"
    content: str

class SkillReference(BaseModel):
    name: Literal['membership-management']
    version: str = Field(min_length=1, max_length=64, pattern=r'^[A-Za-z0-9._-]+$')
    hash: str = Field(pattern=r'^[0-9a-f]{64}$')
    model_config = ConfigDict(extra='forbid')


class TaskRequest(BaseModel):
    _skill_reference: Optional[Dict[str, str]] = PrivateAttr(default=None)
    _planning_facts: Optional[Dict[str, Any]] = PrivateAttr(default=None)
    _unapproved_draft: Optional[List[Dict[str, Any]]] = PrivateAttr(default=None)
    _prior_draft: Optional[Dict[str, Any]] = PrivateAttr(default=None)
    _planning_sources: Optional[List[Dict[str, Any]]] = PrivateAttr(default=None)
    goal: str = Field(min_length=1, max_length=128000)
    task_id: Optional[str] = Field(None, alias="taskId", pattern=r"^[0-9a-f]{32}$")
    task_revision: Optional[int] = Field(None, alias="taskRevision", ge=0)
    request_id: Optional[str] = Field(None, alias="requestId", pattern=r"^[0-9a-f]{32}$")
    context: Optional[TaskRequestContext] = None
    conversation_history: Optional[List[ConversationMessage]] = Field(None, alias="conversationHistory")

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

class PlanStep(BaseModel):
    step: int
    description: str
    command: str
    params: Dict[str, Any] = {} # pathParams, queryParams, body

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

class RiskAssessment(BaseModel):
    level: str # normal, high, critical
    message: Optional[str] = None

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)


class RetrievalDiagnostics(BaseModel):
    requested_retrieval_backend: Optional[str] = None
    retrieval_backend: Optional[str] = None
    remote_candidate_count: int = 0
    remote_top_score: Optional[float] = None
    remote_fallback_reason: Optional[str] = None
    local_fallback_reason: Optional[str] = None
    keyword_hits: int = 0
    vector_hits: int = 0
    raw_candidate_count: int = 0
    prompt_candidate_count: int = 0
    search_query_count: Optional[int] = Field(None, ge=1, le=8)
    semantic_selection_applied: bool = False
    embedding_provider: Optional[str] = None
    embedding_model: Optional[str] = None
    requested_mode: Optional[str] = None
    resolved_mode: Optional[str] = None
    system_state_loaded: Optional[bool] = None
    top_commands: List[str] = []

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)


class DirectResult(BaseModel):
    server_name: str = Field(..., alias="serverName")
    tool_name: str = Field(..., alias="toolName")
    params: Dict[str, Any] = {}
    content: str
    data: Dict[str, Any] = {}

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)


class UserPlanSummary(BaseModel):
    headline: str
    summary: str
    steps: List[str] = []
    next_action: Optional[str] = Field(None, alias="nextAction")
    debug_hint: Optional[str] = Field(None, alias="debugHint")

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

class GoalRequirement(BaseModel):
    verification_kind: Literal["state", "query"] = "state"
    requirement: str = Field(min_length=1, max_length=500)
    steps: List[int] = Field(max_length=100)
    model_config = ConfigDict(strict=True, extra='forbid')


class GoalCoverageReview(BaseModel):
    covered: bool
    requirements: List[GoalRequirement] = Field(min_length=1)
    missing_requirements: List[str] = Field(default_factory=list, max_length=50)
    unrequested_steps: List[int] = Field(default_factory=list, max_length=100)
    question: Optional[str] = Field(None, max_length=1000)
    model_config = ConfigDict(strict=True, extra='forbid')

    @model_validator(mode='after')
    def consistent_coverage(self):
        if self.covered and (self.missing_requirements or self.unrequested_steps or self.question
                             or any(not requirement.steps for requirement in self.requirements)):
            raise ValueError('Coverage verdict contradicts its evidence')
        return self


class TaskPlanResponse(BaseModel):
    reply_language: Optional[str] = Field(None, alias="replyLanguage")
    skill_use: Optional[SkillReference] = Field(None, alias="skillUse")
    goal_review: Optional[GoalCoverageReview] = Field(None, alias="goalReview")
    auto_continue: bool = Field(False, alias="autoContinue")
    execution_id: Optional[str] = Field(None, alias="executionId")
    task_goal: Optional[str] = Field(None, alias="taskGoal")
    task_id: Optional[str] = Field(None, alias="taskId")
    task_revision: Optional[int] = Field(None, alias="taskRevision")
    task_state: Optional[str] = Field(None, alias="taskState")
    type: str = "plan_ready" # plan_ready, clarification_needed
    confidence: float
    plan: Optional[List[PlanStep]] = None
    question: Optional[str] = None
    risk_assessment: Optional[RiskAssessment] = Field(None, alias="risk_assessment")
    resolved_mode: Optional[str] = Field(None, alias="resolvedMode")
    retrieval_diagnostics: Optional[RetrievalDiagnostics] = Field(None, alias="retrievalDiagnostics")
    direct_result: Optional[DirectResult] = Field(None, alias="directResult")
    assistant_message: Optional[str] = Field(None, alias="assistantMessage")
    user_plan: Optional[UserPlanSummary] = Field(None, alias="userPlan")
    llm_summary: Optional[str] = Field(None, alias="llmSummary")
    debug_available: bool = Field(default=True, alias="debugAvailable")

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)
