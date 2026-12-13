"""Shared Membership tool payload and safe failure contracts."""
import httpx
from src.mcp.result import ToolResult
from src.services.membership_directory import DirectoryIncomplete


def member_create_payload(username, email, password=None, is_virtual=False, agent_type=None,
                          owner_member_id=None, full_name=None, nickname=None, phone=None):
    if any(not isinstance(value, str) or not value.strip() for value in (username, email)):
        raise ValueError('创建成员需要用户名和邮箱。')
    if not isinstance(is_virtual, bool):
        raise ValueError('Member type must be specified as a boolean')
    if is_virtual:
        if not isinstance(agent_type, str) or not agent_type.strip() or isinstance(owner_member_id, bool) or not str(owner_member_id).isdigit() or int(owner_member_id) <= 0:
            raise ValueError('虚拟成员需要代理类型及所属成员，补充后才能创建。')
    elif agent_type or owner_member_id:
        raise ValueError('代理类型和所属成员只适用于虚拟成员。')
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
        content = '名单未完整读取，暂不能唯一确定目标，请稍后重试。'
    elif isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        failure = {'kind': 'http', 'status': status, 'dispatched': dispatched}
        content = ('当前身份无法完成此操作，请检查权限或重新登录。' if status in (401, 403) else
                   '成员或关联已存在，请确认目标资料及是否复用。' if status == 409 else
                   '操作所需资料无效或不完整，请核对成员、部门和角色。' if status < 500 else
                   'Membership 服务暂时无法完成此操作。')
    elif isinstance(error, (httpx.TransportError, TimeoutError)):
        failure = {'kind': 'transport', 'dispatched': dispatched}
        content = '与 Membership 通信中断，执行结果需要核对。'
    elif isinstance(error, ValueError) and not dispatched:
        failure = {'kind': 'validation', 'dispatched': False}
        content = str(error)
    else:
        failure = {'kind': 'unknown', 'dispatched': dispatched}
        content = 'Membership 操作未完成，请检查当前任务资料。'
    return ToolResult.error(content=content, error_code=code, data={'failure': failure})


class MembershipToolFailure(ValueError):
    def __init__(self, result):
        super().__init__(result.content or 'Membership operation failed')
        self.failure = (result.data or {}).get('failure', {})
        self.code = result.error_code
        status = self.failure.get('status')
        self.transient = self.failure.get('kind') == 'transport' or (
            self.failure.get('kind') == 'http' and isinstance(status, int) and (status >= 500 or status == 429))
