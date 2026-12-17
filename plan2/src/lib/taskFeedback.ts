// Show only known public error codes. Never display raw upstream details.
const modelErrors: Record<string, string> = {
    LLM_NOT_CONFIGURED: 'No LLM is configured for the Membership Assistant in this tenant. Ask your administrator to configure an enabled model.',
    LLM_CONFIG_INVALID: 'The Membership Assistant model configuration is incomplete or invalid. Ask your administrator to check it.',
    LLM_CONFIG_TIMEOUT: 'The request timed out while loading the model configuration. Please try again.',
    LLM_CONFIG_UNREACHABLE: 'Cannot reach the model configuration service. Check the service connection.',
    LLM_CONFIG_UNAVAILABLE: 'The model configuration service could not load the settings. Please check the service.',
    LLM_UNREACHABLE: 'Cannot reach the model service. Check the service connection.',
    LLM_TIMEOUT: 'The model request timed out. Please try again.',
    LLM_PROVIDER_FAILURE: 'The model provider failed to complete the request. Check the provider status.',
    LLM_PROVIDER_PERMANENT: 'The model provider rejected the request. Ask your administrator to check the model settings.',
    LLM_OUTPUT_NOT_JSON: 'The model returned invalid JSON. Please retry planning.',
    LLM_SCHEMA_VALIDATION_FAILED: 'The model response did not match the required format. Please retry planning.',
    STRUCTURED_LLM_INPUT_TOO_LARGE: 'The request exceeds the model input limit. Shorten the request.',
    LLM_OUTPUT_TOO_LARGE: 'The response exceeds the model output limit. Split the task into smaller parts.',
    LLM_ACCESS_DENIED: 'You do not have permission to use the Membership Assistant model. Ask your administrator for access.',
    LLM_RATE_LIMITED: 'The model request limit was reached. Please try again later.',
};

export function taskActionError(error: unknown, fallback: string): string {
    const failure = error as { code?: string; response?: { status?: number; data?: { detail?: { code?: unknown } } } } | null;
    const status = failure?.response?.status;
    if (status === 401) return 'Your session expired. Please sign in again.';
    const code = failure?.response?.data?.detail?.code;
    if (typeof code === 'string' && Object.prototype.hasOwnProperty.call(modelErrors, code)) {
        return modelErrors[code];
    }
    switch (status) {
        case 403: return 'You do not have permission to perform this action. Check your account and permissions.';
        case 404: return 'The requested item was not found or is unavailable to your account.';
        case 409: return 'The task has changed. Refresh its status before continuing.';
        case 422: return 'Some information is missing or invalid. Check your input and try again.';
        case 429: return 'Too many requests. Please try again later.';
        case 504: return 'The service timed out. Check the task status before retrying.';
    }
    if (failure?.code === 'ECONNABORTED' || failure?.code === 'ETIMEDOUT') {
        return 'The request timed out. Check the task status before retrying.';
    }
    if (failure?.code === 'ERR_NETWORK') return 'Cannot reach the task service. Check your connection.';
    return fallback;
}
