/** User-facing task failures;provider and transport details stay out of the conversation. */
export function taskActionError(error: unknown, fallback: string): string {
    const status = (error as { response?: { status?: number } } | null)?.response?.status;
    switch (status) {
        case 401: return '登录已失效，请重新登录后继续。';
        case 403: return '当前身份无法执行此操作，请检查登录身份和权限。';
        case 404: return '目标不存在或当前身份无法访问，请刷新后确认。';
        case 409: return '任务状态已更新，请刷新后再继续。';
        case 422: return '资料不完整或格式不正确，请补充后重试。';
        case 429: return '请求较多，请稍后重试。';
        default: return fallback;
    }
}
