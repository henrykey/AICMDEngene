import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import ChatPanel from '../src/components/ChatPanel';
import { TaskProvider, useTask } from '../src/contexts/TaskContext';
import { api } from '../src/lib/api';
jest.mock('../src/lib/api', () => ({ api: { post: jest.fn() } }));
jest.mock('react-markdown', () => ({ __esModule: true, default: ({ children }: any) => <span>{children}</span> }));
jest.mock('../src/components/MermaidBlock', () => ({ __esModule: true, default: () => null }));
const post = api.post as jest.Mock;
const waiting = { type: 'clarification_needed', confidence: .8, taskId: 'a'.repeat(32),
    taskRevision: 1, taskState: 'waiting_user', question: '新成员的邮箱是什么？' };
beforeEach(() => {
    jest.clearAllMocks();
    Element.prototype.scrollIntoView = jest.fn();
    Object.defineProperty(global.crypto, 'randomUUID', { configurable: true,
        value: jest.fn(() => '12345678-1234-1234-1234-123456789abc') });
});
function send(text: string) {
    fireEvent.change(screen.getByRole('textbox'), { target: { value: text } });
    fireEvent.click(screen.getByText('Plan', { exact: true }));
}

test('clarification reply continues the same server task and version', async () => {
    post.mockResolvedValueOnce({ data: waiting }).mockResolvedValueOnce({ data: {
        ...waiting, type: 'plan_ready', question: undefined, taskRevision: 2,
        taskState: 'awaiting_confirmation', assistantMessage: '计划待确认' } });
    render(<TaskProvider><ChatPanel /></TaskProvider>);
    send('在研发部建立成员');
    await screen.findByText(waiting.question);
    send('邮箱是 test@example.invalid');
    await screen.findByText('计划待确认');
    const body = post.mock.calls[1][1];
    expect(body).toMatchObject({ goal: '邮箱是 test@example.invalid', taskId: waiting.taskId, taskRevision: 1 });
    expect(body.conversationHistory).toBeUndefined();
});

test('network retry keeps request identity and clear starts a new task', async () => {
    post.mockRejectedValueOnce(new Error('network unavailable')).mockResolvedValueOnce({ data: waiting })
        .mockResolvedValueOnce({ data: waiting });
    render(<TaskProvider><ChatPanel /></TaskProvider>);
    send('建立成员');
    await screen.findByText('暂时无法规划任务，请稍后重试。');
    const firstId = post.mock.calls[0][1].requestId;
    send('建立成员');
    await screen.findByText(waiting.question);
    expect(post.mock.calls[1][1].requestId).toBe(firstId);
    fireEvent.click(screen.getByText('Clear', { exact: true }));
    send('另一个任务');
    await waitFor(() => expect(post).toHaveBeenCalledTimes(3));
    expect(post.mock.calls[2][1].taskId).toBeUndefined();
});

test('inflight planning disables repeat submits and clearing', async () => {
    let resolve: any;
    post.mockReturnValue(new Promise(done => { resolve = done; }));
    render(<TaskProvider><ChatPanel /></TaskProvider>);
    send('建立成员');
    expect(screen.getByText('Planning...', { exact: true })).toBeDisabled();
    expect(screen.getByText('Clear', { exact: true })).toBeDisabled();
    resolve({ data: waiting });
    await screen.findByText(waiting.question);
    expect(post).toHaveBeenCalledTimes(1);
});


test('a business reply after partial execution stays with the original task', async () => {
    const Seed = () => {
        const { setCurrentPlanResponse } = useTask();
        React.useEffect(() => { setCurrentPlanResponse({ ...waiting, taskRevision: 3, taskState: 'partial' }); }, []);
        return <ChatPanel />;
    };
    post.mockResolvedValue({ data: { ...waiting, taskRevision: 4, question: '请确认部门负责人' } });
    render(<TaskProvider><Seed /></TaskProvider>);
    send('使用深圳研发部');
    await screen.findByText('请确认部门负责人');
    expect(post).toHaveBeenCalledWith('/tasks/', expect.objectContaining({
        taskId: waiting.taskId, taskRevision: 3, goal: '使用深圳研发部' }));
});


test.each([
    [503, '暂时无法规划任务，请稍后重试。'],
    [409, '任务状态已更新，请刷新后再继续。'],
    [422, '资料不完整或格式不正确，请补充后重试。'],
    [403, '当前身份无法执行此操作，请检查登录身份和权限。'],
    [undefined, '暂时无法规划任务，请稍后重试。'],
])('planning failure %s explains next action without showing provider internals', async (status, expected) => {
    const technical = 'Traceback JSONPath $.steps[0] G51_PRIVATE_PROVIDER_DETAIL';
    post.mockRejectedValue({ message: technical, response: status ? { status, data: { detail: technical } } : undefined });
    render(<TaskProvider><ChatPanel /></TaskProvider>);
    send('建立模拟成员');
    await screen.findByText(expected as string);
    expect(screen.queryByText(technical)).not.toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(1);
});


test('planning failure restores an editable draft for safe retry', async () => {
    post.mockRejectedValueOnce({ response: { status: 422 } }).mockResolvedValueOnce({ data: waiting });
    render(<TaskProvider><ChatPanel /></TaskProvider>);
    send('建立模拟成员，邮箱待补充');
    await screen.findByText('资料不完整或格式不正确，请补充后重试。');
    expect(screen.getByRole('textbox')).toHaveValue('建立模拟成员，邮箱待补充');
    const firstId = post.mock.calls[0][1].requestId;
    fireEvent.click(screen.getByText('Plan', { exact: true }));
    await screen.findByText(waiting.question);
    expect(post.mock.calls[1][1].requestId).toBe(firstId);
    expect(screen.getAllByText('建立模拟成员，邮箱待补充')).toHaveLength(1);
});

test('copy preserves the original template and multiline reply continues the same task', async () => {
    const question = '请补齐邮箱。\n林峰 邮箱：____ 用户名：linfeng\n何青 邮箱：____ 用户名：heqing';
    const writeText = jest.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    post.mockResolvedValueOnce({ data: { ...waiting, question } })
        .mockResolvedValueOnce({ data: { ...waiting, taskRevision: 2, question: '收到' } });
    render(<TaskProvider><ChatPanel /></TaskProvider>);
    send('建立编制');
    fireEvent.click(await screen.findByRole('button', { name: '复制文本' }));
    expect(writeText).toHaveBeenCalledWith(question);
    await screen.findByText('已复制');
    const reply = question.replace('____', 'b@example.invalid').replace('____', 'a@example.invalid');
    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: reply } });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(post).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByText('Plan'));
    await screen.findByText('收到');
    expect(post.mock.calls[1][1]).toMatchObject({ goal: reply, taskId: waiting.taskId, taskRevision: 1 });
});
