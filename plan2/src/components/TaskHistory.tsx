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
    created: 'Not planned', planning: 'Planning', waiting_user: 'Waiting for input', awaiting_confirmation: 'Awaiting confirmation',
    running: 'Running', verifying: 'Verifying', recovering: 'Checking recovery options', cancelling: 'Cancelling', cancelled: 'Cancelled',
    partial: 'Partially completed', failed: 'Failed', completed: 'Completed', needs_review: 'Needs review', awaiting_verification: 'Pending verification',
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
            if (generation === listGeneration.current) setError('Unable to load your tasks. Please try again.');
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
            if (generation === listGeneration.current) setError('Unable to load more tasks. Please try again.');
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
            else setContinueError('Unable to resume the task. Refresh its status and try again.');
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
            if (isCurrentTaskView(version) && failure.response?.status !== 409) setContinueError('Unable to verify results. Refresh the task and try again.');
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
                title="Starting a new task keeps this one available in My tasks." className="rounded-lg bg-blue-600 px-4 py-2 font-medium text-white">New task</button>
            <button type="button" aria-expanded={open} onClick={() => setOpen(value => !value)}
                className="rounded-lg border border-slate-300 px-3 py-2">My tasks</button>
            {currentPlanResponse?.taskId && <>
                <span className="max-w-md truncate text-slate-600" title={currentPlanResponse.taskGoal}>
                    {labels[currentPlanResponse.taskState || ''] || 'Status updated'} · {currentPlanResponse.taskGoal}
                </span>
                <button type="button" onClick={() => void refreshTask()} disabled={isRestoringTask || continuing}
                    className="text-blue-700 disabled:opacity-50">Refresh status</button>
            </>}
            {currentPlanResponse?.executionId && ['completed', 'awaiting_verification', 'verifying'].includes(currentPlanResponse.taskState || '') &&
                <button type="button" onClick={verifyTask} disabled={verifying || isRestoringTask || currentPlanResponse.taskState === 'verifying'}
                    title="Check existing results without repeating changes." className="rounded border border-blue-300 px-3 py-1 text-blue-700 disabled:opacity-50">
                    {verifying || currentPlanResponse.taskState === 'verifying' ? 'Verifying…' : 'Verify results'}
                </button>}
            {isRestoringTask && <span role="status" className="text-slate-500">Loading task…</span>}
            {canContinueTask && <button type="button" onClick={continueTask} disabled={continuing || isRestoringTask}
                className="rounded border border-amber-400 px-3 py-1 text-amber-900 disabled:opacity-50">{continuing ? 'Resuming…' : 'Resume task'}</button>}
        </div>
        {(taskReadError || continueError) && <p role="alert" className="mt-2 text-sm text-red-700">{taskReadError || continueError}</p>}
        {open && <section aria-label="My task list" className="absolute left-6 right-6 top-full z-20 mt-1 rounded-xl border border-slate-200 bg-white p-4 shadow-lg">
            <form className="flex gap-2" onSubmit={event => { event.preventDefault(); setQuery(input.trim()); setReload(value => value+1); }}>
                <input aria-label="Search my tasks" placeholder="Search by task goal" value={input} maxLength={200}
                    onChange={event => setInput(event.target.value)} className="min-w-0 flex-1 rounded border border-slate-300 px-3 py-2" />
                <button type="submit" disabled={loading} className="rounded border border-slate-300 px-3 disabled:opacity-50">Search</button>
                <button type="button" disabled={loading} onClick={() => setReload(value => value+1)} className="rounded border border-slate-300 px-3 disabled:opacity-50">Refresh list</button>
            </form>
            {loading && <p role="status" className="mt-3 text-sm text-slate-500">Loading tasks…</p>}
            {error && <p role="alert" className="mt-3 text-sm text-red-700">{error}</p>}
            {!loading && !error && rows.length === 0 && <p className="mt-4 text-sm text-slate-500">No matching tasks found.</p>}
            <ul className="mt-3 max-h-72 overflow-auto divide-y divide-slate-100">
                {rows.map(row => <li key={row.taskId} className="flex items-center gap-3 py-3 text-sm">
                    <div className="min-w-0 flex-1"><p className="truncate font-medium text-slate-800" title={row.goal}>{row.goal}</p>
                        <p className="mt-1 text-xs text-slate-500">{labels[row.status] || 'Status updated'} · {new Date(row.updatedAt).toLocaleString()}</p></div>
                    <button type="button" aria-label={`Open task: ${row.goal}`} onClick={() => {
                        const params = new URLSearchParams(locationRef.current.search); params.set('task', row.taskId);
                        navigate({ pathname: locationRef.current.pathname, search: params.toString() }); setOpen(false);
                    }}
                        className="rounded border border-blue-300 px-3 py-1 text-blue-700">Open</button>
                </li>)}
            </ul>
            {cursor && <button type="button" onClick={more} disabled={loading} className="mt-3 text-sm text-blue-700 disabled:opacity-50">Load more</button>}
        </section>}
    </div>;
}
