"""Task-owned response language. Domain values and command contracts stay untouched."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

reply_language = ContextVar("reply_language", default=None)


def detect_language(text: str) -> str:
    """Detect if text is primarily Chinese or English.

    Returns 'zh' if Chinese characters dominate, 'en' otherwise.
    """
    if not text:
        return 'en'
    chinese_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    # Consider it Chinese if more than 30% are Chinese characters
    return 'zh' if chinese_chars > len(text) * 0.3 else 'en'


def response_language(goal):
    """Nested planning can receive a follow-up as its input. Keep the original task language."""
    return reply_language.get() or detect_language(goal)


@contextmanager
def task_language(goal):
    token = reply_language.set(response_language(goal))
    try:
        yield
    finally:
        reply_language.reset(token)


def in_task_language(method):
    @wraps(method)
    async def scoped(self, request, *args, **kwargs):
        with task_language(request.goal):
            return await method(self, request, *args, **kwargs)
    return scoped


def task_text(key, language=None, **fields):
    english, chinese = MESSAGES[key]
    return (chinese if (language or reply_language.get()) == "zh" else english).format(**fields)


MESSAGES = {
    'duplicate_permission': ('repeat a change to the same grant', '对同一授权重复写入'),
    'unclear_permission': ('may revoke the same grant', '无法确认两种撤销方式针对不同授权'),
    'check_permission': ('Steps {first} and {second} {reason}. Check the grant targets.', '步骤 {first} 和 {second} {reason}，请核对授权目标。'),
    'verify_grant': ('Verify the role’s access to the resource', '核对角色对该资源的授权记录'),
    'verify_resource': ('Check the resource by system code', '按系统代码核对资源'),
    'user_role': ('Find the active User role in this tenant and stop unless exactly one matches', '核对本租户已有且启用的普通 User，非唯一匹配即停'),
    'create_member': ('Create a human member without a password or invitation. Stop without retrying if the outcome is unclear.', '创建普通人类成员，不设密码、不邀请，响应不明即停且不重试'),
    'grant_user': ('Assign the User role', '授予普通 User'),
    'activate': ('Activate the member', '激活成员'),
    'assign_role': ('Assign the existing role ', '分配已有角色 '),
    'verify_profile': ('Verify the name, username, email, human account type and active status', '核对姓名、用户名、邮箱、非虚拟和 active'),
    'ambiguous_name': ('Several entries have the same name. Please identify each one.', '有同名对象，请分别提供唯一标识。'),
    'list_member': ('List members', '查询成员'),
    'list_resource': ('List resources', '查询资源'),
    'list_permission': ('List permissions', '查询权限'),
    'list_org': ('List organizations', '查询组织'),
    'list_role': ('List roles', '查询角色'),
    'username': ('username', '用户名'),
    'email': ('email', '邮箱'),
    'primary': ('primary', '主要'),
    'secondary': ('secondary', '附加'),
    'check_identity': ('Check for a duplicate {field}. Continue only if the search succeeds and finds no match.', '按{field}查重，仅空结果继续，重复或无权限即停'),
    'affiliation': ('Add a {relation} affiliation', '添加{relation}归属'),
    'check_affiliation': ('Verify the active {relation} affiliation with organization {org}', '核对组织{org}的有效{relation}归属'),
    'need_information': ('I need a little more information', '需要你补充一点信息'),
    'continue_read': ('I’ll continue once you provide the missing details.', '补充参数后我会继续直接执行。'),
    'read_debug': ('Debug details include the tool selection and parameters.', '调试详情中会保留工具选择和参数提取信息。'),
    'run_read': ('Run the read-only query', '执行只读查询'),
    'reading': ('The read-only query is running. Results will be available shortly.', '正在执行只读查询，稍后可查看结果。'),
    'reading_saved': ('The read-only query plan has been saved.', '已保存只读查询方案。'),
    'reading_title': ('Running query', '正在查询'),
    'repair': ('Completed steps will be kept. The remaining work needs a revised plan or more information.', '已完成的步骤会保留；剩余工作需要调整方案或补充资料。'),
    'repair_next': ('Provide any missing member, department or role details, then confirm the remaining plan.', '可在对话中补充成员、部门、角色等业务资料，再确认剩余方案。'),
    'repair_prompt': ('Which member, department or role should I use for the remaining work?', '请说明未完成部分应使用哪个成员、部门或角色；系统会处理内部命令。'),
    'cancel_body': ('Completed actions have been kept. Pending steps have stopped.', '已完成的操作保留，未执行的步骤已停止。'),
    'cancel_title': ('Remaining actions cancelled', '后续操作已取消'),
    'cancel_next': ('If you want to undo completed actions, specify which ones.', '如需撤销已完成的业务操作，请另行明确处理范围。'),
    'query_body': ('Review the returned results and any limitations below.', '查询已执行，请查看实际返回结果及其适用限制。'),
    'query_title': ('Query completed', '查询已完成'),
    'queued': ('Preparing execution', '正在衔接执行记录'),
    'queued_body': ('Your confirmed plan has been saved. No operations have started.', '已确认的计划已保存，尚未开始业务操作。'),
    'cancel_final': ('The remaining plan has stopped. Completed actions and results were kept.', '后续方案已停止；已完成的操作和结果保留。'),
    'resource_once': ('Only one lookup by the created resource’s system code in this tenant is allowed.', '只能在当前租户按创建成功的资源系统代码查回一次。'),
    'wait_recovery': ('Finish recovery or verify the results before revising the plan.', '当前执行尚不能安全改计划，请先完成恢复或结果核对。'),
    'incomplete_steps': ('Step records are incomplete. The plan cannot be safely revised.', '步骤记录不完整，不能安全改计划。'),
    'step_mismatch': ('The step records do not match the original plan.', '步骤记录与原计划不一致。'),
    'verify_records': ('Review the execution records before reusing completed results.', '已完成结果不能安全复用，请先核查执行记录。'),
    'unknown_result': ('Verify unknown outcomes before trying again.', '存在未知操作结果，请先核对，不能重做任务。'),
    'denied': ('Check your permissions before continuing.', '当前身份权限不足，请处理授权后再继续。'),
    'unconfirmed': ('Verify pending write outcomes first.', '存在未确认的写入结果，请先核对。'),
    'complete_only': ('Additional planning requires successful execution with an unmet goal.', '只有完整成功且目标仍未完成的执行可补规划。'),
    'verify_only': ('Verify the existing results instead of running the task again.', '已执行的任务应核验结果，无需重新执行。'),
    'remaining_data': ('Please provide the missing details for the remaining work.', '尚未形成剩余工作的可执行方案，请补充业务资料。'),
    'remaining_review': ('The remaining plan does not yet cover the original goal.', '剩余方案尚未通过原目标复核，请先补齐方案。'),
    'remaining_confirm': ('The revised plan must cover the original goal before confirmation.', '剩余方案必须通过完整原目标复核，才能交给用户确认。'),
    'extra_write': ('The revised plan adds changes outside the remaining scope. Please clarify the scope.', '新方案增加了原剩余任务之外的写入操作，需要重新明确业务范围。'),
    'repeat_write': ('The revised plan may repeat a completed change. Please clarify what remains.', '新方案可能重复已完成的写入，已停止，请明确剩余操作目标。'),
    'cancel_auto': ('Cancellation recorded. Automatic recovery has stopped.', '取消已登记，系统不会继续自动调整。'),
    'unknown_auto': ('Verify the actual outcome before continuing.', '操作结果尚未明确，请先核对实际结果。'),
    'denied_auto': ('Check your sign-in and permissions before continuing.', '当前身份无法完成操作，请处理登录或授权。'),
    'budget': ('Automatic recovery reached its limit. Review the remaining work.', '已达到自动恢复预算，系统已停止，请检查未完成事项。'),
    'repeated': ('The same failure occurred again. Automatic retries have stopped.', '调整后仍出现同一失败，系统已停止重复尝试。'),
    'revising': ('Keeping completed results and adjusting the remaining plan.', '正在保留完成结果，调整剩余方案。'),
    'confirm_remaining': ('Completed steps will be kept. Confirm the remaining plan to continue.', '已保留完成的步骤，请确认剩余方案后继续。'),
    'reading_now': ('Running the read-only query.', '正在执行只读查询。'),
    'checking_auto': ('Read-only checks will run automatically. Completed steps will not be repeated.', '系统将自动完成只读核对，已完成步骤不会重做。'),
    'checking_title': ('Checking the remaining details', '正在核对剩余资料'),
    'confirm_suffix': ('Please confirm the remaining plan.', '请确认剩余方案。'),
    'checking': ('Checking the remaining details.', '正在核对剩余资料。'),
    'verified_read': ('Read-only verification finished. Review the individual results.', '只读核验已结束，请查看逐项结果。'),
    'evaluating': ('Checking whether it is safe to continue.', '正在判断是否能安全继续。'),
    'cancelled': ('Cancellation recorded. Automatic adjustments have stopped.', '取消已登记，不会继续自动调整。'),
    'resume': ('Continue the remaining work. Ask a specific question if information is missing.', '请继续完成剩余工作；缺少业务资料时提出明确问题。'),
    'verifying': ('Verifying the original goal without repeating completed actions.', '正在只读核验原目标，已完成操作不会重做。'),
    'verify_retry': ('I couldn’t verify the original goal. Retry verification later. Completed actions will not be repeated.', '暂时无法复核原目标，请稍后重新核验；已完成操作不会重做。'),
    'incomplete': ('The steps did not cover the full goal. Review the omissions and add details here to continue planning. Completed actions will not be repeated.', '原步骤未覆盖完整目标，请查看遗漏事项。可在原对话补充说明并继续规划，已完成操作不会重做。'),
    'supplement': ('Keeping completed results and planning the missing work.', '正在保留完成结果，补齐遗漏方案。'),
    'saved': ('The task was saved but planning did not start. Add details or retry.', '任务已保存，上次规划尚未开始。请继续补充说明或重试。'),
    'interrupted': ('Planning was interrupted. Completed results were kept. Add details or retry.', '上次规划中断，已完成结果保留。请补充说明或重试。'),
    'narrow': ('I cannot check every requirement within the available context. Please narrow the goal.', '无法在当前上下文中完整核对业务要求，请提供更聚焦的目标。'),
    'resource_number': ('Is the number a resource ID or a system code?', '请确认所提供的数字是资源编号还是系统代码。'),
    'permission_target': ('Which resource should I check? Permission details require a resource ID.', '查询权限详情需要资源编号，请确认对应资源。'),
    'resource_code': ('Please provide the resource name or system code. This query cannot use a record ID.', '请提供资源的系统代码或名称，当前查询无法直接使用资源记录编号。'),
    'safety': ('Stop if the identity, scope or permissions do not match. Do not retry automatically.', '身份、范围或权限不符即停，不盲重试。'),
    'vacancy': ('Please confirm the full title of the vacant position.', '请确认空缺岗位对应的完整岗位名称。'),
    'post': ('Which position does the original title refer to?', '岗位原名无法唯一对应，请确认。'),
    'roots': ('Please confirm the names and relationships of the top-level organizations.', '请确认各根机构的名称及其对应关系。'),
    'parent': ('Is this an existing parent organization or a new subordinate unit?', '请确认该组织是已有的上级机构还是需要新建的下级组织。'),
    'read_created': ('The resource has been created. May I look it up in this tenant by its original system code?', '资源已创建。请确认要按原系统代码查询当前租户的资源列表，保留已完成的创建结果。'),
    'reuse_created': ('Keep the created resource and look it up by its original system code.', '保留原创建结果，仅按原系统代码查回资源。'),
    'repair_uncovered': ('The remaining plan does not cover the full goal. Planning stopped and completed results were kept.', '剩余方案尚未覆盖完整目标，已停止；已完成结果保留。'),
    'repair_title': ('Remaining plan awaiting confirmation', '剩余方案待确认'),
    'repair_action': ('Confirm the remaining actions. Completed steps will not be repeated.', '请确认剩余操作；已完成的步骤不会重做。'),
    'member_lookup': ('Look up the member ID for {name}', '查找{name}的成员编号'),
    'similar_org': ('Reuse the similar organization “{candidate}” or create “{name}”?', '已有名称相近的组织“{candidate}”，请确认复用该组织还是新建“{name}”。'),
    'duplicate': ('Check the new member’s {field} for duplicates', '核对新成员的{field}是否重复'),
    'verify_parent': ('Verify the organization and parent from step {step}', '核对第{step}步的组织资料和父级'),
    'relationships': ('Please confirm the entries and their relationships.', '请确认{action}中的对象与对应关系。'),
    'retained': ('Kept {count} completed steps. ', '已保留 {count} 个成功步骤。'),
    'cycle': ('The organization hierarchy contains a cycle. Please confirm the reporting lines.', '组织的上下级关系存在循环，请确认。'),
    'post_multiple': ('This position has multiple parent units. Please confirm the correct one.', '同一岗位指定了多个所属组织，请确认。'),
    'unmatched': ('Some entries are duplicated or cannot be matched. Please check them.', '资料重复或无法对应，请核对后补充。'),
    'changed': ('The roster or missing details have changed. Please confirm them again.', '名单或待补充的资料已变化，请重新确认。'),
    'multiple_parents': ('Several IDs refer to the same parent unit. Please confirm the correct one.', '同一上级机构收到多个编号，请确认。'),
    'same_post': ('Several positions share a title. Please specify the unit.', '存在同名岗位，请确认归属。'),
    'identity_conflict': ('Member details conflict. Check the name, username and email.', '成员身份有冲突，请核对姓名、用户名和邮箱。'),
    'unmatched_reply': ('I could not match an organization or member in your reply. Please check it.', '答复含有无法对应的组织或成员，请核对。'),
    'identity_missing': ('Please provide each new member’s name, username and email.', '请补充新成员的用户名和邮箱，并注明各自对应的姓名。'),
    'conflict': ('Details for “{name}” conflict. Please clarify.', '请确认“{name}”的{action}，存在不同的资料。'),
    'question_headline': ('Need more information', '需要你补充一点信息'),
    'question_next_action': ('After you provide the necessary information, I will continue processing this request.', '补充必要信息后，我会继续处理这个请求。'),
    'question_debug_hint': ('Debug details contain planning failures or technical clarifications needed.', '调试详情包含规划失败或待确认的技术原因。'),
    'direct_result_headline': ('Request completed', '已直接完成请求'),
    'direct_result_default': ('I have completed this request directly.', '我已经直接完成这项请求。'),
    'direct_result_debug_hint': ('Expand debug details to view tools called, parameters, and raw results.', '如需查看调用的工具、参数和原始结果，可展开调试详情。'),
    'plan_headline': ('Proposed plan', '我会按这个思路处理'),
    'plan_next_action': ('Review the plan and confirm when you are ready to proceed.', '确认后即可执行；正式结果会用自然语言返回。'),
    'plan_debug_hint': ('Debug details retain specific commands, parameters, and step status for testing.', '调试详情会保留具体命令、参数和步骤状态，便于测试。'),
    'fallback_headline': ('Request received', '已接收请求'),
    'fallback_summary_prefix': ('I will process this request: ', '我会处理这个请求：'),
    'fallback_default': ('I will continue processing this request.', '我会继续处理这个请求。'),
    'fallback_next_action': ('After execution, I will return results in natural language.', '执行后我会返回自然语言结果。'),
    'fallback_debug_hint': ('Debug details still show internal planning.', '调试详情中仍可查看内部规划。'),
    'detail_success': ('Completed {succeeded}/{total} steps', '已完成 {succeeded}/{total} 个步骤'),
    'detail_failed': ('{failed} steps failed', '{failed} 个步骤失败'),
    'detail_skipped': ('{skipped} steps skipped', '{skipped} 个步骤已跳过'),
    'detail_running': ('System is still executing', '系统仍在执行中'),
    'completed_headline': ('Task completed', '任务已完成'),
    'completed_summary': ('The system has completed this request. Results are returned in natural language; internal steps are in debug details.', '系统已经完成这次请求，正式结果会以自然语言为主，内部步骤已放到调试详情中。'),
    'completed_debug': ('Expand debug details to view specific commands, parameters, and raw responses.', '如需查看具体命令、参数和原始响应，可展开调试详情。'),
    'running_headline': ('Task executing', '任务执行中'),
    'running_summary': ('The system is executing the plan. Progress will update continuously.', '系统正在按规划执行这次请求，界面会持续更新当前进度。'),
    'running_next': ('Wait for execution to complete and view final results.', '等待执行完成后查看最终结果。'),
    'running_debug': ('Debug details show current step status and raw responses.', '调试详情中可查看当前步骤状态和原始返回。'),
    'failed_headline': ('Task not fully completed', '任务未完整完成'),
    'failed_summary': ('An exception occurred during execution. The system has not completed this request yet.', '执行过程中出现异常，系统暂时没有完成这次请求。'),
    'failed_next': ('You can retry this request; expand debug details to investigate.', '可重试本次请求；如需排查原因，请展开调试详情。'),
    'failed_debug': ('Debug details contain failed steps, error messages, and raw responses.', '调试详情中保留了失败步骤、错误信息和原始响应。'),
    'updated_headline': ('Task status updated', '任务状态已更新'),
    'updated_summary': ('The system has updated the execution status for this request.', '系统已更新这次请求的执行状态。'),
    'updated_debug': ('Debug details show complete step trajectory.', '调试详情中可查看完整步骤轨迹。'),
    'repair_missing_dep_summary': ('The plan is missing intermediate dependency resolution steps, so subsequent commands did not receive required parameters.', '当前计划缺少中间依赖解析步骤，导致后续命令没有拿到必需参数。'),
    'repair_missing_dep_action': ('Please teach the system how to extract correct parameters from previous step results, then replan and execute.', '请继续教系统如何从上一步结果中提取正确参数，然后重新规划执行。'),
    'repair_missing_dep_prompt': ('Tell me: How should I obtain parameters needed by subsequent commands from previous step results? For example, match by username/fullName from member list first, then extract member_id.', '请告诉我：应该怎样从前一步结果中取得后续命令需要的参数。例如是先从成员列表中按 username/fullName 匹配，再提取 member_id。'),
    'repair_jsonpath_summary': ('The plan references previous step results, but the extraction path or intermediate step design is incorrect.', '当前计划引用了前一步结果，但结果提取路径或中间步骤设计不正确。'),
    'repair_jsonpath_action': ('Please add more appropriate intermediate steps or a clearer extraction method.', '请补充更合适的中间步骤或更明确的结果提取方式。'),
    'repair_jsonpath_prompt': ('Tell me how to more accurately locate target objects or extract fields from existing results.', '请告诉我应如何从已有结果中更准确地定位目标对象或提取字段。'),
    'repair_business_action': ('This is a confirmed business outcome; no further technical repair is needed.', '这是已确认的业务结果，不需要继续技术修复。'),
    'repair_unknown_summary': ('Execution failed; cannot auto-repair for now.', '执行失败，暂时无法自动修复。'),
    'repair_unknown_action': ('View debug details and decide whether to provide new manual guidance.', '请查看调试详情后决定是否人工提供新的求解思路。'),
    'no_resource': ('No matching resource was found in this scope.', '在本次查询范围内未找到资源。'),
    'many_resources': ('Several resources match. Specify the code, type or ID.', '找到多个匹配资源，请用编码、类型或ID明确目标。'),
    'reuse_role': ('An exact matching role or position was reused.', '已有完全匹配的角色或岗位，已复用。'),
    'created_role': ('The role or position creation request finished. Its details still need verification.', '角色或岗位创建请求已完成，实际资料仍需核验。'),
    'reuse_org': ('An exact matching organization was reused.', '已有完全匹配的组织，已复用。'),
    'created_org': ('The organization creation request finished. Its details and hierarchy still need verification.', '组织创建请求已完成，层级及资料仍需核验。'),
    'reuse_resource': ('An exact matching tenant resource was reused.', '已有完全匹配的租户资源，已复用。'),
    'created_resource': ('The resource creation request finished. Its details still need verification.', '资源创建请求已完成，实际资料仍需核验。'),
    'grant_records': ('Grant records read; effective authorization not evaluated.', '已读取授权记录，有效权限尚未核验。'),
    'grant_limit': ('Grant records do not establish an allow or deny decision.', '授权记录不等于有效权限或最终允许或拒绝的判定。'),
    'expiry_limit': ('Expired assignments, expired grants and inactive roles are not filtered out.', '未筛除到期成员角色分配、到期授权或停用角色。'),
    'org_limit': ('Organization grants are not included.', '不包含组织主体授权。'),
    'filter_limit': ('The organization filter applies to role organizations only, not direct member grants.', '组织筛选只适用于角色所属组织，不筛选成员直接授权。'),
    'no_org_api': ('Organization direct-permission API is not available in the public Membership command set.', '当前公开接口不支持查询组织直接权限。'),
    'member_identity': ('A username and email are required to create a member.', '创建成员需要用户名和邮箱。'),
    'virtual_identity': ('Provide the agent type and owner for the virtual member.', '虚拟成员需要代理类型及所属成员，补充后才能创建。'),
    'human_identity': ('Agent type and owner apply only to virtual members.', '代理类型和所属成员只适用于虚拟成员。'),
    'directory_incomplete': ('The directory is incomplete. Please retry before selecting a match.', '名单未完整读取，暂不能唯一确定目标，请稍后重试。'),
    'auth_failure': ('Check your permissions or sign in again.', '当前身份无法完成此操作，请检查权限或重新登录。'),
    'existing': ('The member or association already exists. Check the details and confirm whether to reuse it.', '成员或关联已存在，请确认目标资料及是否复用。'),
    'invalid': ('Some details are missing or invalid. Check the member, department and role.', '操作所需资料无效或不完整，请核对成员、部门和角色。'),
    'unavailable': ('Membership cannot complete this operation right now.', 'Membership 服务暂时无法完成此操作。'),
    'transport': ('The connection to Membership was interrupted. Verify the outcome.', '与 Membership 通信中断，执行结果需要核对。'),
    'unknown': ('The Membership operation did not finish. Check the task details.', 'Membership 操作未完成，请检查当前任务资料。'),
}
