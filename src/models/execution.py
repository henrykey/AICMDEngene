from typing import Optional, Dict, Any, List
from pydantic import BaseModel, Field, model_validator, ConfigDict
from datetime import datetime
from enum import Enum
from bson import ObjectId


class ExecutionStatus(str, Enum):
    """执行状态枚举"""
    CANCELLED = "cancelled"
    NEEDS_REVIEW = "needs_review"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    PARTIAL_FAILED = "partial_failed"
    TIMEOUT = "timeout"
    ROLLBACK = "rollback"


class StepStatus(str, Enum):
    """步骤状态枚举"""
    UNKNOWN = "unknown"
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"
    ROLLBACK = "rollback"


class ExecutionRecord(BaseModel):
    """执行记录"""
    id: Optional[str] = Field(None, alias="_id")
    tenant_id: int
    task_id: Optional[str] = None
    task_revision: Optional[int] = None
    run_id: Optional[str] = None
    run_generation: int = 0
    lease_until: Optional[datetime] = None
    attempts: int = 0
    plan_id: str  # 关联到原始计划
    status: ExecutionStatus = Field(default=ExecutionStatus.RUNNING)
    total_steps: int
    completed_steps: int = 0
    failed_steps: int = 0
    unknown_steps: int = 0
    global_timeout: int  # 秒
    started_at: datetime = Field(default_factory=datetime.utcnow)
    completed_at: Optional[datetime] = None
    created_by: str  # user_id
    error_message: Optional[str] = None
    source_execution_id: Optional[str] = None
    preserved_steps: int = 0
    repair_sealed: bool = False
    cancel_requested: bool = False
    original_goal: Optional[str] = None
    verification: Dict[str, Any] = Field(default_factory=dict)
    original_plan: List[Dict[str, Any]] = Field(default_factory=list)

    @model_validator(mode='before')
    @classmethod
    def convert_objectid(cls, data: Any) -> Any:
        """Convert MongoDB ObjectId to string before validation"""
        if isinstance(data, dict):
            if '_id' in data and isinstance(data['_id'], ObjectId):
                data['_id'] = str(data['_id'])
        return data

    model_config = ConfigDict(
        populate_by_name=True,
        use_enum_values=True
    )


class StepExecution(BaseModel):
    """步骤执行记录"""
    id: Optional[str] = Field(None, alias="_id")
    execution_id: str  # 关联到 ExecutionRecord
    step_number: int
    run_id: Optional[str] = None
    retryable: bool = False
    failure: Dict[str, Any] = Field(default_factory=dict)
    dispatched: Optional[bool] = None
    effect: Optional[Dict[str, Any]] = None
    reconciliation: Dict[str, Any] = Field(default_factory=dict)
    command: str  # 如 "POST /users"
    description: str
    status: StepStatus = Field(default=StepStatus.PENDING)
    timeout: int = Field(default=30)  # 秒
    request_data: Dict[str, Any] = Field(default_factory=dict)  # 实际发送的请求
    response_data: Any = None  # API/MCP 响应，可能是对象或列表
    result_content: Optional[str] = None  # Human-readable result content from MCP tools
    error_message: Optional[str] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    source_step_id: Optional[str] = None
    rollback_command: Optional[str] = None  # 撤销命令
    rollback_status: Optional[str] = None  # pending, success, failed, skipped

    @model_validator(mode='before')
    @classmethod
    def convert_objectid(cls, data: Any) -> Any:
        """Convert MongoDB ObjectId to string before validation"""
        if isinstance(data, dict):
            if '_id' in data and isinstance(data['_id'], ObjectId):
                data['_id'] = str(data['_id'])
        return data

    model_config = ConfigDict(
        populate_by_name=True,
        use_enum_values=True
    )


class ExecutionRequest(BaseModel):
    """执行请求"""
    plan: list  # List[PlanStep]
    global_timeout: int = Field(default=60, description="全局超时时间（秒）")
    goal: Optional[str] = None
    # 可选：直接传递认证信息
    auth_token: Optional[str] = None  # JWT token

    @model_validator(mode='after')
    def validate_plan(self):
        """Validate that plan is not empty and contains valid steps"""
        if not self.plan:
            raise ValueError("Plan cannot be empty")
        if not isinstance(self.plan, list):
            raise ValueError("Plan must be a list")
        if len(self.plan) == 0:
            raise ValueError("Plan must contain at least one step")
        return self


class TaskExecutionRequest(BaseModel):
    task_id: str = Field(alias="taskId", pattern=r"^[0-9a-f]{32}$")
    task_revision: int = Field(alias="taskRevision", ge=1)
    global_timeout: int = Field(default=60, ge=1, le=600)
    auth_token: Optional[str] = None

    model_config = ConfigDict(populate_by_name=True, extra='forbid')


class ExecutionResponse(BaseModel):
    task_id: Optional[str] = None
    current_task_revision: Optional[int] = None
    task_state: Optional[str] = None
    """执行响应"""
    execution_id: str
    status: ExecutionStatus
    total_steps: int
    started_at: datetime

    model_config = ConfigDict(
        use_enum_values=True
    )


class UserExecutionSummary(BaseModel):
    headline: str
    summary: str
    status_label: str = Field(alias="statusLabel")
    next_action: Optional[str] = Field(None, alias="nextAction")
    detail_lines: list[str] = Field(default_factory=list, alias="detailLines")
    debug_hint: Optional[str] = Field(None, alias="debugHint")

    model_config = ConfigDict(
        populate_by_name=True,
        serialize_by_alias=True
    )


class RepairHint(BaseModel):
    recoverable: bool
    category: str
    summary: str
    suggested_action: Optional[str] = Field(None, alias="suggestedAction")
    coach_prompt: Optional[str] = Field(None, alias="coachPrompt")

    model_config = ConfigDict(
        populate_by_name=True,
        serialize_by_alias=True
    )


class ExecutionDetailResponse(BaseModel):
    reply_language: Optional[str] = None
    repair_timeout_seconds: Optional[float] = None
    global_timeout: Optional[int] = None
    successor_execution_id: Optional[str] = None
    task_response: Optional[Dict[str, Any]] = None
    recovery: Dict[str, Any] = Field(default_factory=dict)
    can_continue_task: bool = False
    cancel_requested: bool = False
    current_task_revision: Optional[int] = None
    task_state: Optional[str] = None
    repair_attempts: int = 0
    max_repairs: int = 2
    verification: Dict[str, Any] = Field(default_factory=dict)
    unknown_steps: int = 0
    can_resume: bool = False
    can_reconcile: bool = False
    attempts: int = 0
    max_attempts: int = 3
    lease_until: Optional[datetime] = None
    task_id: Optional[str] = None
    task_revision: Optional[int] = None
    """执行详情响应"""
    execution_id: str
    status: ExecutionStatus
    total_steps: int
    completed_steps: int
    failed_steps: int
    started_at: Optional[datetime]
    completed_at: Optional[datetime]
    error_message: Optional[str]
    original_goal: Optional[str] = Field(None, alias="originalGoal")
    steps: list  # List[StepExecution]
    user_summary: Optional[UserExecutionSummary] = Field(None, alias="userSummary")
    repair_hint: Optional[RepairHint] = Field(None, alias="repairHint")

    model_config = ConfigDict(
        populate_by_name=True,
        serialize_by_alias=True,
        use_enum_values=True
    )


class RollbackRequest(BaseModel):
    """回滚请求"""
    rollback_from_step: int = Field(description="从第几步开始回滚（含该步）")


class RollbackResponse(BaseModel):
    """回滚响应"""
    status: str
    rolled_back_steps: int
    message: str
