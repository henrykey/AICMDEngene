import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import ChatPanel from '../src/components/ChatPanel';
import PlannerExecutorPanel from '../src/components/PlannerExecutorPanel';
import { useTask } from '../src/contexts/TaskContext';
import { api } from '../src/lib/api';
jest.mock('react-markdown', () => ({ __esModule: true, default: ({ children }: any) => <span>{children}</span> }));
jest.mock('../src/components/MermaidBlock', () => ({ __esModule: true, default: () => null }));
jest.mock('../src/lib/api', () => ({ api: { post: jest.fn(), get: jest.fn() } }));
jest.mock('../src/contexts/TaskContext', () => ({ ...jest.requireActual('../src/contexts/TaskContext'), useTask: jest.fn() }));
jest.mock('../src/components/MCPSelector', () => ({ __esModule: true, default: () => <div data-testid="future-mcp-preference">MCP Server: pdf2md-enhanced</div> }));
jest.mock('../src/components/ExecutionResultRenderer', () => ({ __esModule: true, default: () => null }));
const post = api.post as jest.Mock;
const get = api.get as jest.Mock;
const task = { taskId: 'a'.repeat(32), taskRevision: 2, taskState: 'awaiting_confirmation',
    taskGoal: '在研发部建立成员', type: 'plan_ready', confidence: .9,
    plan: [{ step: 1, command: 'POST /v2/members', description: '创建成员', params: {} }] };
function context(response: any) {
    (useTask as jest.Mock).mockReturnValue({ currentPlanResponse: response,
        conversationHistory: [{ role: 'user', content: '补充邮箱' }], taskViewVersion: 0, isCurrentTaskView: () => true,
        setCurrentPlanResponse: jest.fn(), setConversationHistory: jest.fn() });
}
beforeEach(() => { jest.clearAllMocks(); context(task); });

test('execution submits only the confirmed task version and blocks repeated clicks', async () => {
    jest.useFakeTimers();
    let resolve: any;
    post.mockReturnValue(new Promise(done => { resolve = done; }));
    get.mockResolvedValue({ data: { execution_id: 'e', status: 'needs_review', steps: [],
        userSummary: { headline: '执行结果需要核对', summary: '请核对实际结果', statusLabel: 'needs_review', detailLines: [] } } });
    render(<PlannerExecutorPanel />);
    fireEvent.click(screen.getByText('Execute All', { exact: true }));
    expect(post).toHaveBeenCalledWith('/executions/', { taskId: task.taskId, taskRevision: 2, global_timeout: 60 });
    expect(screen.getByText('Executing...', { exact: true })).toBeDisabled();
    await act(async () => { resolve({ data: { execution_id: 'e', status: 'running' } }); });
    await act(async () => { jest.advanceTimersByTime(2000); });
    await screen.findByText('执行结果需要核对');
    const historySetter = (useTask as jest.Mock).mock.results[0].value.setConversationHistory;
    expect(historySetter).toHaveBeenCalledWith(expect.any(Function));
    expect(historySetter.mock.calls[0][0]([])[0].content).toContain('执行结果需要核对');
    expect(post).toHaveBeenCalledTimes(1);
    expect(jest.getTimerCount()).toBe(0);
    jest.useRealTimers();
});

test('an unbound repair or client-only plan cannot be executed', async () => {
    context({ ...task, taskId: undefined, taskRevision: undefined });
    render(<PlannerExecutorPanel />);
    await waitFor(() => expect(screen.getByText('Execute All', { exact: true })).toBeDisabled());
    expect(post).not.toHaveBeenCalled();
});


test('safe recovery keeps polling through a concurrent resume and displays budget', async () => {
    jest.useFakeTimers();
    post.mockResolvedValueOnce({ data: { execution_id: 'e', status: 'running' } })
        .mockRejectedValueOnce({ response: { status: 409 } });
    get.mockResolvedValueOnce({ data: { execution_id: 'e', status: 'running', can_resume: true,
        attempts: 1, max_attempts: 3, global_timeout: 45, repair_timeout_seconds: 120, steps: [] } }).mockResolvedValueOnce({ data: {
        execution_id: 'e', status: 'completed', can_resume: false, attempts: 2, max_attempts: 3, global_timeout: 45, repair_timeout_seconds: 120,
        steps: [], userSummary: { headline: '步骤已执行，目标待核验', summary: '尚需核验', statusLabel: 'awaiting_verification', detailLines: [] } } });
    render(<PlannerExecutorPanel />);
    await act(async () => { fireEvent.click(screen.getByText('Execute All', { exact: true })); });
    await act(async () => { jest.advanceTimersByTime(2000); });
    expect(post).toHaveBeenLastCalledWith('/executions/e/resume');
    expect(screen.getByText('Executing...', { exact: true })).toBeDisabled();
    await act(async () => { jest.advanceTimersByTime(2000); });
    await screen.findByText('步骤已执行，目标待核验');
    expect(screen.getByText(/执行尝试: 2\/3/)).toBeInTheDocument();
    expect(screen.getByText('每轮步骤时限: 45 秒')).toBeInTheDocument();
    expect(screen.getByText('自动改计划时限: 120 秒')).toBeInTheDocument();
    expect(jest.getTimerCount()).toBe(0);
    jest.useRealTimers();
});

test('unmounted execution ignores a late poll and never requests recovery', async () => {
    jest.useFakeTimers();
    post.mockResolvedValue({ data: { execution_id: 'e', status: 'running' } });
    let resolve: any;
    get.mockReturnValue(new Promise(done => { resolve = done; }));
    const view = render(<PlannerExecutorPanel />);
    await act(async () => { fireEvent.click(screen.getByText('Execute All', { exact: true })); });
    await act(async () => { jest.advanceTimersByTime(2000); });
    view.unmount();
    await act(async () => { resolve({ data: { execution_id: 'e', status: 'running', can_resume: true } }); });
    expect(post).toHaveBeenCalledTimes(1);
    expect(jest.getTimerCount()).toBe(0);
    jest.useRealTimers();
});


test('unknown outcome can be reconciled without submitting the create plan again', async () => {
    jest.useFakeTimers();
    post.mockResolvedValue({ data: { execution_id: 'e', status: 'running' } });
    get.mockResolvedValueOnce({ data: { execution_id: 'e', status: 'needs_review', can_reconcile: true,
        attempts: 1, steps: [], userSummary: { headline: '执行结果需要核对', summary: '等待核对', statusLabel: 'needs_review', detailLines: [] } } })
        .mockResolvedValueOnce({ data: { execution_id: 'e', status: 'completed', can_reconcile: false,
        attempts: 2, steps: [], userSummary: { headline: '结果已核验', summary: '已核对实际结果', statusLabel: 'completed', detailLines: [] } } });
    render(<PlannerExecutorPanel />);
    await act(async () => { fireEvent.click(screen.getByText('Execute All', { exact: true })); });
    await act(async () => { jest.advanceTimersByTime(2000); });
    await act(async () => { fireEvent.click(screen.getByText('核对实际结果并继续', { exact: true })); });
    expect(post).toHaveBeenLastCalledWith('/executions/e/reconcile');
    await act(async () => { jest.advanceTimersByTime(2000); });
    await screen.findByText('结果已核验');
    expect(post.mock.calls.filter(([url]) => url === '/executions/')).toHaveLength(1);
    expect(screen.queryByText('核对实际结果并继续')).not.toBeInTheDocument();
    expect(jest.getTimerCount()).toBe(0);
    jest.useRealTimers();
});


test('business repair uses the current persisted task and never automatically executes suggestions', async () => {
    jest.useFakeTimers();
    const setter = jest.fn();
    let response: any = task;
    (useTask as jest.Mock).mockImplementation(() => ({ currentPlanResponse: response,
        conversationHistory: [], taskViewVersion: 0, isCurrentTaskView: () => true, setCurrentPlanResponse: setter, setConversationHistory: jest.fn() }));
    post.mockResolvedValueOnce({ data: { execution_id: 'e', status: 'running' } })
        .mockResolvedValueOnce({ data: { ...task, taskRevision: 4, taskState: 'waiting_user',
            plan: undefined, question: '请选择具体部门' } });
    get.mockResolvedValue({ data: { execution_id: 'e', status: 'partial_failed', task_id: task.taskId,
        current_task_revision: 3, task_state: 'partial', repair_attempts: 0, max_repairs: 2, steps: [],
        repairHint: { recoverable: true, category: 'business_clarification', summary: '请补充部门资料' } } });
    const view = render(<PlannerExecutorPanel />);
    await act(async () => { fireEvent.click(screen.getByText('Execute All', { exact: true })); });
    await act(async () => { jest.advanceTimersByTime(2000); });
    expect(setter).toHaveBeenCalledWith(expect.any(Function));
    response = setter.mock.calls[setter.mock.calls.length - 1][0](task);
    expect(response).toMatchObject({ taskRevision: 3, taskState: 'partial' });
    view.rerender(<PlannerExecutorPanel />);
    fireEvent.change(screen.getByPlaceholderText('例如：使用研发部的王明，分配研发工程师角色。'),
        { target: { value: '使用深圳研发部' } });
    await act(async () => { fireEvent.click(screen.getByText('继续尝试', { exact: true })); });
    expect(post.mock.calls[1]).toEqual(['/tasks/', expect.objectContaining({ taskId: task.taskId,
        taskRevision: 3, goal: '使用深圳研发部', requestId: expect.stringMatching(/^[a-f0-9]{32}$/) })]);
    expect(setter).toHaveBeenLastCalledWith(expect.objectContaining({ taskState: 'waiting_user', question: '请选择具体部门' }));
    expect(post).toHaveBeenCalledTimes(2);
    expect(jest.getTimerCount()).toBe(0);
    jest.useRealTimers();
});


test('running cancellation uses the reserved task version and keeps polling until cancellation settles', async () => {
    jest.useFakeTimers();
    const actual = jest.requireActual('../src/contexts/TaskContext');
    (useTask as jest.Mock).mockImplementation(actual.useTask);
    const Seed = () => {
        const { setCurrentPlanResponse } = actual.useTask();
        React.useEffect(() => { setCurrentPlanResponse(task); }, []);
        return <PlannerExecutorPanel />;
    };
    let resolveCancel: any;
    post.mockResolvedValueOnce({ data: { execution_id: 'e', status: 'running',
        current_task_revision: 3, task_state: 'running' } })
        .mockImplementationOnce(() => new Promise(resolve => { resolveCancel = resolve; }));
    get.mockResolvedValue({ data: { execution_id: 'e', status: 'cancelled', task_id: task.taskId,
        current_task_revision: 4, task_state: 'cancelled', cancel_requested: true, steps: [],
        userSummary: { headline: '后续操作已取消', summary: '已完成操作保留', statusLabel: 'cancelled', detailLines: [] } } });
    render(<actual.TaskProvider><Seed /></actual.TaskProvider>);
    await act(async () => { fireEvent.click(screen.getByText('Execute All', { exact: true })); });
    fireEvent.click(screen.getByText('取消后续操作', { exact: true }));
    expect(post).toHaveBeenLastCalledWith(`/tasks/${task.taskId}/cancel`, { revision: 3 });
    expect(screen.getByText('正在登记取消…', { exact: true })).toBeDisabled();
    await act(async () => { resolveCancel({ data: { status: 'cancelling', revision: 4 } }); });
    expect(screen.getByText('取消已登记', { exact: true })).toBeDisabled();
    expect(jest.getTimerCount()).toBe(1);
    await act(async () => { jest.advanceTimersByTime(2000); });
    await screen.findByText('后续操作已取消', { exact: true });
    expect(screen.getByText('Execute All', { exact: true })).toBeDisabled();
    expect(jest.getTimerCount()).toBe(0);
    expect(post).toHaveBeenCalledTimes(2);
    jest.useRealTimers();
});


function renderLiveTask() {
    Element.prototype.scrollIntoView = jest.fn();
    const actual = jest.requireActual('../src/contexts/TaskContext');
    (useTask as jest.Mock).mockImplementation(actual.useTask);
    const Seed = () => {
        const { setCurrentPlanResponse } = actual.useTask();
        React.useEffect(() => { setCurrentPlanResponse(task); }, []);
        return <><ChatPanel /><PlannerExecutorPanel /></>;
    };
    return render(<actual.TaskProvider><Seed /></actual.TaskProvider>);
}

test('automatic read recovery follows a completed successor without client replaying the plan', async () => {
    jest.useFakeTimers();
    post.mockResolvedValue({ data: { execution_id: 'old', status: 'running', current_task_revision: 3, task_state: 'running' } });
    const next = { ...task, taskRevision: 5, taskState: 'awaiting_verification', executionId: 'new',
        assistantMessage: '已保留完成结果，已核对剩余资料。',
        plan: [...task.plan, { step: 2, command: 'GET /v2/members', description: '读取', params: {} }] };
    get.mockResolvedValueOnce({ data: { execution_id: 'old', status: 'partial_failed', steps: [], task_id: task.taskId,
        current_task_revision: 5, task_state: 'awaiting_verification', successor_execution_id: 'new', task_response: next } })
       .mockResolvedValue({ data: { execution_id: 'new', status: 'completed', steps: [], task_id: task.taskId,
        current_task_revision: 5, task_state: 'awaiting_verification',
        userSummary: { headline: '步骤已执行，目标待核验', summary: '完成结果保留', statusLabel: 'awaiting_verification', detailLines: [] } } });
    renderLiveTask();
    await act(async () => { fireEvent.click(screen.getByText('Execute All', { exact: true })); });
    await act(async () => { jest.advanceTimersByTime(2000); });
    expect(screen.getByText('Executing...', { exact: true })).toBeDisabled();
    await act(async () => { jest.advanceTimersByTime(2000); });
    expect(get).toHaveBeenLastCalledWith('/executions/new');
    expect(await screen.findByText('步骤已执行，目标待核验', { exact: true })).toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(1);
    expect(jest.getTimerCount()).toBe(0);
    jest.useRealTimers();
});

test('automatic business question enters the same conversation and reply keeps the server task', async () => {
    jest.useFakeTimers();
    post.mockResolvedValueOnce({ data: { execution_id: 'old', status: 'running', current_task_revision: 3, task_state: 'running' } })
        .mockResolvedValueOnce({ data: { ...task, taskRevision: 5, taskState: 'awaiting_confirmation', assistantMessage: '剩余方案待确认' } });
    get.mockResolvedValue({ data: { execution_id: 'old', status: 'partial_failed', steps: [], task_id: task.taskId,
        current_task_revision: 4, task_state: 'waiting_user', task_response: { ...task, type: 'clarification_needed',
        taskRevision: 4, taskState: 'waiting_user', executionId: 'old', plan: undefined, question: '请选择部门所在地' } } });
    renderLiveTask();
    await act(async () => { fireEvent.click(screen.getByText('Execute All', { exact: true })); });
    await act(async () => { jest.advanceTimersByTime(2000); });
    await screen.findByText('请选择部门所在地');
    expect(post).toHaveBeenCalledTimes(1);
    fireEvent.change(screen.getByPlaceholderText("Answer the AI's question..."), { target: { value: '深圳' } });
    await act(async () => { fireEvent.click(screen.getByText('Plan', { exact: true })); });
    expect(post).toHaveBeenLastCalledWith('/tasks/', expect.objectContaining({ taskId: task.taskId, taskRevision: 4, goal: '深圳' }));
    expect(screen.getByText('Execute All', { exact: true })).toBeEnabled();
    expect(jest.getTimerCount()).toBe(0);
    jest.useRealTimers();
});

test('expired automatic task recovery uses current revision and handles a concurrent claimant', async () => {
    jest.useFakeTimers();
    post.mockResolvedValueOnce({ data: { execution_id: 'old', status: 'running', current_task_revision: 3, task_state: 'running' } })
        .mockRejectedValueOnce({ response: { status: 409 } });
    get.mockResolvedValueOnce({ data: { execution_id: 'old', status: 'partial_failed', steps: [], task_id: task.taskId,
        current_task_revision: 3, task_state: 'recovering', can_continue_task: true } })
       .mockResolvedValue({ data: { execution_id: 'old', status: 'partial_failed', steps: [], task_id: task.taskId,
        current_task_revision: 4, task_state: 'waiting_user', task_response: { ...task, type: 'clarification_needed',
        taskRevision: 4, taskState: 'waiting_user', executionId: 'old', plan: undefined, question: '请补充目标部门' } } });
    renderLiveTask();
    await act(async () => { fireEvent.click(screen.getByText('Execute All', { exact: true })); });
    await act(async () => { jest.advanceTimersByTime(2000); });
    expect(post).toHaveBeenLastCalledWith(`/tasks/${task.taskId}/continue`, { revision: 3 });
    await act(async () => { jest.advanceTimersByTime(2000); });
    await screen.findByText('请补充目标部门');
    expect(post).toHaveBeenCalledTimes(2);
    expect(jest.getTimerCount()).toBe(0);
    jest.useRealTimers();
});


test('goal checklist shows proposal requirements without claiming actual completion', async () => {
    context({ ...task, goalReview: { covered: true, requirements: [{ requirement: '创建 Alice 并分配工程师角色', steps: [1] }],
        missing_requirements: [], unrequested_steps: [] } });
    render(<PlannerExecutorPanel />);
    await screen.findByText('方案拟完成的事项');
    expect(screen.getByText('创建 Alice 并分配工程师角色')).toBeInTheDocument();
    expect(screen.getByText('请确认这些事项符合你的要求；执行后的实际结果仍需另行核验。')).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
});


test('failed goal review displays missing work without an executable draft', async () => {
    context({ ...task, type: 'planning_failed', taskState: 'failed', plan: undefined,
        goalReview: { covered: false, requirements: [{ requirement: '创建成员并授权', steps: [] }],
            missing_requirements: ['分配工程师角色'], unrequested_steps: [] } });
    render(<PlannerExecutorPanel />);
    await screen.findByText('尚待补齐');
    expect(screen.getByText('分配工程师角色')).toBeInTheDocument();
    expect(screen.queryByText('Execute All', { exact: true })).not.toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
});


test('negative review blocks confirmation even if an inconsistent response includes a plan', async () => {
    context({ ...task, goalReview: { covered: false, requirements: [{ requirement: '创建并授权', steps: [1] }],
        missing_requirements: ['授权'], unrequested_steps: [1] } });
    render(<PlannerExecutorPanel />);
    await waitFor(() => expect(screen.getByText('Execute All', { exact: true })).toBeDisabled());
    expect(screen.getByText('方案包含未请求的操作，已停止确认。')).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
});


test.each([
    ['verified', '状态已核验'], ['query_completed', '查询已完成'], ['pending', '待核验'],
])('individual goal evidence shows %s distinctly', async (status, label) => {
    jest.useFakeTimers();
    post.mockResolvedValue({ data: { execution_id: 'goal-evidence', status: 'running' } });
    get.mockResolvedValue({ data: { execution_id: 'goal-evidence', status: 'completed', steps: [],
        verification: { goal: { status: status === 'pending' ? 'pending' : 'verified',
            requirements: [{ requirement: '成员及授权的实际要求', status }] } } } });
    render(<PlannerExecutorPanel />);
    fireEvent.click(screen.getByText('Execute All', { exact: true }));
    await act(async () => {});
    await act(async () => { jest.advanceTimersByTime(2000); });
    await screen.findByText('逐项结果');
    expect(screen.getByText('成员及授权的实际要求')).toBeInTheDocument();
    expect(screen.getByText(label, { exact: true })).toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(1);
    jest.useRealTimers();
});


test('an incomplete review with no approved result rows explains what is pending', async () => {
    jest.useFakeTimers();
    post.mockResolvedValue({ data: { execution_id: 'review-incomplete', status: 'running' } });
    get.mockResolvedValue({ data: { execution_id: 'review-incomplete', status: 'completed', steps: [],
        verification: { goal: { status: 'pending', requirements: [] } } } });
    render(<PlannerExecutorPanel />);
    fireEvent.click(screen.getByText('Execute All', { exact: true }));
    await act(async () => {});
    await act(async () => { jest.advanceTimersByTime(2000); });
    await screen.findByText('目标清单尚未完整通过复核，请先查看缺项。');
    expect(post).toHaveBeenCalledTimes(1);
    jest.useRealTimers();
});


test.each([
    ['completed', '查询已完成', '部门查询已完成'],
    ['failed', '当前身份无权查询', '请检查权限后重试'],
])('automatic single-read task polls its reserved execution and shows %s without resubmission', async (status, headline, summary) => {
    jest.useFakeTimers();
    const directRead = { ...task, taskRevision: 2, taskState: 'running', executionId: 'auto-read',
        taskGoal: '查询成员20的部门归属', assistantMessage: '正在执行只读查询，稍后可查看结果。',
        plan: [{ step: 1, command: 'MCP.membership.get_member_orgs', description: '查询部门', params: { member_id: '20' } }] };
    context(directRead);
    get.mockResolvedValueOnce({ data: { execution_id: 'auto-read', task_id: task.taskId,
        current_task_revision: 2, task_state: 'running', status: 'running', attempts: 1, steps: [] } })
        .mockResolvedValue({ data: { execution_id: 'auto-read', task_id: task.taskId,
            current_task_revision: 3, task_state: status, status, attempts: 1, steps: [],
            userSummary: { headline, summary, statusLabel: status, detailLines: [] } } });
    const view = render(<PlannerExecutorPanel />);
    expect(screen.getByText('Executing...', { exact: true })).toBeDisabled();
    expect(post).not.toHaveBeenCalled();
    await act(async () => { jest.advanceTimersByTime(2000); });
    expect(get).toHaveBeenCalledWith('/executions/auto-read');
    view.rerender(<PlannerExecutorPanel />);
    await act(async () => { jest.advanceTimersByTime(2000); });
    await screen.findByText(headline);
    expect(post).not.toHaveBeenCalled();
    expect(jest.getTimerCount()).toBe(0);
    const historySetter = (useTask as jest.Mock).mock.results[0].value.setConversationHistory;
    expect(historySetter).toHaveBeenCalledTimes(1);
    expect(historySetter.mock.calls[0][0]([])[0].content).toContain(summary);
    jest.useRealTimers();
});


test('failed start asks to refresh state without exposing raw transport errors', async () => {
    const technical = 'Traceback G51_PRIVATE_EXECUTION_DETAIL';
    post.mockRejectedValue({ message: technical, response: { status: 503, data: { error_message: technical } } });
    render(<PlannerExecutorPanel />);
    fireEvent.click(screen.getByText('Execute All', { exact: true }));
    await screen.findByText('暂时无法启动任务，请刷新状态后重试。');
    expect(screen.queryByText(technical)).not.toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(1);
});


test.each(['cmdengine', 'mcp'])('saved %s task never presents a different global MCP preference as its execution context', async mode => {
    context({ ...task, resolvedMode: mode, plan: [{ step: 1, description: 'Read members',
        command: mode === 'mcp' ? 'MCP.membership.list_members' : 'GET /v2/members', params: {} }] });
    render(<PlannerExecutorPanel />);
    await waitFor(() => expect(screen.getByText('Execute All', { exact: true })).toBeEnabled());
    expect(screen.queryByTestId('future-mcp-preference')).not.toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
});

test('unbound plan preview retains MCP preferences without allowing execution', async () => {
    context({ ...task, taskId: undefined, taskRevision: undefined });
    render(<PlannerExecutorPanel />);
    await waitFor(() => expect(screen.getByTestId('future-mcp-preference')).toBeInTheDocument());
    expect(screen.getByText('Execute All', { exact: true })).toBeDisabled();
    expect(post).not.toHaveBeenCalled();
});
