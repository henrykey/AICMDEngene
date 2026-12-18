import { api } from '../lib/api';
import React, { createContext, useContext, useState, ReactNode, useCallback, useRef, useEffect } from 'react';

export interface PlanStep {
    step: number;
    description: string;
    command: string;
    params: Record<string, any>;
}

export interface PlanResponse {
    replyLanguage?: 'en' | 'zh';
    goalReview?: {
        covered: boolean;
        requirements: { requirement: string; steps: number[]; verification_kind?: "state" | "query" }[];
        missing_requirements: string[];
        unrequested_steps: number[];
        question?: string | null;
    } | null;
    executionId?: string;
    autoContinue?: boolean;
    taskGoal?: string;
    taskId?: string;
    taskRevision?: number;
    taskState?: string;
    type: string;
    confidence: number;
    plan?: PlanStep[];
    question?: string;
    llmSummary?: string;
    llm_summary?: string;
    assistantMessage?: string;
    assistant_message?: string;
    userPlan?: {
        headline: string;
        summary: string;
        steps: string[];
        nextAction?: string;
        debugHint?: string;
    };
    user_plan?: {
        headline: string;
        summary: string;
        steps: string[];
        nextAction?: string;
        next_action?: string;
        debugHint?: string;
        debug_hint?: string;
    };
    debugAvailable?: boolean;
    debug_available?: boolean;
    resolvedMode?: string;
    retrievalDiagnostics?: {
        requested_retrieval_backend?: string;
        retrieval_backend?: string;
        remote_candidate_count?: number;
        remote_top_score?: number;
        remote_fallback_reason?: string;
        keyword_hits: number;
        vector_hits: number;
        raw_candidate_count: number;
        prompt_candidate_count: number;
        embedding_provider?: string;
        embedding_model?: string;
        requested_mode?: string;
        resolved_mode?: string;
        system_state_loaded?: boolean;
        top_commands?: string[];
    };
    directResult?: {
        serverName: string;
        toolName: string;
        params: Record<string, any>;
        content: string;
        data: Record<string, any>;
    };
    direct_result?: {
        serverName?: string;
        server_name?: string;
        toolName?: string;
        tool_name?: string;
        params: Record<string, any>;
        content: string;
        data: Record<string, any>;
    };
    risk_assessment?: {
        level: 'normal' | 'high' | 'critical';
        message: string;
    }
}

export function getAssistantContent(data: PlanResponse): string | undefined {
    return data.directResult?.content || data.direct_result?.content || data.assistantMessage || data.assistant_message ||
        data.question || data.userPlan?.summary || data.user_plan?.summary;
}

export interface ConversationMessage {
    role: 'user' | 'assistant';
    content: string;
}

export interface MCPToolInfo {
    name: string;
    description: string;
    input_schema: Record<string, any>;
}

export interface MCPServerInfo {
    name: string;
    version: string;
    description: string;
    status: 'running' | 'stopped' | 'error';
    tools: MCPToolInfo[];
}

export interface SavedTask {
    taskId: string;
    goal: string;
    status: string;
    revision: number;
    history: Array<{ role: string; content: string }>;
    planResponse: PlanResponse;
    execution_id?: string;
    execution_status?: string;
    canContinue: boolean;
    context?: { planning_mode?: string; retrieval_backend?: string; command_set_names?: string[] };
}

export interface TaskContextType {
    taskViewVersion: number;
    isCurrentTaskView: (version: number) => boolean;
    isRestoringTask: boolean;
    taskReadError: string;
    canContinueTask: boolean;
    loadTask: (taskId: string) => Promise<boolean>;
    refreshTask: () => Promise<boolean>;
    startNewTask: () => void;

    // Chat state
    conversationHistory: ConversationMessage[];
    setConversationHistory: React.Dispatch<React.SetStateAction<ConversationMessage[]>>;
    lastQuestion: string | null;
    setLastQuestion: (question: string | null) => void;

    // Plan state
    currentPlan: PlanStep[] | null;
    setCurrentPlan: (plan: PlanStep[] | null) => void;
    currentPlanResponse: PlanResponse | null;
    setCurrentPlanResponse: React.Dispatch<React.SetStateAction<PlanResponse | null>>;

    // Execution state
    executionId: string | null;
    setExecutionId: (id: string | null) => void;
    executionStatus: string | null;
    setExecutionStatus: (status: string | null) => void;

    // MCP selection state
    selectedMcp: string | null;
    setSelectedMcp: (mcp: string | null) => void;
    availableMcps: MCPServerInfo[];
    setAvailableMcps: (mcps: MCPServerInfo[]) => void;

    // Command Sets selection state
    selectedCommandSets: string[];
    setSelectedCommandSets: (sets: string[]) => void;

    // Planning mode
    planningMode: 'auto' | 'cmdengine' | 'mcp';
    setPlanningMode: (mode: 'auto' | 'cmdengine' | 'mcp') => void;
    retrievalBackend: 'auto' | 'docintel';
    setRetrievalBackend: (backend: 'auto' | 'docintel') => void;
}

const TaskContext = createContext<TaskContextType | undefined>(undefined);

export const TaskProvider: React.FC<{ children: ReactNode }> = ({ children }) => {
    const [view, setView] = useState<{ conversationHistory: ConversationMessage[]; currentPlanResponse: PlanResponse | null; canContinueTask: boolean }>({
        conversationHistory: [], currentPlanResponse: null, canContinueTask: false,
    });
    const { conversationHistory, currentPlanResponse, canContinueTask } = view;
    const setConversationHistory = useCallback<React.Dispatch<React.SetStateAction<ConversationMessage[]>>>(action => {
        setView(previous => ({ ...previous, conversationHistory: typeof action === 'function' ? action(previous.conversationHistory) : action }));
    }, []);
    const setCurrentPlanResponse = useCallback<React.Dispatch<React.SetStateAction<PlanResponse | null>>>(action => {
        setView(previous => ({ ...previous, canContinueTask: false, currentPlanResponse: typeof action === 'function' ? action(previous.currentPlanResponse) : action }));
    }, []);
    const [lastQuestion, setLastQuestion] = useState<string | null>(null);
    const [currentPlan, setCurrentPlan] = useState<PlanStep[] | null>(null);
    const [executionId, setExecutionId] = useState<string | null>(null);
    const [executionStatus, setExecutionStatus] = useState<string | null>(null);
    const [selectedMcp, setSelectedMcp] = useState<string | null>(null);
    const [availableMcps, setAvailableMcps] = useState<MCPServerInfo[]>([]);
    const [selectedCommandSets, setSelectedCommandSets] = useState<string[]>([]);
    const [planningMode, setPlanningMode] = useState<'auto' | 'cmdengine' | 'mcp'>('auto');
    const [retrievalBackend, setRetrievalBackend] = useState<'auto' | 'docintel'>('auto');

    const [taskViewVersion, setTaskViewVersion] = useState(0);
    const viewVersion = useRef(0);
    const alive = useRef(true);
    const currentResponse = useRef(currentPlanResponse);
    currentResponse.current = currentPlanResponse;
    const [isRestoringTask, setIsRestoringTask] = useState(false);
    const [taskReadError, setTaskReadError] = useState('');
    const refreshing = useRef<number | null>(null);
    useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
    const isCurrentTaskView = useCallback((version: number) => alive.current && viewVersion.current === version, []);
    const applySavedTask = useCallback((saved: SavedTask, version: number) => {
        setView(previous => {
            if (!isCurrentTaskView(version)) return previous;
            if (previous.currentPlanResponse?.taskId === saved.taskId &&
                (previous.currentPlanResponse.taskRevision || 0) > saved.revision) return previous;
            const history = saved.history.filter(turn => turn.role === 'user' || turn.role === 'assistant') as ConversationMessage[];
            const message = getAssistantContent(saved.planResponse);
            if (message && (history[history.length-1]?.role !== 'assistant' || history[history.length-1]?.content !== message)) {
                history.push({ role: 'assistant', content: message });
            }
            return { currentPlanResponse: saved.planResponse, canContinueTask: saved.canContinue, conversationHistory: history };
        });
        setPlanningMode(saved.context?.planning_mode === 'mcp' ? 'mcp' : saved.context?.planning_mode === 'cmdengine' ? 'cmdengine' : 'auto');
        setRetrievalBackend(saved.context?.retrieval_backend === 'docintel' ? 'docintel' : 'auto');
        setSelectedCommandSets(saved.context?.command_set_names || []);
    }, [isCurrentTaskView]);
    const startNewTask = useCallback(() => {
        const version = ++viewVersion.current;
        setTaskViewVersion(version);
        setView({ currentPlanResponse: null, conversationHistory: [], canContinueTask: false });
        setLastQuestion(null); setCurrentPlan(null); setExecutionId(null); setExecutionStatus(null);
        setIsRestoringTask(false); setTaskReadError('');
    }, []);
    const loadTask = useCallback(async (taskId: string) => {
        const version = ++viewVersion.current;
        setTaskViewVersion(version);
        setView({ currentPlanResponse: null, conversationHistory: [], canContinueTask: false });
        setLastQuestion(null); setCurrentPlan(null); setExecutionId(null); setExecutionStatus(null);
        setIsRestoringTask(true); setTaskReadError('');
        if (!/^[a-f0-9]{32}$/.test(taskId)) {
            setTaskReadError('Invalid task link. Select a task from My tasks.'); setIsRestoringTask(false);
            return false;
        }
        try {
            const response = await api.get<SavedTask>(`/tasks/${encodeURIComponent(taskId)}`);
            if (!isCurrentTaskView(version)) return false;
            applySavedTask(response.data, version);
            return true;
        } catch (error: any) {
            if (isCurrentTaskView(version)) setTaskReadError([403, 404].includes(error.response?.status)
                ? 'Task not found or access denied.' : 'Unable to load the task. Please try again.');
            return false;
        } finally {
            if (isCurrentTaskView(version)) setIsRestoringTask(false);
        }
    }, [applySavedTask, isCurrentTaskView]);
    const refreshTask = useCallback(async () => {
        const taskId = currentResponse.current?.taskId;
        const version = viewVersion.current;
        if (!taskId || refreshing.current === version) return false;
        refreshing.current = version;
        setIsRestoringTask(true); setTaskReadError('');
        try {
            const response = await api.get<SavedTask>(`/tasks/${encodeURIComponent(taskId)}`);
            if (!isCurrentTaskView(version)) return false;
            applySavedTask(response.data, version);
            return true;
        } catch (error: any) {
            if (isCurrentTaskView(version)) {
                setTaskReadError([403, 404].includes(error.response?.status) ? 'Task not found or access denied.' : 'Unable to load the task. Please try again.');
                if ([403, 404].includes(error.response?.status)) setView({ currentPlanResponse: null, conversationHistory: [], canContinueTask: false });
            }
            return false;
        } finally {
            if (refreshing.current === version) refreshing.current = null;
            if (isCurrentTaskView(version)) setIsRestoringTask(false);
        }
    }, [applySavedTask, isCurrentTaskView]);
    useEffect(() => {
        if (!currentPlanResponse?.taskId || (currentPlanResponse.executionId && currentPlanResponse.taskState !== 'verifying') ||
            !['created', 'planning', 'recovering', 'verifying'].includes(currentPlanResponse.taskState || '') || canContinueTask || taskReadError) return;
        const timer = setTimeout(() => { void refreshTask(); }, 2000);
        return () => clearTimeout(timer);
    }, [currentPlanResponse, canContinueTask, taskReadError, refreshTask]);

    const value: TaskContextType = {
        taskViewVersion, isCurrentTaskView, isRestoringTask, taskReadError, canContinueTask, loadTask, refreshTask, startNewTask,

        conversationHistory,
        setConversationHistory,
        lastQuestion,
        setLastQuestion,
        currentPlan,
        setCurrentPlan,
        currentPlanResponse,
        setCurrentPlanResponse,
        executionId,
        setExecutionId,
        executionStatus,
        setExecutionStatus,
        selectedMcp,
        setSelectedMcp,
        availableMcps,
        setAvailableMcps,
        selectedCommandSets,
        setSelectedCommandSets,
        planningMode,
        setPlanningMode,
        retrievalBackend,
        setRetrievalBackend,
    };

    return (
        <TaskContext.Provider value={value}>
            {children}
        </TaskContext.Provider>
    );
};

export const useTask = () => {
    const context = useContext(TaskContext);
    if (!context) {
        throw new Error('useTask must be used within TaskProvider');
    }
    return context;
};
