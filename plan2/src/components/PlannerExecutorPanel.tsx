import React, { useState, useEffect, useMemo, useRef } from 'react';
import { api } from '../lib/api';
import { taskActionError } from '../lib/taskFeedback';
import { useTask } from '../contexts/TaskContext';
import MCPSelector from './MCPSelector';
import ExecutionResultRenderer from './ExecutionResultRenderer';

function normalizeUserPlan(response: any) {
    const raw = response?.userPlan || response?.user_plan;
    if (!raw) return null;
    return {
        headline: raw.headline,
        summary: raw.summary,
        steps: raw.steps || [],
        nextAction: raw.nextAction || raw.next_action,
        debugHint: raw.debugHint || raw.debug_hint,
    };
}

function normalizeDirectResult(response: any) {
    const raw = response?.directResult || response?.direct_result;
    if (!raw) return null;
    return {
        serverName: raw.serverName || raw.server_name,
        toolName: raw.toolName || raw.tool_name,
        params: raw.params || {},
        content: raw.content,
        data: raw.data || {},
    };
}

function normalizeLlmSummary(response: any) {
    return response?.llmSummary || response?.llm_summary || null;
}

function normalizeExecutionSummary(summary: any) {
    if (!summary) return null;
    return {
        headline: summary.headline,
        summary: summary.summary,
        statusLabel: summary.statusLabel || summary.status_label,
        nextAction: summary.nextAction || summary.next_action,
        detailLines: summary.detailLines || summary.detail_lines || [],
        debugHint: summary.debugHint || summary.debug_hint,
    };
}

function extractResultPayload(data: any) {
    if (!data || typeof data !== 'object') return data;
    return data.data || data.member || data.organization || data.org || data.role || data.resource || data;
}

function getDisplayName(item: any) {
    const nestedRole = item?.role && typeof item.role === 'object' ? item.role : null;
    const nestedSubject = item?.member && typeof item.member === 'object' ? item.member : null;
    const nestedOrg = item?.org && typeof item.org === 'object' ? item.org : null;
    const nested = nestedRole || nestedSubject || nestedOrg;
    return item?.fullName || item?.full_name || item?.name || item?.username || item?.code || item?.title ||
        nested?.fullName || nested?.full_name || nested?.name || nested?.username || nested?.code || nested?.title ||
        item?.id || nested?.id || 'Unknown';
}

function formatFieldValue(value: any) {
    if (value === undefined || value === null || value === '') return 'N/A';
    if (typeof value === 'object') return `\`${JSON.stringify(value)}\``;
    return String(value);
}

function formatObjectDetails(payload: Record<string, any>, isChinese: boolean) {
    const labels: Record<string, string> = isChinese
        ? {
            id: 'ID',
            username: '用户名',
            fullName: '姓名',
            full_name: '姓名',
            name: '名称',
            email: '邮箱',
            status: '状态',
            phone: '电话',
            alias: '别名',
            code: '编码',
            type: '类型',
        }
        : {
            id: 'ID',
            username: 'Username',
            fullName: 'Full name',
            full_name: 'Full name',
            name: 'Name',
            email: 'Email',
            status: 'Status',
            phone: 'Phone',
            alias: 'Alias',
            code: 'Code',
            type: 'Type',
        };
    const preferredKeys = ['id', 'username', 'fullName', 'full_name', 'name', 'email', 'status', 'phone', 'alias', 'code', 'type'];
    const lines = preferredKeys
        .filter((key) => payload[key] !== undefined && payload[key] !== null)
        .map((key) => `- **${labels[key] || key}**: ${formatFieldValue(payload[key])}`);
    return lines.join('\n');
}

function formatListItem(item: any) {
    if (!item || typeof item !== 'object') return `- ${formatFieldValue(item)}`;
    const role = item.role && typeof item.role === 'object' ? item.role : null;
    const details = [
        role?.id !== undefined ? `role ID: ${role.id}` : null,
        role?.code ? `code: ${role.code}` : null,
        role?.description ? `description: ${role.description}` : null,
        item.id !== undefined ? `ID: ${item.id}` : null,
        item.username ? `username: ${item.username}` : null,
        item.email ? `email: ${item.email}` : null,
        item.status ? `status: ${item.status}` : null,
        item.org_id !== undefined ? `org ID: ${item.org_id}` : null,
    ].filter(Boolean);
    return details.length > 0
        ? `- **${getDisplayName(item)}** (${details.join(', ')})`
        : `- **${getDisplayName(item)}**`;
}

function formatGenericExecutionResult(step: ExecutionDetail['steps'][number], isChinese: boolean) {
    const data = step.response_data || step.result;
    if (!data) {
        return step.result_content?.trim() || '';
    }

    if (typeof data === 'object' && data !== null) {
        const markdown = (data as any).markdown;
        const mermaid = (data as any).mermaid;
        if (typeof markdown === 'string' && markdown.trim()) {
            return markdown.trim();
        }
        if (typeof mermaid === 'string' && mermaid.trim()) {
            return `\`\`\`mermaid\n${mermaid.trim()}\n\`\`\``;
        }
    }

    if (Array.isArray(data)) {
        const title = isChinese ? `**查询完成，共 ${data.length} 条结果：**` : `**Query completed with ${data.length} result(s):**`;
        return [title, '', ...data.map(formatListItem)].join('\n');
    }

    if (typeof data === 'object') {
        const payload = extractResultPayload(data);
        if (Array.isArray(payload)) {
            const title = isChinese ? `**查询完成，共 ${payload.length} 条结果：**` : `**Query completed with ${payload.length} result(s):**`;
            return [title, '', ...payload.map(formatListItem)].join('\n');
        }

        if (payload && typeof payload === 'object') {
            const lines = formatObjectDetails(payload, isChinese);
            if (lines) {
                const title = isChinese ? `**查询结果：**` : `**Result:**`;
                return `${title}\n\n${lines}`;
            }
        }

        return JSON.stringify(data, null, 2);
    }

    return String(data);
}

interface ExecutionStep {
    step: number;
    displayStep?: number;
    command: string;
    description: string;
    params: Record<string, any>;
    status?: 'pending' | 'running' | 'completed' | 'failed' | 'success' | 'skipped';
    result?: any;
    result_content?: string;
    error?: string;
    error_message?: string;
    response_data?: any;
}

interface ExecutionResponse {
    current_task_revision?: number;
    task_state?: string;
    execution_id: string;
    status: string;
    total_steps: number;
    started_at: string;
}

interface GoalOutcome {
    status: string;
    requirements: { requirement: string; status: string }[];
}

interface ExecutionDetail {
    verification?: { goal?: GoalOutcome };
    successor_execution_id?: string;
    task_response?: import('../contexts/TaskContext').PlanResponse;
    recovery?: { action?: string; reason?: string; message?: string };
    can_continue_task?: boolean;
    cancel_requested?: boolean;
    task_id?: string;
    current_task_revision?: number;
    task_state?: string;
    repair_attempts?: number;
    max_repairs?: number;
    can_resume?: boolean;
    can_reconcile?: boolean;
    attempts?: number;
    max_attempts?: number;
    global_timeout?: number;
    repair_timeout_seconds?: number;
    lease_until?: string;
    execution_id: string;
    status: string;
    total_steps: number;
    completed_steps: number;
    failed_steps: number;
    started_at: string;
    completed_at?: string;
    error_message?: string;
    originalGoal?: string;
    original_goal?: string;
    repairHint?: {
        recoverable: boolean;
        category: string;
        summary: string;
        suggestedAction?: string;
        coachPrompt?: string;
    };
    repair_hint?: {
        recoverable: boolean;
        category: string;
        summary: string;
        suggested_action?: string;
        coach_prompt?: string;
    };
    userSummary?: {
        headline: string;
        summary: string;
        statusLabel: string;
        nextAction?: string;
        detailLines: string[];
        debugHint?: string;
    };
    user_summary?: {
        headline: string;
        summary: string;
        status_label?: string;
        next_action?: string;
        detail_lines?: string[];
        debug_hint?: string;
    };
    steps: Array<{
        step_number?: number;
        step?: number;
        command: string;
        description: string;
        status: string;
        error_message?: string;
        error?: string;
        response_data?: any;
        result?: any;
        result_content?: string;
    }>;
}

const PlannerExecutorPanel: React.FC = () => {
    const { currentPlanResponse, setCurrentPlanResponse, conversationHistory, setConversationHistory,
        taskViewVersion, isCurrentTaskView, isRestoringTask, taskReadError } = useTask();
    const viewIsCurrent = () => isCurrentTaskView(taskViewVersion);
    const [executionSteps, setExecutionSteps] = useState<ExecutionStep[]>([]);
    const [isExecuting, setIsExecuting] = useState(false);
    const [executionId, setExecutionId] = useState<string | null>(null);
    const [executionStatus, setExecutionStatus] = useState<string | null>(null);
    const [error, setError] = useState('');
    const [executionError, setExecutionError] = useState<string | null>(null);
    const [goalOutcome, setGoalOutcome] = useState<GoalOutcome | null>(null);
    const [executionSummary, setExecutionSummary] = useState<ExecutionDetail['userSummary'] | null>(null);
    const [showDebugDetails, setShowDebugDetails] = useState(false);
    const [repairHint, setRepairHint] = useState<ExecutionDetail['repairHint'] | null>(null);
    const [originalGoal, setOriginalGoal] = useState<string | null>(null);
    const [repairGuidance, setRepairGuidance] = useState('');
    const [canReconcile, setCanReconcile] = useState(false);
    const [recoveryMessage, setRecoveryMessage] = useState('');
    const [cancelRequested, setCancelRequested] = useState(false);
    const [isCancelling, setIsCancelling] = useState(false);
    const [isRepairing, setIsRepairing] = useState(false);
    const repairRequest = useRef<{ key: string; id: string } | null>(null);
    const [repairBudget, setRepairBudget] = useState<{ attempts: number; maximum: number } | null>(null);
    const [runBudget, setRunBudget] = useState<{ attempts: number; maximum: number } | null>(null);
    const [stepTimeLimit, setStepTimeLimit] = useState<number | null>(null);
    const [repairTimeLimit, setRepairTimeLimit] = useState<number | null>(null);
    const pollingIntervalRef = useRef<ReturnType<typeof setInterval> | null>(null);
    const pollingGeneration = useRef(0);
    useEffect(() => () => {
        pollingGeneration.current += 1;
        if (pollingIntervalRef.current) clearInterval(pollingIntervalRef.current);
    }, []);
    const postedExecutionResultsRef = useRef<Set<string>>(new Set());

    // Helper to detect if current goal is Chinese
    // Check multiple sources: originalGoal, question, userPlan summary, or last user message in conversation
    const isChinese = useMemo(() => {
        const goalText =
            currentPlanResponse?.taskGoal || originalGoal ||
            currentPlanResponse?.question ||
            currentPlanResponse?.userPlan?.summary ||
            currentPlanResponse?.user_plan?.summary ||
            (conversationHistory.length > 0
                ? [...conversationHistory].reverse().find(msg => msg.role === 'user')?.content || ''
                : '');
        return /[\u4e00-\u9fff]/.test(goalText);
    }, [originalGoal, currentPlanResponse?.taskGoal, currentPlanResponse?.question, currentPlanResponse?.userPlan?.summary, currentPlanResponse?.user_plan?.summary, conversationHistory]);

    // Initialize steps from plan response
    useEffect(() => {
        pollingGeneration.current += 1;
        if (pollingIntervalRef.current) clearInterval(pollingIntervalRef.current);
        setRunBudget(null);
        setStepTimeLimit(null);
        setRepairTimeLimit(null);
        setRepairBudget(null);
        setIsRepairing(false); setError(''); setExecutionError(null); repairRequest.current = null;
        setIsExecuting(false);
        setCanReconcile(false);
        setCancelRequested(false);
        setIsCancelling(false);
        setRecoveryMessage('');
        setExecutionSteps((currentPlanResponse?.plan || []).map((step, index) => ({
            ...step, displayStep: index + 1, status: 'pending' as const, result: undefined, error: undefined,
        })));
        setExecutionId(null);
        setExecutionStatus(null);
        setExecutionSummary(null);
        setGoalOutcome(null);
        setRepairHint(null);
        setOriginalGoal(null);
        setRepairGuidance('');
        postedExecutionResultsRef.current.clear();
        setShowDebugDetails(false);
        if (currentPlanResponse?.executionId && (currentPlanResponse.autoContinue || !['awaiting_confirmation', 'waiting_user', 'failed'].includes(currentPlanResponse.taskState || ''))) {
            setExecutionId(currentPlanResponse.executionId);
            setIsExecuting(true);
            pollExecutionDetails(currentPlanResponse.executionId);
        }
    }, [currentPlanResponse?.taskId, currentPlanResponse?.plan, taskViewVersion]);

    const executePlan = async () => {
        if (!currentPlanResponse?.taskId || !currentPlanResponse.taskRevision) {
            throw new Error('Replan and confirm this task before running it.');
        }
        const res = await api.post<ExecutionResponse>('/executions/', {
            taskId: currentPlanResponse.taskId,
            taskRevision: currentPlanResponse.taskRevision,
            global_timeout: 60
        });
        return res.data;
    };

    const handleExecuteAll = async () => {
        if (!currentPlanResponse?.plan || executionSteps.length === 0 || currentPlanResponse.goalReview?.covered === false) return;

        setIsExecuting(true);
        setError('');
        setExecutionError(null);

        try {
            const result = await executePlan();
            if (!viewIsCurrent()) return;
            setExecutionId(result.execution_id);
            setExecutionStatus('started');
            setCurrentPlanResponse(previous => previous ? { ...previous,
                taskRevision: result.current_task_revision ?? (previous.taskRevision || 0) + 1,
                taskState: result.task_state || 'running', executionId: result.execution_id } : previous);
            setRepairHint(null);

            // Start polling for execution details
            pollExecutionDetails(result.execution_id);
        } catch (err: any) {
            if (!viewIsCurrent()) return;
            setError(taskActionError(err, 'Unable to start the task. Refresh its status and try again.'));
            setIsExecuting(false);
        }
    };

    const pollExecutionDetails = async (execId: string) => {
        if (pollingIntervalRef.current) clearInterval(pollingIntervalRef.current);
        const generation = pollingGeneration.current;
        let polling = false;
        const interval = setInterval(async () => {
            if (polling) return;
            polling = true;
            try {
                const res = await api.get<ExecutionDetail>(`/executions/${execId}`);
                const data = res.data;
                if (generation !== pollingGeneration.current || !viewIsCurrent()) {
                    clearInterval(interval);
                    return;
                }
                const response = data.task_response;
                if (response && (data.successor_execution_id || response.type === 'clarification_needed' || response.type === 'planning_failed' || response.taskState === 'awaiting_confirmation') &&
                    (response.taskRevision !== currentPlanResponse?.taskRevision || response.taskState !== currentPlanResponse?.taskState || response.executionId !== currentPlanResponse?.executionId || response.autoContinue !== currentPlanResponse?.autoContinue)) {
                    clearInterval(interval);
                    setCurrentPlanResponse(response);
                    const message = response.question || response.assistantMessage;
                    if (message) setConversationHistory(previous => [...previous, { role: 'assistant', content: message }]);
                    return;
                }
                if (data.can_continue_task && data.task_id && data.current_task_revision !== undefined) {
                    try {
                        await api.post(`/tasks/${data.task_id}/continue`, { revision: data.current_task_revision });
                    } catch (error: any) {
                        if (error.response?.status !== 409) throw error;
                    }
                    return;
                }
                setRecoveryMessage(data.status === 'completed' && data.recovery?.action === 'verifying_results'
                    ? 'Verification finished. Review the individual results.' : data.recovery?.message || '');
                if (data.attempts !== undefined) setRunBudget({ attempts: data.attempts, maximum: data.max_attempts ?? 3 });
                setStepTimeLimit(data.global_timeout ?? null);
                setRepairTimeLimit(data.repair_timeout_seconds ?? null);
                if (data.can_resume) {
                    try {
                        await api.post(`/executions/${execId}/resume`);
                    } catch (error: any) {
                        if (error.response?.status !== 409) throw error;
                    }
                    if (!viewIsCurrent() || generation !== pollingGeneration.current) return;
                    setExecutionStatus('running');
                    setExecutionError(null);
                    return;
                }

                // Update steps with status and results
                const updatedSteps = (currentPlanResponse?.plan || []).map((definition, index) => {
                    const step: ExecutionStep = { ...definition, displayStep: index+1, status: 'pending' };
                    const execStep = data.steps.find(s => (s.step_number ?? s.step) === index + 1);
                    if (execStep) {
                        return {
                            ...step,
                            status: (execStep.status as any) || step.status,
                            result: execStep.result || execStep.response_data,
                            result_content: execStep.result_content,
                            error: execStep.error_message || execStep.error,
                            error_message: execStep.error_message,
                            response_data: execStep.response_data
                        };
                    }
                    return step;
                });
                setExecutionSteps(updatedSteps);
                setExecutionStatus(data.status);
                const normalizedSummary = normalizeExecutionSummary(data.userSummary ?? data.user_summary);
                setExecutionSummary(normalizedSummary);
                setGoalOutcome(data.verification?.goal || null);
                setCanReconcile(data.can_reconcile === true);
                setCancelRequested(data.cancel_requested === true);
                setRepairHint((data.repairHint ?? data.repair_hint ?? null) as any);
                setOriginalGoal(data.originalGoal ?? data.original_goal ?? null);
                if (data.error_message) {
                    setExecutionError(data.error_message);

                    // Check if error is due to token expiration
                    const errorMsg = data.error_message.toLowerCase();
                    if (errorMsg.includes('token') &&
                        (errorMsg.includes('expired') || errorMsg.includes('refresh') || errorMsg.includes('login'))) {
                        console.warn('Token expired detected, redirecting to login');
                        clearInterval(interval);
                        setIsExecuting(false);

                        // Clear stored credentials
                        localStorage.removeItem('token');
                        localStorage.removeItem('username');
                        localStorage.removeItem('tenantId');

                        // Redirect to login
                        window.location.href = '/login';
                        return;
                    }
                }

                if (data.task_id && data.current_task_revision !== undefined && data.task_state) {
                    setCurrentPlanResponse(previous => previous && previous.taskId === data.task_id ? {
                        ...previous, taskRevision: data.current_task_revision, taskState: data.task_state, autoContinue: data.task_response?.autoContinue === true,
                    } : previous);
                    setRepairBudget({ attempts: data.repair_attempts || 0, maximum: data.max_repairs || 2 });
                }
                // Stop polling if execution is complete
                if (['completed', 'failed', 'partial_failed', 'timeout', 'needs_review', 'rollback', 'cancelled'].includes(data.status) && !data.task_response?.autoContinue && !['running', 'cancelling', 'recovering', 'planning'].includes(data.task_state || '')) {
                    clearInterval(interval);
                    setIsExecuting(false);

                    // Add execution result to conversation history when completed
                    if (['completed', 'partial_failed', 'failed', 'timeout', 'needs_review', 'rollback', 'cancelled'].includes(data.status)) {
                        let resultContent = '';

                        // Build result from step results - focus on final outcome, not intermediate steps
                        const completedSteps = data.steps?.filter(s => s.status === 'completed' || s.status === 'success') || [];

                        if (completedSteps.length > 0 && data.status === 'completed') {
                            const stepResults: string[] = [];
                            for (const step of completedSteps) {
                                if (step.response_data) {
                                    // Extract meaningful data from response_data
                                    const rd = step.response_data;

                                    // Check for permissions in response_data.data.permissions (MCP tool result structure)
                                    const permissions = rd?.data?.permissions || rd?.permissions;
                                    if (permissions && Array.isArray(permissions)) {
                                        // Detect language from original goal for bilingual output
                                        // Use data.originalGoal directly to avoid stale closure issues
                                        const goalText = (data.originalGoal ?? data.original_goal ?? originalGoal) || '';
                                        const hasChinese = /[\u4e00-\u9fff]/.test(goalText);
                                        const isChinese = hasChinese;

                                        // Format permissions as a readable list
                                        const permissionList = permissions.map((p: any) => {
                                            const parts = [];
                                            if (p.name) parts.push(p.name);
                                            if (p.code) parts.push(`[${p.code}]`);
                                            if (p.resource) parts.push(`on ${p.resource}`);
                                            if (p.action) parts.push(`(${p.action})`);
                                            return `- ${parts.join(' ')}`;
                                        }).join('\n');
                                        const resultText = isChinese
                                            ? `**找到 ${permissions.length} 个权限：**\n${permissionList}`
                                            : `**Found ${permissions.length} permission(s):**\n${permissionList}`;
                                        stepResults.push(resultText);
                                    } else if (rd.matched_role || rd.matched_member) {
                                        continue;
                                    } else if (rd.data && Array.isArray(rd.data) && rd.data.length > 0 && !permissions) {
                                        continue;
                                    }
                                }
                            }
                            if (stepResults.length > 0) {
                                resultContent = stepResults.join('\n\n');
                            } else {
                                const finalStep = [...completedSteps]
                                    .reverse()
                                    .find((step) => step.result_content || step.response_data || step.result);
                                if (finalStep) {
                                    resultContent = formatGenericExecutionResult(finalStep, isChinese).trim();
                                }
                            }
                        }

                        const summary = data.userSummary || data.user_summary;
                        if (summary) {
                            resultContent = [summary.headline, summary.summary, resultContent].filter(Boolean).join('\n\n');
                        }
                        if (resultContent.trim() && !postedExecutionResultsRef.current.has(data.execution_id)) {
                            postedExecutionResultsRef.current.add(data.execution_id);
                            setConversationHistory((previous) => [
                                ...previous,
                                { role: 'assistant', content: resultContent.trim() }
                            ]);
                        }
                    }
                }
            } catch (err) {
                if (!viewIsCurrent() || generation !== pollingGeneration.current) return;
                console.error('Failed to fetch execution details');
                clearInterval(interval);
                setIsExecuting(false);
            } finally {
                polling = false;
            }
        }, 2000); // Poll every 2 seconds
        pollingIntervalRef.current = interval;
    };

    const handleCancel = async () => {
        if (!currentPlanResponse?.taskId || currentPlanResponse.taskRevision === undefined || cancelRequested) return;
        const generation = pollingGeneration.current;
        setIsCancelling(true);
        setError('');
        try {
            const response = await api.post<any>(`/tasks/${currentPlanResponse.taskId}/cancel`, {
                revision: currentPlanResponse.taskRevision,
            });
            if (generation !== pollingGeneration.current || !viewIsCurrent()) return;
            setCancelRequested(true);
            setCurrentPlanResponse(previous => previous ? { ...previous,
                taskRevision: response.data.revision, taskState: response.data.status } : previous);
        } catch (error: any) {
            if (generation === pollingGeneration.current && viewIsCurrent()) setError(taskActionError(error, 'Cancellation is unconfirmed. Check the task status.'));
        } finally {
            if (generation === pollingGeneration.current && viewIsCurrent()) setIsCancelling(false);
        }
    };

    const handleReconcile = async () => {
        if (!executionId || !canReconcile || isExecuting) return;
        setIsExecuting(true);
        setError('');
        try {
            await api.post(`/executions/${executionId}/reconcile`);
            if (!viewIsCurrent()) return;
            setCanReconcile(false);
            setExecutionError(null);
            setExecutionStatus('running');
            pollExecutionDetails(executionId);
        } catch (error: any) {
            if (!viewIsCurrent()) return;
            setError(taskActionError(error, 'Unable to verify the results. Please try again later.'));
            setIsExecuting(false);
        }
    };

    const handleRepair = async () => {
        if (!executionId || !repairHint?.recoverable || !currentPlanResponse?.taskId) return;
        const generation = pollingGeneration.current;
        setIsRepairing(true);
        setError('');
        try {
            const guidance = repairGuidance.trim() || (isChinese
                ? '请继续完成未完成的工作；资料不足时请问我。'
                : 'Continue the unfinished work and ask me for any missing information.');
            const key = JSON.stringify([currentPlanResponse.taskId, currentPlanResponse.taskRevision, guidance]);
            if (repairRequest.current?.key !== key) {
                repairRequest.current = { key, id: Array.from(crypto.getRandomValues(new Uint8Array(16)),
                    byte => byte.toString(16).padStart(2, '0')).join('') };
            }
            const res = await api.post<any>('/tasks/', {
                taskId: currentPlanResponse.taskId, taskRevision: currentPlanResponse.taskRevision,
                goal: guidance, requestId: repairRequest.current.id,
            });
            if (generation !== pollingGeneration.current || !viewIsCurrent()) return;
            repairRequest.current = null;
            const response = res.data;
            setCurrentPlanResponse(response);
            setConversationHistory(previous => [...previous,
                { role: 'user', content: guidance },
                { role: 'assistant', content: response.question || response.assistantMessage || (isChinese ? '剩余方案已保存，请确认后继续。' : 'The remaining plan is saved. Confirm it to continue.') },
            ]);
            setExecutionId(null);
            setExecutionStatus(null);
            setExecutionError(null);
            setRepairHint(null);
            setRepairGuidance('');
        } catch (err: any) {
            if (!viewIsCurrent()) return;
            setError(taskActionError(err, 'Unable to revise the plan. Please try again later.'));
        } finally {
            if (viewIsCurrent()) setIsRepairing(false);
        }
    };

    const userPlan = normalizeUserPlan(currentPlanResponse);
    const directResult = normalizeDirectResult(currentPlanResponse);
    const llmSummary = normalizeLlmSummary(currentPlanResponse);
    const retrievalDiagnostics = currentPlanResponse?.retrievalDiagnostics;
    const resolvedMode = currentPlanResponse?.resolvedMode ?? 'cmdengine';
    // Global preferences configure future plans, not a saved task's execution.
    const mcpPreferences = currentPlanResponse?.taskId ? null : <MCPSelector />;
    const summaryCard = executionSummary ?? (userPlan ? {
        headline: userPlan.headline,
        summary: userPlan.summary,
        statusLabel: executionStatus ?? 'ready',
        nextAction: userPlan.nextAction,
        detailLines: userPlan.steps ?? [],
        debugHint: userPlan.debugHint,
    } : null);

    const goalReview = currentPlanResponse?.goalReview;
    const goalReviewCard = goalReview && <section aria-label="Plan review" className="rounded-lg border border-slate-200 bg-white p-4">
        <h3 className="text-sm font-semibold text-slate-800">Planned outcomes</h3>
        <p className="mt-2 text-xs text-slate-600">{goalReview.covered
            ? 'Confirm that the plan meets your requirements. Results will be verified after execution.'
            : 'The plan cannot run until all requirements are covered.'}</p>
        <ul className="mt-3 list-disc space-y-1 pl-5 text-sm text-slate-700">
            {goalReview.requirements.map((item, index) => <li key={index}>{item.requirement}</li>)}
        </ul>
        {goalReview.missing_requirements.length > 0 && <div className="mt-3 text-sm text-amber-900">
            <p className="font-medium">Missing requirements</p>
            <ul className="mt-1 list-disc pl-5">{goalReview.missing_requirements.map((item, index) => <li key={index}>{item}</li>)}</ul>
        </div>}
        {goalReview.unrequested_steps.length > 0 && <p className="mt-3 text-sm text-red-700">Confirmation is blocked because the plan includes unrequested actions.</p>}
    </section>;

    const getStatusBgColor = (status?: string) => {
        switch (status) {
            case 'success':
            case 'completed':
                return 'bg-green-50 border-l-4 border-green-500';
            case 'running':
                return 'bg-blue-50 border-l-4 border-blue-500';
            case 'failed':
                return 'bg-red-50 border-l-4 border-red-500';
            case 'pending':
            default:
                return 'bg-slate-50 border-l-4 border-slate-300';
        }
    };

    const getStatusBadge = (status?: string) => {
        switch (status) {
            case 'success':
            case 'completed':
                return { bg: 'bg-green-100', text: 'text-green-800', label: 'Completed' };
            case 'running':
                return { bg: 'bg-blue-100', text: 'text-blue-800', label: 'Running' };
            case 'failed':
                return { bg: 'bg-red-100', text: 'text-red-800', label: 'Failed' };
            case 'pending':
            default:
                return { bg: 'bg-slate-100', text: 'text-slate-800', label: 'Pending' };
        }
    };

    const getProgressWidth = (status?: string) => {
        switch (status) {
            case 'success':
            case 'completed':
                return 'w-full bg-green-500';
            case 'running':
                return 'w-2/3 bg-blue-500';
            case 'failed':
                return 'w-1/2 bg-red-500';
            default:
                return 'w-0 bg-slate-300';
        }
    };

    if (!currentPlanResponse?.plan || executionSteps.length === 0) {
        if (directResult) {
            return (
                <div className="flex flex-1 flex-col gap-4 overflow-y-auto">
                    {mcpPreferences}
                    {summaryCard && (
                        <div className="rounded-lg border border-emerald-200 bg-emerald-50 p-4">
                            <div className="mb-2 text-sm font-semibold text-emerald-900">{summaryCard.headline}</div>
                            <div className="text-sm leading-6 text-slate-700">{summaryCard.summary}</div>
                            {summaryCard.nextAction && (
                                <div className="mt-3 text-xs text-slate-600">{summaryCard.nextAction}</div>
                            )}
                        </div>
                    )}
                    {/* Render direct result data with expandable lists */}
                    {directResult.data && Object.keys(directResult.data).length > 0 && (
                        <div className="rounded-lg border border-slate-200 bg-white p-4">
                            <div className="mb-2 text-sm font-semibold text-slate-700">Execution results</div>
                            <ExecutionResultRenderer
                                data={directResult.data}
                                resultContent={directResult.content}
                            />
                        </div>
                    )}
                    <div className="rounded-lg border border-slate-200 bg-white p-4">
                        <button
                            type="button"
                            onClick={() => setShowDebugDetails((value) => !value)}
                            className="flex w-full items-center justify-between text-left text-sm font-semibold text-slate-700"
                        >
                            <span>Debug Details</span>
                            <span className="text-xs text-slate-500">{showDebugDetails ? 'Hide' : 'Expand'}</span>
                        </button>
                        {showDebugDetails && (
                            <div className="mt-4 space-y-3">
                                <div className="text-xs text-slate-600">
                                    Resolved mode: {resolvedMode}
                                </div>
                                <div className="rounded bg-slate-50 px-3 py-2 font-mono text-sm text-slate-700">
                                    {directResult.serverName}.{directResult.toolName}
                                </div>
                                {Object.keys(directResult.params ?? {}).length > 0 && (
                                    <pre className="overflow-auto rounded bg-slate-50 p-3 text-xs text-slate-600">
                                        {JSON.stringify(directResult.params, null, 2)}
                                    </pre>
                                )}
                                {directResult.data && Object.keys(directResult.data).length > 0 && (
                                    <pre className="overflow-auto rounded bg-slate-50 p-3 text-xs text-slate-500">
                                        {JSON.stringify(directResult.data, null, 2)}
                                    </pre>
                                )}
                            </div>
                        )}
                    </div>

                    {showDebugDetails && retrievalDiagnostics && (
                        <div className="rounded-lg border border-slate-200 bg-slate-50 p-4">
                            <div className="mb-2 text-sm font-semibold text-slate-700">Retrieval Diagnostics</div>
                            <div className="grid gap-2 text-xs text-slate-600 md:grid-cols-2">
                                <div>Requested mode: {retrievalDiagnostics.requested_mode ?? 'auto'}</div>
                                <div>Requested retrieval: {retrievalDiagnostics.requested_retrieval_backend ?? 'auto'}</div>
                                <div>Resolved mode: {retrievalDiagnostics.resolved_mode ?? resolvedMode}</div>
                                <div>Retrieval backend: {retrievalDiagnostics.retrieval_backend ?? 'n/a'}</div>
                                <div>Remote candidates: {retrievalDiagnostics.remote_candidate_count ?? 0}</div>
                                <div>Remote top score: {retrievalDiagnostics.remote_top_score ?? 'n/a'}</div>
                                <div>Keyword hits: {retrievalDiagnostics.keyword_hits ?? 0}</div>
                                <div>Vector hits: {retrievalDiagnostics.vector_hits ?? 0}</div>
                                <div>Raw candidates: {retrievalDiagnostics.raw_candidate_count ?? 0}</div>
                                <div>Prompt candidates: {retrievalDiagnostics.prompt_candidate_count ?? 0}</div>
                                <div>Embedding provider: {retrievalDiagnostics.embedding_provider ?? 'n/a'}</div>
                                <div>Embedding model: {retrievalDiagnostics.embedding_model ?? 'n/a'}</div>
                                <div>Fallback reason: {retrievalDiagnostics.remote_fallback_reason ?? 'none'}</div>
                            </div>
                        </div>
                    )}
                </div>
            );
        }

        if (goalReviewCard) return <div className="flex flex-1 flex-col gap-4 overflow-y-auto">{mcpPreferences}{goalReviewCard}</div>;

        return (
            <div className="flex flex-1 flex-col items-center justify-center text-center p-6 text-slate-600">
                <p className="text-sm">Start a task in the conversation on the left; task summaries and expandable debug details will appear here.</p>
            </div>
        );
    }

    return (
        <div className="flex flex-1 flex-col gap-6 overflow-y-auto">
            {/* MCP Selector */}
            {mcpPreferences}

            {summaryCard && (
                <div className="rounded-lg border border-blue-200 bg-blue-50 p-4">
                    <div className="mb-2 flex items-center justify-between gap-3">
                        <div className="text-sm font-semibold text-slate-800">{summaryCard.headline}</div>
                        <span className="rounded-full bg-white px-2 py-1 text-xs font-medium capitalize text-slate-600">
                            {summaryCard.statusLabel}
                        </span>
                    </div>
                    <div className="text-sm leading-6 text-slate-700">{summaryCard.summary}</div>
                    {summaryCard.detailLines && summaryCard.detailLines.length > 0 && (
                        <div className="mt-3 space-y-1 text-xs text-slate-600">
                            {summaryCard.detailLines.map((line: string) => (
                                <div key={line}>{line}</div>
                            ))}
                        </div>
                    )}
                    {summaryCard.nextAction && (
                        <div className="mt-3 text-xs text-slate-600">{summaryCard.nextAction}</div>
                    )}
                    {summaryCard.debugHint && (
                        <div className="mt-2 text-xs text-slate-500">{summaryCard.debugHint}</div>
                    )}
                </div>
            )}

            {goalReviewCard}
            {goalOutcome && <section aria-label="Results by goal" className="rounded-lg border border-slate-200 bg-white p-4">
                <h3 className="text-sm font-semibold text-slate-800">Individual results</h3>
                {goalOutcome.status === 'unreviewed' && <p className="mt-2 text-sm text-amber-900">Completion cannot be confirmed until the goals are reviewed.</p>}
                {goalOutcome.status === 'pending' && goalOutcome.requirements.length === 0 && <p className="mt-2 text-sm text-amber-900">Review missing requirements before confirming completion.</p>}
                <ul className="mt-3 space-y-2 text-sm">
                    {goalOutcome.requirements.map((item, index) => <li key={index} className="flex justify-between gap-3">
                        <span className="text-slate-700">{item.requirement}</span>
                        <span className="shrink-0 text-slate-600">{item.status === 'verified' ? 'Verified' : item.status === 'query_completed' ? 'Query completed' : 'Pending verification'}</span>
                    </li>)}
                </ul>
            </section>}

            {/* Execution Summary */}
            {executionId && (
                <div className="p-4 bg-blue-50 border border-blue-200 rounded-lg">
                    <div className="text-sm">
                        <span className="font-medium text-slate-700">Execution ID:</span>
                        <span className="text-blue-600 ml-2 font-mono">{executionId}</span>
                    </div>
                    <div className="text-sm mt-1">
                        <span className="font-medium text-slate-700">Status:</span>
                        <span className="text-slate-600 ml-2 capitalize">{executionStatus}</span>
                    </div>
                    {runBudget && <div className="mt-1 text-xs text-slate-600">
                        Execution attempts: {runBudget.attempts}/{runBudget.maximum}
                    </div>}
                    {stepTimeLimit !== null && <div className="mt-1 text-xs text-slate-600">
                        Step time limit per attempt: {stepTimeLimit} seconds
                    </div>}
                    {repairTimeLimit !== null && <div className="mt-1 text-xs text-slate-600">
                        Automatic replanning time limit: {repairTimeLimit} seconds
                    </div>}
                </div>
            )}

            {canReconcile && <button onClick={handleReconcile} disabled={isExecuting}
                className="rounded-lg border border-blue-300 px-4 py-2 text-sm text-blue-800 disabled:opacity-50">
                Reconcile actual results and continue
            </button>}

            {/* Execution-level Error Message */}
            {executionError && (
                <div className="p-4 bg-red-50 border border-red-300 rounded-lg">
                    <div className="text-sm font-semibold text-red-800 mb-2">Execution issue</div>
                    <div className="text-sm text-red-700">
                        The task did not finish. Expand Debug Details to review the cause.
                    </div>
                </div>
            )}

            {repairBudget && <div className="text-xs text-slate-500">Plan revisions: {repairBudget.attempts}/{repairBudget.maximum}</div>}
            {repairHint?.recoverable && (!repairBudget || repairBudget.attempts < repairBudget.maximum) && (
                <div className="rounded-lg border border-amber-300 bg-amber-50 p-4">
                    <div className="text-sm font-semibold text-amber-900">Add details to continue</div>
                    <div className="mt-2 text-sm text-slate-700">{repairHint.summary}</div>
                    {repairHint.suggestedAction && (
                        <div className="mt-2 text-xs text-slate-600">
                            {repairHint.suggestedAction}
                        </div>
                    )}
                    {repairHint.coachPrompt && (
                        <div className="mt-3 text-xs font-medium text-slate-700">
                            {repairHint.coachPrompt}
                        </div>
                    )}
                    <textarea
                        value={repairGuidance}
                        onChange={(e) => setRepairGuidance(e.target.value)}
                        placeholder="For example, assign the Engineer role to Alex in Engineering."
                        className="mt-3 min-h-24 w-full rounded-lg border border-amber-200 bg-white px-3 py-2 text-sm text-slate-700 outline-none focus:border-amber-400"
                        disabled={isRepairing}
                    />
                    <div className="mt-3 flex justify-end">
                        <button
                            type="button"
                            onClick={handleRepair}
                            disabled={isRepairing}
                            className="rounded-lg bg-amber-500 px-4 py-2 text-sm font-medium text-white transition hover:bg-amber-600 disabled:opacity-50"
                        >
                            {isRepairing ? 'Repairing...' : 'Try again'}
                        </button>
                    </div>
                </div>
            )}

            {/* Request-level Error Message */}
            {error && (
                <div className="p-3 bg-red-100 border border-red-300 rounded-lg text-sm text-red-700">
                    {error}
                </div>
            )}

            <div className="rounded-lg border border-slate-200 bg-white p-4">
                <button
                    type="button"
                    onClick={() => setShowDebugDetails((value) => !value)}
                    className="flex w-full items-center justify-between text-left"
                >
                    <div>
                        <div className="text-sm font-semibold text-slate-700">
                            Debug Details
                        </div>
                        <div className="mt-1 text-xs text-slate-500">
                            Internal planning, retrieval diagnostics, step status, and technical errors are shown here, hidden from production users by default.
                        </div>
                    </div>
                    <span className="text-xs text-slate-500">{showDebugDetails ? 'Hide' : 'Expand'}</span>
                </button>

                {showDebugDetails && (
                    <div className="mt-4">
                        <div className="mb-3 grid gap-2 text-xs text-slate-600 md:grid-cols-2">
                            <div>Resolved mode: {resolvedMode}</div>
                            <div>Confidence: {Math.round((currentPlanResponse.confidence ?? 0) * 100)}%</div>
                        </div>

                {retrievalDiagnostics && (
                    <div className="mb-4 rounded-lg border border-slate-200 bg-slate-50 p-4">
                        <div className="mb-2 text-sm font-semibold text-slate-700">Retrieval Diagnostics</div>
                        <div className="grid gap-2 text-xs text-slate-600 md:grid-cols-2">
                            <div>Requested mode: {retrievalDiagnostics.requested_mode ?? 'auto'}</div>
                            <div>Requested retrieval: {retrievalDiagnostics.requested_retrieval_backend ?? 'auto'}</div>
                            <div>Resolved mode: {retrievalDiagnostics.resolved_mode ?? resolvedMode}</div>
                            <div>Retrieval backend: {retrievalDiagnostics.retrieval_backend ?? 'n/a'}</div>
                            <div>Remote candidates: {retrievalDiagnostics.remote_candidate_count ?? 0}</div>
                            <div>Remote top score: {retrievalDiagnostics.remote_top_score ?? 'n/a'}</div>
                            <div>Keyword hits: {retrievalDiagnostics.keyword_hits ?? 0}</div>
                            <div>Vector hits: {retrievalDiagnostics.vector_hits ?? 0}</div>
                            <div>Raw candidates: {retrievalDiagnostics.raw_candidate_count ?? 0}</div>
                            <div>Prompt candidates: {retrievalDiagnostics.prompt_candidate_count ?? 0}</div>
                            <div>System state loaded: {retrievalDiagnostics.system_state_loaded ? 'yes' : 'no'}</div>
                            <div>Embedding provider: {retrievalDiagnostics.embedding_provider ?? 'n/a'}</div>
                            <div>Fallback reason: {retrievalDiagnostics.remote_fallback_reason ?? 'none'}</div>
                        </div>
                        {retrievalDiagnostics.top_commands && retrievalDiagnostics.top_commands.length > 0 && (
                            <div className="mt-3">
                                <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500">Top Commands</div>
                                <div className="space-y-1 font-mono text-xs text-slate-700">
                                    {retrievalDiagnostics.top_commands.map((command) => (
                                        <div key={command}>{command}</div>
                                    ))}
                                </div>
                            </div>
                        )}
                        {llmSummary && (
                            <div className="mt-3">
                                <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500">LLM Response</div>
                                <div className="whitespace-pre-wrap rounded bg-white px-3 py-2 text-xs leading-6 text-slate-700">
                                    {llmSummary}
                                </div>
                            </div>
                        )}
                    </div>
                )}

                <div className="space-y-3">
                    {executionSteps.map((step) => {
                        const badge = getStatusBadge(step.status);
                        return (
                            <div
                                key={step.step}
                                className={`p-4 rounded-lg border transition ${getStatusBgColor(step.status)}`}
                            >
                                <div className="flex justify-between items-start mb-2">
                                    <div className="flex-1">
                                        <div className="font-medium text-slate-800">
                                            Step {step.displayStep ?? step.step}: {step.description}
                                        </div>
                                        <div className="text-xs text-slate-600 mt-1 font-mono bg-slate-100 p-2 rounded mt-2">
                                            {step.command}
                                        </div>
                                    </div>
                                    <span className={`text-xs px-2 py-1 rounded whitespace-nowrap ml-2 ${badge.bg} ${badge.text}`}>
                                        {badge.label}
                                    </span>
                                </div>

                                {/* Progress Bar */}
                                <div className="mt-2 h-1.5 bg-slate-200 rounded-full overflow-hidden">
                                    <div className={`h-full rounded-full ${getProgressWidth(step.status)}`} />
                                </div>

                                {/* Step Result or Error */}
                                {(step.result_content || step.result || step.response_data) && (
                                    <div className="mt-2 text-xs bg-green-50 p-3 rounded overflow-auto max-h-64">
                                        <ExecutionResultRenderer
                                            data={step.response_data || step.result}
                                            resultContent={step.result_content}
                                        />
                                    </div>
                                )}

                                {step.error_message && (
                                    <div className="mt-2 p-3 rounded bg-red-50 border border-red-200">
                                        <div className="text-xs font-semibold text-red-800 mb-1">Error Details:</div>
                                        <div className="text-xs text-red-700 font-mono whitespace-pre-wrap overflow-auto max-h-24">
                                            {step.error_message}
                                        </div>
                                    </div>
                                )}

                                {step.error && !step.error_message && (
                                    <div className="mt-2 text-xs text-red-700 bg-red-50 p-2 rounded font-mono">
                                        Error: {step.error}
                                    </div>
                                )}

                                {step.response_data && step.status === 'failed' && (
                                    <div className="mt-2 p-3 rounded bg-orange-50 border border-orange-200">
                                        <div className="text-xs font-semibold text-orange-800 mb-1">Response Data:</div>
                                        <div className="text-xs text-orange-700 font-mono overflow-auto max-h-32 whitespace-pre-wrap">
                                            {typeof step.response_data === 'string' ? step.response_data : JSON.stringify(step.response_data, null, 2)}
                                        </div>
                                    </div>
                                )}
                            </div>
                        );
                    })}
                </div>
                    </div>
                )}
            </div>

            {recoveryMessage && <div className="text-sm text-slate-700">{recoveryMessage}</div>}
            {cancelRequested && <div className="text-sm text-amber-800">{executionStatus === 'cancelled' || currentPlanResponse?.taskState === 'cancelled'
                ? 'Remaining steps stopped. Completed results were kept.'
                : 'Cancellation requested. In-flight operations still need verification. Completed results were kept.'}</div>}
            {/* Execute Button */}
            <div className="flex gap-2 mt-auto">
                {isExecuting && <button onClick={handleCancel} disabled={isCancelling || cancelRequested}
                    className="rounded-lg border border-amber-400 px-4 py-3 text-sm text-amber-900 disabled:opacity-50">
                    {cancelRequested ? 'Cancellation requested' : isCancelling ? 'Cancelling…' : 'Cancel remaining steps'}
                </button>}
                <button
                    onClick={handleExecuteAll}
                    disabled={isExecuting || isRepairing || isRestoringTask || !!taskReadError || currentPlanResponse?.goalReview?.covered === false || currentPlanResponse?.autoContinue || executionSteps.length === 0 || !currentPlanResponse?.taskId || currentPlanResponse.taskState !== 'awaiting_confirmation'}
                    className="flex-1 py-3 bg-gradient-to-r from-green-500 to-emerald-400 hover:from-green-600 hover:to-emerald-500 text-white text-sm rounded-lg font-medium disabled:opacity-50 disabled:cursor-not-allowed transition"
                >
                    {isExecuting ? 'Executing...' : 'Execute All'}
                </button>
            </div>
        </div>
    );
};

export default PlannerExecutorPanel;
