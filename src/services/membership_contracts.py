"""Shared Membership tool payload and safe failure contracts."""
import httpx
from src.services.task_language import task_text
from src.mcp.result import ToolResult
from src.services.membership_directory import DirectoryIncomplete


def member_create_payload(username, email, password=None, is_virtual=False, agent_type=None,
                          owner_member_id=None, full_name=None, nickname=None, phone=None):
    if any(not isinstance(value, str) or not value.strip() for value in (username, email)):
        raise ValueError(task_text('member_identity'))
    if not isinstance(is_virtual, bool):
        raise ValueError('Member type must be specified as a boolean')
    if is_virtual:
        if not isinstance(agent_type, str) or not agent_type.strip() or isinstance(owner_member_id, bool) or not str(owner_member_id).isdigit() or int(owner_member_id) <= 0:
            raise ValueError(task_text('virtual_identity'))
    elif agent_type or owner_member_id:
        raise ValueError(task_text('human_identity'))
    body = {'username': username, 'email': email, 'isVirtual': is_virtual}
    for key, value in (('password', password), ('fullName', full_name), ('nickname', nickname), ('phone', phone)):
        if value is not None:
            body[key] = value
    if is_virtual:
        body.update(agentType=agent_type, ownerMemberId=int(owner_member_id))
    return body


def membership_failure(error, code, dispatched=True):
    if isinstance(error, DirectoryIncomplete):
        failure = {'kind': 'incomplete_directory', 'dispatched': False}
        content = task_text('directory_incomplete')
    elif isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        failure = {'kind': 'http', 'status': status, 'dispatched': dispatched}
        content = (task_text('auth_failure') if status in (401, 403) else
                   task_text('existing') if status == 409 else
                   task_text('invalid') if status < 500 else
                   task_text('unavailable'))
    elif isinstance(error, (httpx.TransportError, TimeoutError)):
        failure = {'kind': 'transport', 'dispatched': dispatched}
        content = task_text('transport')
    elif isinstance(error, ValueError) and not dispatched:
        failure = {'kind': 'validation', 'dispatched': False}
        content = str(error)
    else:
        failure = {'kind': 'unknown', 'dispatched': dispatched}
        content = task_text('unknown')
    return ToolResult.error(content=content, error_code=code, data={'failure': failure})


class MembershipToolFailure(ValueError):
    def __init__(self, result):
        super().__init__(result.content or 'Membership operation failed')
        self.failure = (result.data or {}).get('failure', {})
        self.code = result.error_code
        status = self.failure.get('status')
        self.transient = self.failure.get('kind') == 'transport' or (
            self.failure.get('kind') == 'http' and isinstance(status, int) and (status >= 500 or status == 429))
