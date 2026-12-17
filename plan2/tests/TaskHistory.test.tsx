import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { TaskProvider, SavedTask } from '../src/contexts/TaskContext';
import TaskHistory from '../src/components/TaskHistory';
import ChatPanel from '../src/components/ChatPanel';
import PlannerExecutorPanel from '../src/components/PlannerExecutorPanel';
import { api } from '../src/lib/api';
jest.mock('../src/lib/api', () => ({ api: { post: jest.fn(), get: jest.fn() } }));
jest.mock('react-markdown', () => ({ __esModule: true, default: ({ children }: any) => <span>{children}</span> }));
jest.mock('../src/components/MermaidBlock', () => ({ __esModule: true, default: () => null }));
jest.mock('../src/components/MCPSelector', () => ({ __esModule: true, default: () => null }));
jest.mock('../src/components/ExecutionResultRenderer', () => ({ __esModule: true, default: () => null }));
const post = api.post as jest.Mock, get = api.get as jest.Mock;
const A = 'a'.repeat(32), B = 'b'.repeat(32);
function saved(id = A, state = 'awaiting_confirmation'): SavedTask {
    return { taskId: id, goal: id === A ? '研发部建立成员' : '市场部建立成员', status: state, revision: 3,
        history: [{ role: 'system', content: 'internal-system-history' }, { role: 'user', content: id === A ? '研发部建立成员' : '市场部建立成员' }],
        canContinue: false, context: { planning_mode: 'mcp', command_set_names: ['membership'] },
        planResponse: { taskId: id, taskRevision: 3, taskState: state, taskGoal: id === A ? '研发部建立成员' : '市场部建立成员',
            type: state === 'waiting_user' ? 'clarification_needed' : 'plan_ready', confidence: 1,
            question: state === 'waiting_user' ? '成员邮箱是什么？' : undefined,
            plan: state === 'waiting_user' ? undefined : [{ step: 1, command: 'POST /v2/members', description: '创建成员', params: {} }] } };
}
function row(id = A) { return { taskId: id, goal: id === A ? '研发部建立成员' : '市场部建立成员', status: 'awaiting_confirmation', updatedAt: '2026-12-11T00:00:00Z' }; }
const Location = () => <output data-testid="location">{useLocation().search}</output>;
function app(url = '/') { return render(<MemoryRouter initialEntries={[url]}><TaskProvider><TaskHistory /><ChatPanel /><PlannerExecutorPanel /><Location /></TaskProvider></MemoryRouter>); }
beforeEach(() => { jest.clearAllMocks(); Element.prototype.scrollIntoView = jest.fn(); localStorage.clear(); });
afterEach(() => jest.useRealTimers());

test('opening an owned saved plan restores the view and URL without executing it', async () => {
    post.mockResolvedValue({ data: { items: [row()], nextCursor: null } });
    get.mockResolvedValue({ data: saved() });
    app(); fireEvent.click(screen.getByText('My tasks', { exact: true }));
    fireEvent.click(await screen.findByRole('button', { name: 'Open task: 研发部建立成员' }));
    await waitFor(() => expect(screen.getByText('Execute All', { exact: true })).toBeEnabled());
    expect(screen.getByTestId('location').textContent).toContain(`task=${A}`);
    expect(screen.queryByText('internal-system-history')).not.toBeInTheDocument();
    expect(post.mock.calls).toEqual([['/tasks/search', { query: '', limit: 20 }]]);
    expect(get).toHaveBeenCalledWith(`/tasks/${A}`);
    expect(localStorage.length).toBe(0);
});

test('a bookmark restores a business question and reply continues the original task', async () => {
    const task = saved(A, 'waiting_user');
    get.mockResolvedValue({ data: task });
    post.mockResolvedValue({ data: { ...saved().planResponse, taskRevision: 4, assistantMessage: '已生成剩余方案' } });
    app(`/?task=${A}`);
    await screen.findByText('成员邮箱是什么？');
    expect(post).not.toHaveBeenCalled();
    fireEvent.change(screen.getByPlaceholderText("Answer the AI's question..."), { target: { value: 'test@example.invalid' } });
    fireEvent.click(screen.getByText('Plan', { exact: true }));
    await screen.findByText('已生成剩余方案');
    expect(post).toHaveBeenCalledWith('/tasks/', expect.objectContaining({ taskId: A, taskRevision: 3, goal: 'test@example.invalid' }));
});

test('literal search and load more use request bodies and deduplicate rows', async () => {
    post.mockResolvedValueOnce({ data: { items: [row()], nextCursor: 'next' } })
        .mockResolvedValueOnce({ data: { items: [row(), row(B)], nextCursor: null } })
        .mockResolvedValueOnce({ data: { items: [], nextCursor: null } });
    app(); fireEvent.click(screen.getByText('My tasks', { exact: true }));
    fireEvent.click(await screen.findByText('Load more'));
    await screen.findByRole('button', { name: 'Open task: 市场部建立成员' });
    expect(screen.getAllByRole('button', { name: /^Open task: / })).toHaveLength(2);
    fireEvent.change(screen.getByLabelText('Search my tasks'), { target: { value: '.*' } });
    fireEvent.click(screen.getByText('Search', { exact: true }));
    await screen.findByText('No matching tasks found.');
    expect(post).toHaveBeenLastCalledWith('/tasks/search', { query: '.*', limit: 20 });
    expect(screen.getByTestId('location').textContent).not.toContain('.*');
});

test('new task invalidates a pending bookmark load', async () => {
    let resolve: any; get.mockReturnValue(new Promise(done => { resolve = done; }));
    app(`/?task=${A}`); await screen.findByText('Loading task…');
    fireEvent.click(screen.getByText('New task', { exact: true }));
    await act(async () => { resolve({ data: saved() }); });
    expect(screen.queryByText('Execute All', { exact: true })).not.toBeInTheDocument();
    expect(screen.queryByText('研发部建立成员', { exact: true })).not.toBeInTheDocument();
    expect(screen.getByTestId('location').textContent).toBe('');
    expect(post).not.toHaveBeenCalled();
});

test('late planning reply cannot replace a subsequently restored task', async () => {
    let resolvePlan: any;
    post.mockImplementation((path: string) => path === '/tasks/' ? new Promise(done => { resolvePlan = done; }) :
        Promise.resolve({ data: { items: [row(B)], nextCursor: null } }));
    get.mockResolvedValue({ data: saved(B, 'waiting_user') });
    app(); fireEvent.change(screen.getByPlaceholderText('Describe your task...'), { target: { value: '建立旧成员' } });
    fireEvent.click(screen.getByText('Plan', { exact: true }));
    fireEvent.click(screen.getByText('My tasks', { exact: true }));
    fireEvent.click(await screen.findByRole('button', { name: 'Open task: 市场部建立成员' }));
    await screen.findByText('成员邮箱是什么？');
    await act(async () => { resolvePlan({ data: { ...saved().planResponse, assistantMessage: 'old-response-must-not-appear' } }); });
    expect(screen.queryByText('old-response-must-not-appear')).not.toBeInTheDocument();
    expect(screen.getByTestId('location').textContent).toContain(`task=${B}`);
});

test('inaccessible bookmark shows a safe error and clears the active view', async () => {
    get.mockRejectedValue({ response: { status: 404 } });
    app(`/?task=${A}`); await screen.findByText('Task not found or access denied.');
    expect(screen.queryByText('Execute All', { exact: true })).not.toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText('Describe your task...'), { target: { value: '继续' } });
    expect(screen.getByText('Plan', { exact: true })).toBeDisabled();
    fireEvent.click(screen.getByText('New task', { exact: true }));
    expect(screen.queryByText('Task not found or access denied.')).not.toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
});

test('interrupted planning is explicitly recovered with its current version', async () => {
    const initial = saved(); initial.status = 'planning'; initial.canContinue = true;
    initial.planResponse = { ...initial.planResponse, type: 'task_state', taskState: 'planning', plan: undefined };
    const recovered = saved(); recovered.status = 'failed'; recovered.revision = 4;
    recovered.planResponse = { ...recovered.planResponse, taskState: 'failed', taskRevision: 4, type: 'planning_failed', plan: undefined,
        assistantMessage: '上次规划中断，请补充资料或重试。' };
    get.mockResolvedValueOnce({ data: initial }).mockResolvedValueOnce({ data: recovered });
    post.mockResolvedValue({ data: {} });
    app(`/?task=${A}`); fireEvent.click(await screen.findByText('Resume task', { exact: true }));
    await screen.findByText('上次规划中断，请补充资料或重试。');
    expect(post).toHaveBeenCalledWith(`/tasks/${A}/continue`, { revision: 3 });
    expect(screen.queryByText('Resume task', { exact: true })).not.toBeInTheDocument();
});


test('list error can be retried and an obsolete list response is ignored', async () => {
    let resolveOld: any;
    post.mockRejectedValueOnce(new Error('offline'))
        .mockImplementationOnce(() => new Promise(done => { resolveOld = done; }))
        .mockResolvedValueOnce({ data: { items: [row(B)], nextCursor: null } });
    app(); fireEvent.click(screen.getByText('My tasks', { exact: true }));
    await screen.findByText('Unable to load your tasks. Please try again.');
    fireEvent.click(screen.getByText('Refresh list', { exact: true }));
    expect(screen.getByText('Search', { exact: true })).toBeDisabled();
    fireEvent.click(screen.getByText('My tasks', { exact: true }));
    fireEvent.click(screen.getByText('My tasks', { exact: true }));
    await screen.findByRole('button', { name: 'Open task: 市场部建立成员' });
    await act(async () => { resolveOld({ data: { items: [row()], nextCursor: null } }); });
    expect(screen.queryByRole('button', { name: 'Open task: 研发部建立成员' })).not.toBeInTheDocument();
});

test('completed task loads execution results and never starts another execution', async () => {
    jest.useFakeTimers();
    const task = saved(A, 'completed'); task.execution_id = 'finished'; task.planResponse.executionId = 'finished';
    get.mockImplementation((path: string) => Promise.resolve({ data: path.startsWith('/tasks/') ? task : {
        execution_id: 'finished', status: 'completed', steps: [], task_id: A, task_state: 'completed', current_task_revision: 3,
        userSummary: { headline: '结果已核验', summary: '已创建成员，完成结果保留', statusLabel: 'completed', detailLines: [] } } }));
    app(`/?task=${A}`); await act(async () => {});
    await act(async () => { jest.advanceTimersByTime(2000); });
    expect((await screen.findAllByText('结果已核验', { exact: true })).length).toBeGreaterThan(0);
    expect(screen.getByText('Execute All', { exact: true })).toBeDisabled();
    expect(post).not.toHaveBeenCalled();
    expect(jest.getTimerCount()).toBe(0);
});

test('a late poll from another task cannot request recovery or replace the new view', async () => {
    jest.useFakeTimers();
    let resolvePoll: any;
    const first = saved(A, 'running'); first.execution_id = 'old'; first.planResponse.executionId = 'old';
    get.mockImplementation((path: string) => path === `/tasks/${A}` ? Promise.resolve({ data: first }) :
        path === `/tasks/${B}` ? Promise.resolve({ data: saved(B, 'waiting_user') }) :
        new Promise(done => { resolvePoll = done; }));
    post.mockResolvedValue({ data: { items: [row(B)], nextCursor: null } });
    app(`/?task=${A}`); await act(async () => {});
    await act(async () => { jest.advanceTimersByTime(2000); });
    fireEvent.click(screen.getByText('My tasks', { exact: true }));
    fireEvent.click(await screen.findByRole('button', { name: 'Open task: 市场部建立成员' }));
    await screen.findByText('成员邮箱是什么？');
    await act(async () => { resolvePoll({ data: { execution_id: 'old', status: 'running', steps: [], can_resume: true } }); });
    expect(post.mock.calls.every(([path]) => path === '/tasks/search')).toBe(true);
    expect(screen.getByTestId('location').textContent).toContain(`task=${B}`);
    expect(jest.getTimerCount()).toBe(0);
});


test('read-only reverification submits the owned task version and never confirms execution', async () => {
    const initial = saved(A, 'awaiting_verification'); initial.execution_id = 'finished'; initial.planResponse.executionId = 'finished';
    const finished = saved(A, 'completed'); finished.planResponse.executionId = 'finished';
    get.mockImplementation((path: string) => Promise.resolve({ data: path.startsWith('/tasks/') ? (post.mock.calls.length ? finished : initial) : {
        execution_id: 'finished', status: 'completed', steps: [], task_id: A, task_state: 'completed', current_task_revision: 3 } }));
    post.mockResolvedValue({ data: {} });
    app(`/?task=${A}`);
    fireEvent.click(await screen.findByText('Verify results', { exact: true }));
    await waitFor(() => expect(post).toHaveBeenCalledWith(`/tasks/${A}/verify`, { revision: 3 }));
    expect(post.mock.calls.every(call => call[0] !== '/executions/')).toBe(true);
});
