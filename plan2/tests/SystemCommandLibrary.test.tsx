import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import SystemCommandLibrary from '../src/pages/SystemCommandLibrary';
import { api } from '../src/lib/api';
jest.mock('../src/lib/api', () => ({ api: { get: jest.fn(), post: jest.fn(), put: jest.fn() } }));
const get = api.get as jest.Mock;
const post = api.post as jest.Mock;
const put = api.put as jest.Mock;
const state = { tenant_id: 0, revision: 0, command_count: 0, sync_status: 'not_imported' };
const preview = { revision: 0, source_hash: 'a'.repeat(64), command_count: 2, diff: { added: ['GET /members'], updated: [], removed: [], unchanged: [] } };

beforeEach(() => { jest.clearAllMocks(); get.mockResolvedValue({ data: state }); });

test('empty state and stale preview require a new confirmation', async () => {
    post.mockResolvedValue({ data: preview });
    render(<SystemCommandLibrary />);
    await screen.findByText('尚未导入 OpenAPI。');
    expect(screen.getByText('重试 DocIntel 同步')).toBeDisabled();
    fireEvent.change(screen.getByLabelText('OpenAPI 内容'), { target: { value: 'openapi: 3.0.0' } });
    fireEvent.click(screen.getByText('预览变更'));
    await screen.findByText('确认发布并同步');
    expect(post).toHaveBeenCalledWith('/command-sets/system/openapi/preview', { document: 'openapi: 3.0.0' });
    fireEvent.change(screen.getByLabelText('OpenAPI 内容'), { target: { value: 'changed' } });
    expect(screen.queryByText('确认发布并同步')).not.toBeInTheDocument();
});

test('publish failure in DocIntel exposes retry without importing again', async () => {
    post.mockImplementation((url: string) => {
        if (url.endsWith('/preview')) return Promise.resolve({ data: preview });
        if (url.endsWith('/apply')) return Promise.resolve({ data: { ...state, revision: 1, command_count: 2, sync_status: 'pending' } });
        return Promise.reject({ response: { status: 502, data: { detail: '同步失败，可重试' } } });
    });
    get.mockResolvedValue({ data: { ...state, revision: 1, command_count: 2, sync_status: 'failed' } });
    render(<SystemCommandLibrary />);
    await screen.findByLabelText('OpenAPI 内容');
    fireEvent.change(screen.getByLabelText('OpenAPI 内容'), { target: { value: 'yaml' } });
    fireEvent.click(screen.getByText('预览变更'));
    fireEvent.click(await screen.findByText('确认发布并同步'));
    await screen.findByText('同步失败，可重试');
    post.mockResolvedValue({ data: { ...state, revision: 1, sync_status: 'synced' } });
    fireEvent.click(screen.getByText('重试 DocIntel 同步'));
    await screen.findByText('系统命令库已同步至 DocIntel。');
    expect(post.mock.calls.filter(([url]) => url.endsWith('/apply'))).toHaveLength(1);
});

test('unauthorized users cannot edit the library', async () => {
    get.mockRejectedValue({ response: { status: 403, data: { detail: 'Platform root access required' } } });
    render(<SystemCommandLibrary />);
    await screen.findByRole('alert');
    expect(screen.queryByLabelText('OpenAPI 内容')).not.toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
});

test('while preview is loading repeated actions are disabled', async () => {
    let resolve: any;
    post.mockReturnValue(new Promise(done => { resolve = done; }));
    render(<SystemCommandLibrary />);
    fireEvent.change(await screen.findByLabelText('OpenAPI 内容'), { target: { value: 'yaml' } });
    fireEvent.click(screen.getByText('预览变更'));
    expect(screen.getByText('预览变更')).toBeDisabled();
    resolve({ data: preview });
    await waitFor(() => expect(screen.getByText('预览变更')).not.toBeDisabled());
});


test('root can disable shared use without reimporting or deleting commands', async () => {
    get.mockImplementation((url: string) => Promise.resolve({ data: url.endsWith('/publication')
        ? { status: 'READY', enabled: true }
        : { ...state, revision: 1, command_count: 2, sync_status: 'synced' } }));
    put.mockResolvedValue({ data: { status: 'READY', enabled: false } });
    render(<SystemCommandLibrary />);
    fireEvent.click(await screen.findByText('停用系统命令能力'));
    await screen.findByText('启用系统命令能力');
    expect(put).toHaveBeenCalledWith('/command-sets/system/enabled', { enabled: false });
    expect(post).not.toHaveBeenCalled();
});
