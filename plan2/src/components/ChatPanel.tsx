import React, { useState, useRef, useEffect } from 'react';
import { api } from '../lib/api';
import { taskActionError } from '../lib/taskFeedback';
import { useTask, PlanResponse, getAssistantContent } from '../contexts/TaskContext';
import ReactMarkdown from 'react-markdown';
import MermaidBlock from './MermaidBlock';

type PlanningMode = 'auto' | 'cmdengine' | 'mcp';
type RetrievalBackend = 'auto' | 'docintel';

function normalizeToolTextAsMarkdown(content: string): string {
    return content
        .replace(/^(Found .+)$/gm, '**$1**')
        .replace(/^(Members|Organizations):$/gm, '**$1:**')
        .replace(/^Member:\s*(.+)$/gm, '**Member: $1**')
        .replace(/^\s*•\s+/gm, '- ')
        .replace(/^\s*\.\.\. and/gm, '- ... and')
        .replace(/^(ID|Email|Status):\s*(.+)$/gm, '- **$1**: $2');
}

function TemplateCopy({ text }: { text: string }) {
    const [state, setState] = useState<'ready' | 'copied' | 'manual'>('ready');
    const english = /^Please /i.test(text);
    const copy = async () => {
        try {
            await navigator.clipboard.writeText(text);
            setState('copied');
        } catch {
            setState('manual');
        }
    };
    return (
        <div className="mt-3 space-y-2">
            <p className="text-sm">{english
                ? 'Copy the text, fill in the blanks, then paste it below and click Plan.'
                : '复制后填好空白，粘贴到下方，点击 Plan 继续。'}</p>
            <button type="button" onClick={copy} className="rounded-md border border-slate-300 bg-white px-3 py-1.5 font-medium text-blue-700">
                {state === 'copied' ? (english ? 'Copied' : '已复制') : (english ? 'Copy text' : '复制文本')}
            </button>
            {state === 'manual' && (
                <label className="block">
                    {english ? 'Select and copy the template manually' : '请选中下方文本手动复制'}
                    <textarea readOnly rows={5} value={text} onFocus={e => e.target.select()}
                        className="block w-full rounded border p-2 font-mono text-sm" />
                </label>
            )}
        </div>
    );
}

const ChatPanel: React.FC = () => {
    const {
        conversationHistory,
        setConversationHistory,
        lastQuestion,
        setLastQuestion,
        currentPlanResponse,
        setCurrentPlanResponse,
        selectedCommandSets,
        planningMode,
        setPlanningMode,
        retrievalBackend,
        setRetrievalBackend,
        taskViewVersion, isCurrentTaskView, isRestoringTask, taskReadError, startNewTask
    } = useTask();
    const template = lastQuestion?.includes('____') && lastQuestion.includes('\n') ? lastQuestion : null;
    const taskBusy = isRestoringTask || !!taskReadError || currentPlanResponse?.autoContinue || ['created', 'running', 'cancelling', 'recovering', 'planning', 'verifying'].includes(currentPlanResponse?.taskState || '');
    const [goal, setGoal] = useState('');
    const [isLoading, setIsLoading] = useState(false);
    const [error, setError] = useState('');
    const [isComposing, setIsComposing] = useState(false);
    const pendingRequest = useRef<{ key: string; id: string } | null>(null);
    const messagesEndRef = useRef<HTMLDivElement>(null);

    useEffect(() => {
        pendingRequest.current = null; setIsLoading(false); setError(''); setGoal('');
    }, [taskViewVersion]);

    useEffect(() => { setLastQuestion(currentPlanResponse?.question || null); }, [currentPlanResponse?.question]);

    // Auto-scroll to latest message
    useEffect(() => {
        messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
    }, [conversationHistory]);

    const handlePlanTask = async () => {
        if (!goal.trim() || taskBusy) return;

        const version = taskViewVersion;
        setIsLoading(true);
        setError('');

        try {
            // 立即显示用户输入到对话历史
            const newHistory = [
                ...conversationHistory,
                { role: 'user' as const, content: goal }
            ];
            setConversationHistory(newHistory);
            
            // 立即清除输入框
            setGoal('');

            const continuing = currentPlanResponse?.taskId &&
                ['waiting_user', 'awaiting_confirmation', 'failed', 'partial', 'needs_review', 'awaiting_verification'].includes(currentPlanResponse.taskState || '');
            const requestKey = JSON.stringify([goal, continuing ? currentPlanResponse.taskId : null,
                continuing ? currentPlanResponse.taskRevision : null]);
            if (pendingRequest.current?.key !== requestKey) {
                pendingRequest.current = { key: requestKey, id: Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('') };
            }
            const payload: any = {
                goal,
                requestId: pendingRequest.current.id,
                ...(continuing ? { taskId: currentPlanResponse.taskId,
                    taskRevision: currentPlanResponse.taskRevision } : {})
            };

            payload.context = {
                ...(selectedCommandSets.length > 0 ? { commandSetNames: selectedCommandSets } : {}),
                planningMode,
                retrievalBackend,
            };

            // 在对话中添加加载状态的占位符
            const historyWithLoading = [
                ...newHistory,
                { role: 'assistant' as const, content: '__LOADING__' }
            ];
            setConversationHistory(historyWithLoading);

            const res = await api.post<PlanResponse>('/tasks/', payload);
            if (!isCurrentTaskView(version)) return;
            const data = res.data;
            pendingRequest.current = null;

            // 移除加载占位符，添加实际响应
            const finalHistory = [
                ...newHistory
            ];

            const assistantContent = getAssistantContent(data);

            if (data.question) {
                setLastQuestion(data.question);
            } else {
                setLastQuestion(null);
            }

            if (assistantContent) {
                finalHistory.push({ role: 'assistant' as const, content: assistantContent });
            }

            setConversationHistory(finalHistory);
            setCurrentPlanResponse(data);
        } catch (err: any) {
            if (!isCurrentTaskView(version)) return;
            // 恢复此前的历史和可编辑草稿，重试沿用当前请求标识。
            setGoal(goal);
            setConversationHistory(
                conversationHistory.filter((msg) => msg.content !== '__LOADING__')
            );
            setError(taskActionError(err, '暂时无法规划任务，请稍后重试。'));
        } finally {
            if (isCurrentTaskView(version)) setIsLoading(false);
        }
    };

    const handleClearConversation = () => {
        pendingRequest.current = null;
        startNewTask();
        setGoal('');
        setError('');
    };

    // Loading animation component
    const LoadingDots = () => (
        <div className="flex items-center gap-1">
            <span className="w-2 h-2 bg-slate-600 rounded-full animate-bounce" style={{ animationDelay: '0ms' }} />
            <span className="w-2 h-2 bg-slate-600 rounded-full animate-bounce" style={{ animationDelay: '150ms' }} />
            <span className="w-2 h-2 bg-slate-600 rounded-full animate-bounce" style={{ animationDelay: '300ms' }} />
        </div>
    );

    return (
        <div className="flex flex-1 flex-col overflow-hidden gap-4">
            {/* Conversation History */}
            <div className="chat-messages flex flex-1 flex-col gap-4 overflow-y-auto pr-1">
                {conversationHistory.map((msg, idx) => (
                    <div
                        key={idx}
                        className={`max-w-[85%] p-3 rounded-lg text-sm leading-relaxed shadow-sm overflow-auto ${msg.role === 'user'
                            ? 'ml-auto rounded-br-none bg-blue-500 text-white'
                            : 'rounded-bl-none bg-slate-100 text-slate-800'
                            }`}
                    >
                        {msg.content === '__LOADING__' ? (
                            <LoadingDots />
                        ) : (
                            <div className="markdown-content">
                                {msg.content === template || (msg.role === 'user' && msg.content.includes('\\n')) ? (
                                    <div className="whitespace-pre-wrap">{msg.content}</div>
                                ) : <ReactMarkdown
                                    components={{
                                        code({ inline, className, children, ...props }: any) {
                                            const match = /language-(\w+)/.exec(className || '');
                                            const code = String(children || '').replace(/\n$/, '');
                                            if (!inline && match?.[1] === 'mermaid') {
                                                return <MermaidBlock chart={code} />;
                                            }
                                            return (
                                                <code className={className} {...props}>
                                                    {children}
                                                </code>
                                            );
                                        }
                                    }}
                                >
                                    {msg.role === 'assistant' ? normalizeToolTextAsMarkdown(msg.content) : msg.content}
                                </ReactMarkdown>}
                                {template && msg.role === 'assistant' && idx === conversationHistory.length - 1 &&
                                    <TemplateCopy key={template} text={template} />}
                            </div>
                        )}
                    </div>
                ))}
                <div ref={messagesEndRef} />
            </div>

            {/* Error Message */}
            {error && (
                <div className="p-3 bg-red-100 border border-red-300 rounded-lg text-sm text-red-700">
                    {error}
                </div>
            )}

            {/* Input Area */}
            <div className="flex items-center gap-3 flex-wrap">
                <label className="text-xs font-semibold uppercase tracking-wide text-slate-500">Mode</label>
                <select
                    value={planningMode}
                    onChange={(e) => setPlanningMode(e.target.value as PlanningMode)}
                    className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm text-slate-700 outline-none focus:border-blue-500"
                    disabled={isLoading}
                >
                    <option value="auto">Auto</option>
                    <option value="cmdengine">CmdEngine</option>
                    <option value="mcp">MCP Direct</option>
                </select>
                <label className="text-xs font-semibold uppercase tracking-wide text-slate-500">Retrieval</label>
                <select
                    value={retrievalBackend}
                    onChange={(e) => setRetrievalBackend(e.target.value as RetrievalBackend)}
                    className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm text-slate-700 outline-none focus:border-blue-500"
                    disabled={isLoading}
                >
                    <option value="auto">Auto</option>
                    <option value="docintel">DocIntel</option>
                </select>
            </div>

            <div className="flex gap-2">
                <textarea
                    rows={template || goal.includes('\n') ? 5 : 1}
                    value={goal}
                    onChange={(e) => setGoal(e.target.value)}
                    onCompositionStart={() => setIsComposing(true)}
                    onCompositionEnd={() => setIsComposing(false)}
                    onKeyDown={(e) => {
                        if (e.key === 'Enter' && !e.shiftKey && !template && !goal.includes('\n') && !isComposing && !isLoading && !taskBusy) {
                            e.preventDefault();
                            handlePlanTask();
                        }
                    }}
                    placeholder={lastQuestion ? "Answer the AI's question..." : "Describe your task..."}
                    className="min-w-0 flex-1 resize-y p-3 text-sm border border-slate-200 rounded-lg bg-white focus:bg-white focus:border-blue-500 focus:outline-none disabled:opacity-50"
                    disabled={isLoading}
                />
                <button
                    onClick={handlePlanTask}
                    disabled={isLoading || taskBusy || !goal.trim()}
                    className="px-4 py-3 bg-blue-500 hover:bg-blue-600 text-white text-sm rounded-lg font-medium disabled:opacity-50 disabled:cursor-not-allowed transition"
                >
                    {isLoading ? 'Planning...' : 'Plan'}
                </button>
                {conversationHistory.length > 0 && (
                    <button
                        onClick={handleClearConversation}
                        disabled={isLoading}
                        className="px-4 py-3 bg-slate-200 hover:bg-slate-300 text-slate-700 text-sm rounded-lg font-medium transition"
                    >
                        Clear
                    </button>
                )}
            </div>
        </div>
    );
};

export default ChatPanel;
