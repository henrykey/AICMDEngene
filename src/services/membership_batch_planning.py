"""Expand verified, homogeneous roster facts into proposals. No tool calls."""
import re

from src.services.task_language import task_text
from src.services.membership_contracts import member_create_payload


class MissingBatchInput(ValueError):
    pass


ORG = 'MCP.membership.create_org'
POSITION = 'MCP.membership.create_role'
MEMBER = 'MCP.membership.create_member'
ASSIGN = 'MCP.membership.assign_role'
AFFILIATE = 'POST /v2/members/{id}/orgs'
SUPERVISOR_WRITE = 'PUT /v2/orgs/{id}/supervisor-role'
SUPERVISOR_READ = 'GET /v2/orgs/{id}/supervisor-role'
READ = {
    ORG: 'GET /v2/orgs/{id}', POSITION: 'GET /v2/roles/{id}', MEMBER: 'MCP.membership.get_member',
    ASSIGN: 'GET /v2/members/{id}/roles', AFFILIATE: 'GET /v2/members/{id}/orgs',
    SUPERVISOR_WRITE: SUPERVISOR_READ,
}
ACTIONS = {'组织设置': ORG, '岗位设置': POSITION, '成员建档': MEMBER, '任职': ASSIGN,
           '主要归属': AFFILIATE, '附加归属': AFFILIATE}
VACANCY = 'GET /v2/roles/{id}/members'
CHECK_MEMBER = 'MCP.membership.list_members'


# Each relation has a single producer. Existing executor contracts stay unchanged.
ROSTER_TYPES = {
    '组织设置': ('org', [], ['组织名', '上级组织名', '部门或团队']),
    '岗位设置': ('role', ['组织设置'], ['完整岗位名', '所属组织', '主管或非主管或未说明']),
    '成员建档': ('member', [], ['姓名', '用户名', '邮箱']),
    '任职': ('member', ['成员建档', '岗位设置'], ['姓名', '完整岗位名']),
    '主要归属': ('member', ['成员建档', '组织设置'], ['姓名', '主要组织名']),
    '附加归属': ('member', ['成员建档', '组织设置'], ['姓名', '附加组织名']),
}


def canonical_rows(action, rows):
    """Coalesce identical facts, never resolve contradictory identities by last write."""
    records = {}
    for row in rows:
        key = tuple(row) if action in ('任职', '附加归属') else row[0]
        if key in records and records[key] != row:
            raise MissingBatchInput(task_text('conflict', name=row[0], action=action))
        records[key] = row
    if action != '组织设置':
        return list(records.values())
    ordered = []
    while records:
        roots = [name for name, row in records.items() if row[1] not in records]
        if not roots:
            raise MissingBatchInput(task_text('cycle'))
        ordered.extend(records.pop(name) for name in roots)
    return ordered


def valid_batch_shape(batch, *, unbound_company=False):
    if not isinstance(batch, dict) or set(batch) != {'action', 'rows'}:
        return False
    action, rows = batch['action'], batch['rows']
    if not isinstance(action, str) or action not in ACTIONS or not isinstance(rows, list) or not rows:
        return False
    width = 3 if ACTIONS[action] in (ORG, POSITION, MEMBER) else 2
    for row in rows:
        if not isinstance(row, list) or len(row) != width or any(
                not isinstance(value, str) or value != value.strip() for value in row):
            return False
        if (not row[0] and action != '任职') or (not row[1] and action not in ('成员建档', '岗位设置')
                and not (unbound_company and action == '组织设置')):
            return False
        if action == '岗位设置' and row[2] not in ('主管', '非主管', '未说明', '普通'):
            return False
        if action == '组织设置' and (row[0].isdecimal() or row[2] not in ('部门', '团队')):
            return False
    return True


def valid_batch(batch, evidence, *, independent_review=False):
    if not valid_batch_shape(batch):
        return False
    action = batch['action']
    for row in batch['rows']:
        if not independent_review and action == '岗位设置' and row[2] == '主管':
            title = row[0].removesuffix('岗位').removeprefix(row[1])
            if not title or not any(
                    title in clause and re.search(r'主管|supervisor', clause, re.I)
                    and not re.search(r'不|未|非|取消|禁止|并无|不得|\bnot\b', clause, re.I)
                    for quote in evidence for clause in re.split(r'[，,；;。]', quote)):
                return False
        if action == '成员建档' and any(value and not any(value in quote for quote in evidence) for value in row):
            return False
        if row[1].isdecimal() and not any(re.search(r'(?<![0-9])' + row[1] + r'(?![0-9])', quote) for quote in evidence):
            return False
    return True


def position_owner_supported(title, org, quote):
    """An appointment or an employee's department alone cannot locate a position."""
    if not org or org not in quote:
        return False
    role = title.removesuffix('岗位') or title
    label = role.removeprefix(org) or role
    unit, post = re.escape(org), re.escape(label)
    for clause in re.split(r'[，,；;。]', quote):
        if re.search(r'不属于|不归属|不设|未设|禁止|取消|不得|并非|不在|不需要|不新增|\bnot\b', clause, re.I):
            continue
        if role.startswith(org) and role in clause:
            return True
        if (re.search(rf'{post}(?:岗位)?(?:属于|归属|设在|隶属|划归|\s*belongs to|\s*based in)\s*(?:了|于)?{unit}', clause, re.I)
                or re.search(rf'{unit}.*?(?:设|需要|新增|成立|配置|positions?|roles?).*?{post}', clause, re.I)):
            return True
    return bool(re.search(rf'{post}(?:岗位)?[，,]这个岗位属于{unit}', quote))


def check_position_list(intent, facts, batch):
    """Return None for open-ended wording, False for a provable mismatch."""
    if batch['action'] != '岗位设置' or len(facts) != 1:
        return None
    text = facts[0]['source'].strip().rstrip('。')
    if re.search(r'不|未|非|除|主管|取消|仅限|禁止|分别|兼任', text):
        return None
    match = re.fullmatch(
        r'(?P<org>[\w-]+?)(?:需要|设置|设立|新增|增设)'
        r'(?P<names>[\w、-]+?)(?P<count>\d{1,5}|[一二三四五六七八九十两])个岗位', text)
    if not match:
        return None
    names = re.split('[、和及]', match['names'])
    number = match['count'].replace('两', '二')
    count = int(number) if number.isdecimal() else '零一二三四五六七八九十'.index(number)
    if count < 2 or len(names) != count or len(set(names)) != count or not all(names):
        return None
    rows = batch['rows']
    if text != intent['description'].strip().rstrip('。'):
        return None
    if len(rows) != count or set(names) != {name for name, _, _ in rows}:
        return False
    if any(org != match['org'] or flag != '未说明' for _, org, flag in rows):
        return False
    return True


SEARCH = {ORG:'MCP.membership.list_orgs', POSITION:'MCP.membership.list_roles'}


def batch_commands(batch, check_existing=False):
    action, rows = batch['action'], batch['rows']
    write = ACTIONS[action]
    names = [write, READ[write]]
    if check_existing and write in SEARCH:
        names.append(SEARCH[write])
    if write == POSITION and any(row[2] == '主管' for row in rows):
        names.extend([SUPERVISOR_WRITE, SUPERVISOR_READ])
    if write == MEMBER:
        names.append(CHECK_MEMBER)
    if write == ASSIGN and any(not row[0] for row in rows):
        names.append(VACANCY)
    return names


def missing_roster_inputs(intent_batches, language='zh'):
    """Collect missing inputs before building a partial proposal."""
    missing = []
    checklist = []
    orgs = set()
    for intent, _ in intent_batches:
        batch = intent.get('source_details', {}).get('batch')
        if not batch:
            continue
        operation = ACTIONS[batch['action']]
        if operation == ORG and intent.get('new_company'):
            orgs.add(intent['new_company']['name'])
        for row in batch['rows']:
            name, target = row[:2]
            if operation == MEMBER and (not target or not row[2]):
                missing.append('each new member’s username and email' if language == 'en' else '新成员的用户名和邮箱（按姓名对应）')
                blanks = [label + ' ____' for label, value in zip((('Username', 'Email') if language == 'en' else ('用户名', '邮箱')), row[1:]) if not value]
                checklist.append(f'- {name}　' + '　'.join(blanks))
            if operation in (ORG, POSITION, AFFILIATE):
                if not target:
                    missing.append(f'the parent unit for {name}' if language == 'en' else f'“{name}”的所属组织')
                elif not target.isdecimal() and target not in orgs:
                    missing.append(f'the unique organization ID for {target}' if language == 'en' else f'“{target}”对应的唯一组织编号')
            if operation == ORG:
                orgs.add(name)
    if missing:
        summary = 'Please provide ' + ', '.join(dict.fromkeys(missing)) + '.' if language == 'en' else '请补充' + '、'.join(dict.fromkeys(missing)) + '。'
        return '\n'.join([summary, *checklist])


def parse_roster_reply(question, text):
    """Only accept a pure list of values. Prose and corrections need intent review."""
    if not question.startswith('请补充') or not ('唯一组织编号' in question or '用户名和邮箱' in question):
        return None
    orgs, members = {}, {}
    for line in re.split(r'[。；;\n]+', text.strip().rstrip('。；;')):
        line = line.strip()
        number = re.fullmatch(r'(.+?)(?:组织)?编号\s*(?:是|为|[:：])?\s*([1-9][0-9]*)', line)
        if number:
            name, value = number.groups()
            if name in orgs or f'“{name}”对应的唯一组织编号' not in question:
                return None
            orgs[name] = value
            continue
        line = re.sub(r'^(?:新?成员的?)?姓名[、,，]用户名(?:和|[、,，])邮箱(?:分别)?为?[:：]', '', line)
        fields = re.split(r'\s*[,，\t]\s*', line)
        if len(fields) != 3 or not all(fields) or '用户名和邮箱' not in question:
            return None
        name, login, email = fields
        if name in members or not re.fullmatch(r'[^\s@]+@[^\s@]+', email):
            return None
        members[name] = [login, email]
    return orgs, members


def split_roster_reply(question, text):
    """Keep business changes in the user history, separate from requested values."""
    if not question.startswith('请补充'):
        return None, text
    values, owners, changes = [], {}, []
    for line in re.split(r'[。；;\n]+', text):
        line = line.strip()
        if not line:
            continue
        if parse_roster_reply(question, line):
            values.append(line)
            continue
        owner = re.fullmatch(r'(.+?)(?:属于|归属|设在)([^，,、：:]+)', line)
        if owner and f'“{owner[1]}”的所属组织' in question:
            if owner[1] in owners:
                raise MissingBatchInput(task_text('post_multiple'))
            owners[owner[1]] = owner[2]
        else:
            changes.append(line)
    if not values and not owners:
        return None, text
    parsed = parse_roster_reply(question, '。'.join(values)) if values else ({}, {})
    if not parsed:
        raise MissingBatchInput(task_text('unmatched'))
    return (*parsed, owners), '。'.join(changes)


def fill_roster_reply(intents, question, reply):
    """Bind only a complete answer to the same verified roster and question."""
    # The order of independent intentions may change after a correction.
    current = missing_roster_inputs([(item, []) for item in intents])
    aliases = intents[0].get('root_aliases', {}) if intents else {}
    for alias, name in aliases.items():
        question = question.replace(f'“{alias}”对应的唯一组织编号', f'“{name}”对应的唯一组织编号')
    def fields(text):
        summary, *rows = text.splitlines()
        # Older saved questions had only the summary. New ones also bind each missing field.
        return sorted(summary.removeprefix('请补充').removesuffix('。').split('、')), sorted(rows) if '\n' in question else []

    if not current or fields(question) != fields(current):
        raise MissingBatchInput(task_text('changed'))
    orgs, members = reply[:2]
    if aliases:
        normalized = {aliases.get(name, name): number for name, number in orgs.items()}
        if len(normalized) != len(orgs):
            raise MissingBatchInput(task_text('multiple_parents'))
        orgs = normalized
    owners = reply[2] if len(reply) > 2 else {}
    used_owners = set()
    used_orgs, used_members = set(), set()
    changes = []
    for intent in intents:
        batch = intent['source_details'].get('batch')
        if not batch:
            continue
        for row in batch['rows']:
            name, target = row[:2]
            if batch['action'] == '岗位设置' and not target and name in owners:
                if name in used_owners:
                    raise MissingBatchInput(task_text('same_post'))
                used_owners.add(name)
                changes.append((row, [orgs.get(owners[name], owners[name]), row[2]]))
            elif batch['action'] == '成员建档' and name in members:
                if name in used_members or any(old and old != new for old, new in zip(row[1:], members[name])):
                    raise MissingBatchInput(task_text('identity_conflict'))
                used_members.add(name)
                changes.append((row, members[name]))
            elif ACTIONS[batch['action']] in (ORG, POSITION, AFFILIATE) and target in orgs:
                used_orgs.add(target)
                changes.append((row, [orgs[target], *row[2:]]))
    if used_owners != owners.keys() or used_orgs != orgs.keys() or used_members != members.keys():
        raise MissingBatchInput(task_text('unmatched_reply'))
    for row, values in changes:
        row[1:] = values


def roster_summary(facts, intent, english):
    """Summarize verified business relationships without exposing execution references."""
    company = intent['company']
    new = intent.get('new_company')
    if new:
        parent = new['parent_path']
        if parent:
            intro = (f"I’ll set up {new['name']} as a subsidiary of {parent}."
                     if english else f"将在{parent}下设立子公司{new['name']}。")
        else:
            intro = (f"I’ll set up {company} as an independent company."
                     if english else f"将设立独立公司{company}。")
    else:
        intro = (f"Here’s my proposed staffing plan for {company}." if english else f"以下是{company}的机构和人员编制方案。")

    units, positions, people = [], [], []
    for unit, parent, _, _ in facts['units']:
        owner = company if parent == facts['company'] else parent
        units.append(f"{unit} reports to {owner}." if english else f"{unit}隶属于{owner}。")
    for title, unit, kind, holders in facts['posts']:
        if english:
            label = f"{unit} — {title}" + (" (supervisory)" if kind == "head" else "")
            positions.append(label + " — " + (", ".join(holders) or "vacant"))
        else:
            label = f"{unit}的{title}" + ("（主管岗位）" if kind == "head" else "")
            positions.append(label + "：" + ("、".join(holders) or "空缺"))
    for name, _, _, primary, extra, _ in facts['people']:
        if english:
            line = f"{name} — primary assignment to {primary}"
            if extra:
                line += ". Also assigned to " + ", ".join(extra)
        else:
            line = f"{name}主要归属{primary}"
            if extra:
                line += "，同时归属" + "、".join(extra)
        people.append(line + ("." if english else "。"))
    sections = [("Organization" if english else "组织结构", units),
                ("Positions and appointments" if english else "岗位与任职", positions),
                ("New staff and assignments" if english else "新成员与归属", people)]
    checks = ("I’ll check for existing records before creating anything, stop if a match needs review, "
              "and verify the results after each change." if english else
              "创建前会先查重，遇到需要确认的匹配项会暂停，每项变更后都会核对结果。")
    paragraphs = [intro] + [f"**{title}**\n\n" + "\n".join(f"- {line}" for line in lines)
                            for title, lines in sections] + [checks]
    return "\n\n".join(paragraphs), intro, units + positions + people + [checks]


class RosterPlan:
    def __init__(self, language='zh'):
        self.english = language == 'en'
        self.objects = {}
        self.effects = set()
        self.vacant = set()
        self.occupied = set()
        self.primary = set()

    def expand(self, intent, start, predecessors):
        batch = intent['source_details']['batch']
        action = batch['action']
        write = ACTIONS[action]
        draft, requirements = [], []
        en = self.english

        def add(command, description, **params):
            draft.append(dict(command=command, description=description, params=params))
            return start + len(draft)

        def resolve(kind, name):
            if kind == ORG and name.isdecimal() and int(name) > 0:
                return int(name)
            target = self.objects.get((kind, name))
            if not target:
                domain = {ORG: '组织', POSITION: '岗位', MEMBER: '成员'}[kind]
                raise MissingBatchInput(f'Please identify “{name}” uniquely.' if self.english else f'请明确{domain}“{name}”的身份，当前方案无法唯一定位。')
            owner, ref = target
            if owner != intent['id'] and owner not in predecessors:
                raise ValueError('Missing batch dependency')
            return ref

        def pair(command, label, params, read_id=None):
            number = add(command, label, **params)
            ref = f'$.steps[{number - 1}].response.id'
            read = {'member_id': ref} if command == MEMBER else {'path': {'id': read_id or ref}}
            check = add(READ[command], ('Verify the change — ' if en else '核对') + label, **read)
            requirements.append(dict(requirement=label, verification_kind='state', steps=[number, check]))
            return ref

        rows = batch['rows']
        if write == ORG and intent.get('new_company'):
            company = intent['new_company']
            rows = [[company['name'], str(company['parent'] or ''), '公司'], *rows]
        for row in rows:
            name, target = row[:2]
            if write == ASSIGN and not intent.get('exact_titles'):
                # Resolve suffix variants only among this proposal's own position definitions.
                target = target.removesuffix('岗位')
            key = (write, name) if write in (ORG, POSITION, MEMBER) else (write, name, target)
            if key in self.effects:
                raise ValueError('Duplicate or conflicting roster operation')
            self.effects.add(key)
            if intent.get('check_existing') and write in SEARCH:
                if write == ORG and target.isdecimal() and ('root', target) not in self.effects:
                    self.effects.add(('root', target))
                    path = company['parent_path'] if row[2] == '公司' else intent['company']
                    label = (f'Verify that {path} is active and belongs to this tenant. Stop if the path or name differs.'
                             if en else '核对本租户已启用的公司及归属路径 ' + path + '，范围或名称不符即停')
                    n = add(READ[ORG], label, path={'id':int(target)})
                    requirements.append(dict(requirement=label, verification_kind='query', steps=[n]))
                label = (f'Check for {name} in the intended organization. Create only if absent. Stop for review on a match or conflict.'
                         if en else f'按所属组织核对{name}，仅缺失时创建，已有唯一匹配则停止新建并改为复用，冲突即停')
                n = add(SEARCH[write], label, search=name)
                requirements.append(dict(requirement=label, verification_kind='query', steps=[n]))
            if write == ORG:
                if row[2] == '公司':
                    label = f'在{company["parent_path"]}下设置子公司{name}' if target else f'设置独立公司{name}'
                    if en:
                        label = (f'Set up {name} as a subsidiary of {company["parent_path"]}' if target
                                 else f'Set up {name} as an independent company')
                    params = dict(name=name, type='company')
                    if target:
                        params['parent_id'] = company['parent']
                    ref = pair(ORG, label, params)
                else:
                    owner = intent.get('company') if target.isdecimal() else target
                    label = (f'Set up {name} under {owner}' if en else f'在{owner}下设置{name}') if owner else (
                        f'Set up {name}' if en else f'设置组织{name}')
                    ref = pair(ORG, label, dict(
                        name=name, parent_id=resolve(ORG, target), type={'部门': 'dept', '团队': 'team'}[row[2]]))
            elif write == POSITION:
                if not target:
                    raise MissingBatchInput(f'Which unit does the {name} position belong to?' if en else f'请说明岗位“{name}”属于哪个组织。')
                org = resolve(ORG, target)
                ref = pair(POSITION, f'Set up the {name} position in {target}' if en else f'设置{target}的岗位{name}', dict(name=name, org_id=org, is_position=True))
                if row[2] == '主管':
                    if (SUPERVISOR_WRITE, org) in self.effects:
                        raise ValueError('Conflicting supervisor assignments')
                    self.effects.add((SUPERVISOR_WRITE, org))
                    pair(SUPERVISOR_WRITE, f'Designate {name} as the supervisory position for {target}' if en else f'指定{name}为{target}主管岗位',
                         {'path': {'id': org}, 'body': {'supervisor_role_id': ref}}, org)
            elif write == MEMBER:
                email = row[2]
                if not target or not email:
                    raise MissingBatchInput(task_text('identity_missing', 'en' if self.english else 'zh'))
                member_create_payload(target, email, full_name=name)
                for field, value in [('username' if en else '用户名', target), ('email' if en else '邮箱', email)]:
                    identity = (field, value.casefold())
                    if identity in self.effects:
                        raise MissingBatchInput(f'Please correct the duplicate {field} in the staff list.' if en else f'名单中有重复的{field}，请核对后补充。')
                    self.effects.add(identity)
                    label = f"Check whether {name}’s {field} is already in use" if en else f'核对{name}的{field}是否重复'
                    if intent.get('check_existing'):
                        label += '. Stop on duplicates or ambiguous identities' if en else '，重复或身份不明即停'
                    number = add(CHECK_MEMBER, label, search=value)
                    requirements.append(dict(requirement=label, verification_kind='query', steps=[number]))
                ref = pair(MEMBER, f'Create a member profile for {name}' if en else f'创建成员{name}', dict(username=target, email=email, full_name=name))
            elif write == ASSIGN:
                position = resolve(POSITION, target)
                if (name and position in self.vacant) or (not name and position in self.occupied):
                    raise MissingBatchInput(f'Should the {target} position be vacant or filled?' if en else f'岗位“{target}”同时要求空缺和任职，请确认。')
                if not name:
                    self.vacant.add(position)
                    label = f'Verify that the {target} position is vacant' if en else f'查询{target}的任职名单，核对空缺'
                    number = add(VACANCY, label, path={'id': position})
                    requirements.append(dict(requirement=label, verification_kind='query', steps=[number]))
                else:
                    self.occupied.add(position)
                    member = resolve(MEMBER, name)
                    pair(ASSIGN, f'Appoint {name} as {target}' if en else f'{name}担任{target}', dict(member_id=member, role_id=position), member)
                continue
            else:
                member = resolve(MEMBER, name)
                relation = 'primary' if action == '主要归属' else 'secondary'
                if relation == 'primary':
                    if member in self.primary:
                        raise MissingBatchInput(f'Which unit is the primary assignment for {name}?' if en else f'请确认{name}唯一的主要归属。')
                    self.primary.add(member)
                label = f'Set {target} as the {relation} assignment for {name}' if en else f'{name}的{action}为{target}'
                pair(AFFILIATE, label, {
                    'path': {'id': member}, 'body': {'org_id': resolve(ORG, target), 'relation_type': relation}}, member)
                continue
            key = (write, name.removesuffix('岗位') if write == POSITION and not intent.get('exact_titles') else name)
            if key in self.objects:
                raise MissingBatchInput(f'Please clarify the ambiguous position name “{name}”.' if en else f'存在容易混淆的岗位名称“{name}”，请确认。')
            self.objects[key] = intent['id'], ref
        return draft, requirements
