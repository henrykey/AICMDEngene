import React, { useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { api } from '../lib/api';
import { useTask } from '../contexts/TaskContext';

interface TaskRow {
    taskId: string;
    goal: string;
    status: string;
    updatedAt: string;
}
interface TaskPage { items: TaskRow[]; nextCursor: string | null; }
const labels: Record<string, string> = {
    created: '尚未规划', planning: '规划中', waiting_user: '等待补充', awaiting_confirmation: '待确认',
    running: '执行中', verifying: '核验中', recovering: '恢复判断中', cancelling: '取消中', cancelled: '已取消',
    partial: '部分完成', failed: '未完成', completed: '已完成', needs_review: '待核对', awaiting_verification: '待核验',
};

export default function TaskHistory(): React.ReactElement {
    const { currentPlanResponse, taskViewVersion, isCurrentTaskView, isRestoringTask, taskReadError,
        canContinueTask, loadTask, refreshTask, startNewTask, setCurrentPlanResponse } = useTask();
    const location = useLocation();
    const navigate = useNavigate();
    const locationRef = useRef(location);
    locationRef.current = location;
    const currentRef = useRef(currentPlanResponse);
    currentRef.current = currentPlanResponse;
    const previousTask = useRef<string | null>(null);
    const requestedId = new URLSearchParams(location.search).get('task');
    useEffect(() => {
        if (requestedId && requestedId !== currentRef.current?.taskId) void loadTask(requestedId);
    }, [requestedId, loadTask]);
    useEffect(() => {
        if (isRestoringTask || !isCurrentTaskView(taskViewVersion)) return;
        const taskId = currentPlanResponse?.taskId || null;
        const params = new URLSearchParams(locationRef.current.search);
        if (taskId) params.set('task', taskId);
        else if (previousTask.current || taskViewVersion > 0) params.delete('task');
        else return;
        previousTask.current = taskId;
        const search = params.toString();
        if (search !== locationRef.current.search.replace(/^\?/, '')) {
            navigate({ pathname: locationRef.current.pathname, search }, { replace: true });
        }
    }, [currentPlanResponse?.taskId, isRestoringTask, taskViewVersion, isCurrentTaskView, navigate]);

    const [open, setOpen] = useState(false);
    const [input, setInput] = useState('');
    const [query, setQuery] = useState('');
    const [rows, setRows] = useState<TaskRow[]>([]);
    const [cursor, setCursor] = useState<string | null>(null);
    const [loading, setLoading] = useState(false);
    const [error, setError] = useState('');
    const [reload, setReload] = useState(0);
    const listGeneration = useRef(0);
    const [continuing, setContinuing] = useState(false);
    const [continueError, setContinueError] = useState('');
    const [verifying, setVerifying] = useState(false);
    useEffect(() => { setContinuing(false); setVerifying(false); setContinueError(''); }, [taskViewVersion]);
    useEffect(() => {
        if (!open) { listGeneration.current += 1; return; }
        const generation = ++listGeneration.current;
        setLoading(true); setError(''); setRows([]); setCursor(null);
        api.post<TaskPage>('/tasks/search', { query, limit: 20 }).then(response => {
            if (generation !== listGeneration.current) return;
            setRows(response.data.items); setCursor(response.data.nextCursor);
        }).catch(() => {
            if (generation === listGeneration.current) setError('暂时无法读取我的任务，请重试。');
        }).finally(() => { if (generation === listGeneration.current) setLoading(false); });
        return () => { listGeneration.current += 1; };
    }, [open, query, reload]);
    const more = async () => {
        if (!cursor || loading) return;
        const generation = listGeneration.current;
        setLoading(true); setError('');
        try {
            const response = await api.post<TaskPage>('/tasks/search', { query, limit: 20, cursor });
            if (generation !== listGeneration.current) return;
            setRows(previous => Array.from(new Map([...previous, ...response.data.items].map(row => [row.taskId, row])).values()));
            setCursor(response.data.nextCursor);
        } catch {
            if (generation === listGeneration.current) setError('暂时无法读取更多任务，请重试。');
        } finally { if (generation === listGeneration.current) setLoading(false); }
    };
    const continueTask = async () => {
        if (!currentPlanResponse?.taskId || currentPlanResponse.taskRevision === undefined || continuing) return;
        const version = taskViewVersion;
        setContinuing(true); setContinueError('');
        try {
            await api.post(`/tasks/${currentPlanResponse.taskId}/continue`, { revision: currentPlanResponse.taskRevision });
            if (isCurrentTaskView(version)) await refreshTask();
        } catch (failure: any) {
            if (!isCurrentTaskView(version)) return;
            if (failure.response?.status === 409) await refreshTask();
            else setContinueError('暂时无法恢复任务，请刷新状态后重试。');
        } finally { if (isCurrentTaskView(version)) setContinuing(false); }
    };

    const verifyTask = async () => {
        if (!currentPlanResponse?.taskId || currentPlanResponse.taskRevision === undefined || verifying) return;
        const version = taskViewVersion;
        setVerifying(true); setContinueError('');
        setCurrentPlanResponse({ ...currentPlanResponse, taskState: 'verifying' });
        try {
            await api.post(`/tasks/${currentPlanResponse.taskId}/verify`, { revision: currentPlanResponse.taskRevision });
        } catch (failure: any) {
            if (isCurrentTaskView(version) && failure.response?.status !== 409) setContinueError('暂时无法重新核验，请读取最新状态后重试。');
        } finally {
            if (isCurrentTaskView(version)) {
                await refreshTask();
                if (isCurrentTaskView(version)) setVerifying(false);
            }
        }
    };

    return <div className="relative shrink-0 border-b border-slate-200 bg-white px-6 py-2">
        <div className="flex flex-wrap items-center gap-3 text-sm">
            <button type="button" onClick={() => { startNewTask(); setOpen(false); }}
                title="新任务不会取消原任务，可从我的任务返回。" className="rounded-lg bg-blue-600 px-4 py-2 font-medium text-white">新任务</button>
            <button type="button" aria-expanded={open} onClick={() => setOpen(value => !value)}
                className="rounded-lg border border-slate-300 px-3 py-2">我的任务</button>
            {currentPlanResponse?.taskId && <>
                <span className="max-w-md truncate text-slate-600" title={currentPlanResponse.taskGoal}>
                    {labels[currentPlanResponse.taskState || ''] || '状态已更新'} · {currentPlanResponse.taskGoal}
                </span>
                <button type="button" onClick={() => void refreshTask()} disabled={isRestoringTask || continuing}
                    className="text-blue-700 disabled:opacity-50">刷新状态</button>
            </>}
            {currentPlanResponse?.executionId && ['completed', 'awaiting_verification', 'verifying'].includes(currentPlanResponse.taskState || '') &&
                <button type="button" onClick={verifyTask} disabled={verifying || isRestoringTask || currentPlanResponse.taskState === 'verifying'}
                    title="只读核验已有结果，不会重发创建或授权操作。" className="rounded border border-blue-300 px-3 py-1 text-blue-700 disabled:opacity-50">
                    {verifying || currentPlanResponse.taskState === 'verifying' ? '核验中…' : '只读重新核验'}
                </button>}
            {isRestoringTask && <span role="status" className="text-slate-500">读取任务中…</span>}
            {canContinueTask && <button type="button" onClick={continueTask} disabled={continuing || isRestoringTask}
                className="rounded border border-amber-400 px-3 py-1 text-amber-900 disabled:opacity-50">{continuing ? '恢复中…' : '继续恢复'}</button>}
        </div>
        {(taskReadError || continueError) && <p role="alert" className="mt-2 text-sm text-red-700">{taskReadError || continueError}</p>}
        {open && <section aria-label="我的任务列表" className="absolute left-6 right-6 top-full z-20 mt-1 rounded-xl border border-slate-200 bg-white p-4 shadow-lg">
            <form className="flex gap-2" onSubmit={event => { event.preventDefault(); setQuery(input.trim()); setReload(value => value+1); }}>
                <input aria-label="搜索我的任务" placeholder="按任务目标搜索" value={input} maxLength={200}
                    onChange={event => setInput(event.target.value)} className="min-w-0 flex-1 rounded border border-slate-300 px-3 py-2" />
                <button type="submit" disabled={loading} className="rounded border border-slate-300 px-3 disabled:opacity-50">搜索</button>
                <button type="button" disabled={loading} onClick={() => setReload(value => value+1)} className="rounded border border-slate-300 px-3 disabled:opacity-50">刷新列表</button>
            </form>
            {loading && <p role="status" className="mt-3 text-sm text-slate-500">正在查询我的任务…</p>}
            {error && <p role="alert" className="mt-3 text-sm text-red-700">{error}</p>}
            {!loading && !error && rows.length === 0 && <p className="mt-4 text-sm text-slate-500">没有找到匹配的任务。</p>}
            <ul className="mt-3 max-h-72 overflow-auto divide-y divide-slate-100">
                {rows.map(row => <li key={row.taskId} className="flex items-center gap-3 py-3 text-sm">
                    <div className="min-w-0 flex-1"><p className="truncate font-medium text-slate-800" title={row.goal}>{row.goal}</p>
                        <p className="mt-1 text-xs text-slate-500">{labels[row.status] || '状态已更新'} · {new Date(row.updatedAt).toLocaleString()}</p></div>
                    <button type="button" aria-label={`打开任务：${row.goal}`} onClick={() => {
                        const params = new URLSearchParams(locationRef.current.search); params.set('task', row.taskId);
                        navigate({ pathname: locationRef.current.pathname, search: params.toString() }); setOpen(false);
                    }}
                        className="rounded border border-blue-300 px-3 py-1 text-blue-700">打开</button>
                </li>)}
            </ul>
            {cursor && <button type="button" onClick={more} disabled={loading} className="mt-3 text-sm text-blue-700 disabled:opacity-50">加载更多</button>}
        </section>}
    </div>;
}
