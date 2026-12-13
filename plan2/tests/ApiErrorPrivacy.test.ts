import axios from 'axios';
import { api } from '../src/lib/api';
jest.mock('axios', () => ({ __esModule: true, default: { create: jest.fn(() => ({
    defaults: {}, post: jest.fn(), request: jest.fn(),
    interceptors: { request: { use: jest.fn() }, response: { use: jest.fn() } },
})) } }));
const onError = (api.interceptors.response.use as jest.Mock).mock.calls[0][1];
beforeEach(() => { localStorage.clear(); });
afterEach(() => jest.restoreAllMocks());

test.each([422, 403])('API %i errors retain their contract without logging sensitive messages', async status => {
    const log = jest.spyOn(console, 'debug').mockImplementation(() => {});
    const error = { message: 'private-business-message', config: { headers: { Authorization: 'private-caller-token' } },
        response: { status, data: { detail: status === 422 ? [{ input: 'private-search-goal' }] : 'private-member-name' } } };
    await expect(onError(error)).rejects.toBe(error);
    const recorded = JSON.stringify(log.mock.calls);
    expect(recorded).not.toMatch(/private-/);
    expect(recorded).toContain(String(status));
});

test('refresh failure clears credentials and logs no error object', async () => {
    localStorage.setItem('refreshToken', 'private-refresh-token'); localStorage.setItem('token', 'private-access-token');
    const log = jest.spyOn(console, 'warn').mockImplementation(() => {});
    jest.spyOn(console, 'debug').mockImplementation(() => {});
    const refreshClient = (axios.create as jest.Mock).mock.results[1].value;
    refreshClient.post.mockRejectedValue({ config: { data: { refresh_token: 'private-refresh-token' } } });
    const error = { message: 'unauthorized', config: {}, response: { status: 401, data: { detail: 'unauthorized' } } };
    await expect(onError(error)).rejects.toBe(error);
    expect(localStorage.getItem('token')).toBeNull();
    expect(JSON.stringify(log.mock.calls)).not.toMatch(/private-|refresh_token/);
});
