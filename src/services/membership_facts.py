"""Convert source-grounded business facts to existing planning intents. No I/O."""

import json
import re
import unicodedata

from pypinyin import lazy_pinyin

from src.services.task_language import task_text
from src.services.membership_batch_planning import (
    AFFILIATE,
    ASSIGN,
    CHECK_MEMBER,
    MEMBER,
    ORG,
    POSITION,
    READ,
    ROSTER_TYPES,
    MissingBatchInput,
    canonical_rows,
    valid_batch_shape,
)
from src.services.membership_contracts import member_create_payload


def require(condition):
    if not condition:
        raise ValueError("inconsistent")


def document(raw):
    require(isinstance(raw, str))
    text = raw.strip()
    prefix = re.fullmatch(r"<think>(.*?)</think>\s*(.*)", text, re.S)
    if prefix and "</think>" not in prefix[1]:
        text = prefix[2]
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S | re.I)

    def unique(pairs):
        require(len(dict(pairs)) == len(pairs))
        return dict(pairs)

    data = json.loads(fence[1] if fence else text, object_pairs_hook=unique)
    require(isinstance(data, dict))
    return data


RESOURCE_FACTS = ("resource_lookup", "resource_create", "role_read_grant")


def parse_facts(raw):
    data = document(raw)
    require(data.get("kind") in ("other", "onboard", "roster", "list", "clarify", "revoke_record", *RESOURCE_FACTS))
    return data


def evidence(value, source):
    require(isinstance(value, str) and value.strip() == value and value and value in source)


def number(value):
    require(type(value) in (str, int) and re.fullmatch("[1-9][0-9]*", str(value)))
    return int(value)


def missing_identity(f):
    return [field for field in ("username", "email") if not f.get(field)]


def check_identity(fields, text, *, name=None):
    """Only accept identifiers evidenced by this turn, independently of the other fields."""
    login, email = fields.get("username"), fields.get("email")
    if email:
        evidence(email, text)
        require(re.fullmatch(r"[^\s@]+@[^\s@]+", email))
    if login:
        evidence(login, text)
        remaining = text.replace(email, " ") if email else text
        if name:
            remaining = remaining.replace(name, " ", 1)
        if login not in remaining:
            return {**fields, "username": ""}
    return fields


def setup(f, source, tenant):
    require(set(f) == set("kind language tenant name username email org role relation activate user".split()))
    require(all(isinstance(f[k], list) and len(f[k]) == 2 for k in ("org", "role")))
    require(f["activate"] is True and f["user"] is True and f["relation"] in ("primary", "secondary"))
    require(number(f["tenant"]) == int(tenant))
    name, login, email = f["name"], f["username"], f["email"]
    require(isinstance(login, str) and isinstance(email, str))
    for value in (name, f["org"][1], f["role"][1], "User"):
        evidence(value, source)
    for value in (f["tenant"], f["org"][0], f["role"][0]):
        require(re.search(r"(?<![0-9])" + str(number(value)) + r"(?![0-9])", source))
    for key in ("org", "role"):
        ident, label = f[key]
        require(
            re.search(
                r"(?<!\d)"
                + str(ident)
                + r"(?!\d)[\s:：（(\-]*"
                + re.escape(label)
                + "|"
                + re.escape(label)
                + r"[\s:：（(\-]*"
                + str(ident)
                + r"(?!\d)",
                source,
            )
        )
    if not missing_identity(f):
        member_create_payload(login, email, full_name=name)
    return [
        dict(
            id="setup",
            description="新成员建档、激活、归属及任职核验",
            depends_on=[],
            source_details={"fixed": f},
        )
    ]


DIRECTORIES = {
    "member": "members",
    "org": "orgs",
    "role": "roles",
    "permission": "permissions",
    "resource": "resources",
}


def directories(f):
    require(set(f) == {"kind", "language", "domains"} and isinstance(f["domains"], list) and f["domains"])
    require(len(set(f["domains"])) == len(f["domains"]) and set(f["domains"]) <= DIRECTORIES.keys())
    return [
        dict(id=d, description=DIRECTORIES[d], depends_on=[], source_details={"fixed": {"directory": d, "language": f["language"]}})
        for d in f["domains"]
    ]


def revoke_record(f, source, answer):
    require(set(f) == {"kind", "language", "record_id"})
    record_id = number(f["record_id"])
    # A number in an assistant question is not user evidence. A correction supersedes the original.
    ids = re.findall(r"[0-9]+", answer or "") or re.findall(r"[0-9]+", source)
    require(set(ids) == {str(record_id)})
    label = (f"撤销编号为 {record_id} 的授权" if f["language"] == "zh"
             else f"Revoke permission grant {record_id}")
    return [dict(id="revoke", description=label, depends_on=[],
                 source_details={"fixed": {"record_id": record_id, "label": label}})]


def resource_intent(f, source, tenant):
    kind = f["kind"]
    if kind == "role_read_grant":
        require(set(f) == {"kind", "language", "role_id", "resource_id"})
        role, resource = number(f["role_id"]), number(f["resource_id"])
        ids = re.findall(r"(?<![A-Za-z0-9_.-])[1-9][0-9]*(?![A-Za-z0-9_-]|\.[A-Za-z0-9])", source)
        require(sorted(ids) == sorted([str(role), str(resource)]))
        label = f"Grant role {role} read-only access to resource {resource} and verify it" if f["language"] == "en" else f"授予角色 {role} 对资源 {resource} 的只读权限并核对"
        fixed = dict(scope=dict(subject_type="role", subject_id=role, resource_id=resource))
    else:
        fields = {"kind", "language", "system_code"}
        code = f["system_code"]
        evidence(code, source)
        require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", code)
                and re.search(r"(?<![A-Za-z0-9_.-])" + re.escape(code) + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])", source))
        fixed = dict(system_code=code)
        label = f"Find resource {code}" if f["language"] == "en" else f"查询资源 {code}"
        if kind == "resource_create":
            fields.update(("name", "type", "access_mode"))
            evidence(f["name"], source)
            require(f["type"] in ("function", "data") and f["access_mode"] in ("whitelist", "blacklist"))
            fixed["create"] = {k: f[k] for k in ("name", "type", "access_mode", "system_code")}
            label = f"Create resource {f['name']} and verify it by code {code}" if f["language"] == "en" else f"创建资源 {f['name']} 并按 {code} 核对"
        require(set(f) == fields)
    fixed.update(language=f["language"], label=label, headers={"X-Tenant-ID": tenant})
    return [dict(id=kind, description=label, depends_on=[],
                 source_details={"fixed": fixed, "facts": [{"source": source}]})]


def fixed_plan(f):
    if "scope" in f or "system_code" in f:
        rows = []
        if "scope" in f:
            body = dict(f["scope"], grant_type="allow", rwx_mask=1)
            rows.append(dict(command="POST /v2/permissions", description=f["label"],
                             params=dict(headers=f["headers"], body=body)))
            query = dict(f["scope"], page=1, page_size=20)
            command, label = "GET /v2/permissions", task_text('verify_grant', f.get('language'))
        else:
            if "create" in f:
                rows.append(dict(command="POST /v2/resources", description=f["label"],
                                 params=dict(headers=f["headers"], body=f["create"])))
            query = dict(system_code=f["system_code"])
            command, label = "GET /v2/resources", task_text('verify_resource', f.get('language'))
        rows.append(dict(command=command, description=label, params=dict(headers=f["headers"], query=query)))
        return rows, [dict(requirement=f["label"], verification_kind="state" if len(rows) == 2 else "query",
                           steps=list(range(1, len(rows)+1)))]
    if "record_id" in f:
        return (
            [dict(command="DELETE /v2/permissions/{id}", description=f["label"],
                  params={"path": {"id": f["record_id"]}})],
            [dict(requirement=f["label"], verification_kind="state", steps=[1])],
        )
    if "directory" in f:
        label = DIRECTORIES[f["directory"]]
        title = task_text("list_" + f["directory"], f.get("language"))
        return (
            [dict(command="GET /v2/" + label, description=title, params={})],
            [dict(requirement=title, verification_kind="query", steps=[1])],
        )

    rows, checks = [], []

    def add(command, label, **params):
        rows.append(dict(command=command, description=label, params=params))
        return len(rows)

    def query(command, label, **params):
        n = add(command, label, **params)
        checks.append(dict(requirement=label, verification_kind="query", steps=[n]))
        return f"$.steps[{n - 1}].response.id"

    for field in ("username", "email"):
        query(CHECK_MEMBER, task_text("check_identity", f.get("language"), field=task_text(field, f.get("language"))), search=f[field])
    for kind, key in ((ORG, "org"), (POSITION, "role")):
        ident, name = f[key]
        query(
            READ[kind],
            f"Check the ID and active status of {name} in tenant {f['tenant']}. Stop on a missing or conflicting match." if f.get("language") == "en" else f"核对租户{f['tenant']}内{name}的编号及启用状态，缺失或不符即停",
            path={"id": number(ident)},
        )
    user = query(
        "MCP.membership.lookup_role",
        task_text('user_role', f.get('language')),
        query="User",
        response_format="json",
    )
    create = add(
        MEMBER,
        task_text('create_member', f.get('language')),
        full_name=f["name"],
        username=f["username"],
        email=f["email"],
    )
    member = f"$.steps[{create - 1}].response.id"
    grant = add(ASSIGN, task_text('grant_user', f.get('language')), member_id=member, role_id=user)
    activate = add("POST /v2/members/{id}/activate", task_text('activate', f.get('language')), path={"id": member})
    affiliation = add(
        "MCP.membership.assign_member_to_org",
        task_text("affiliation", f.get("language"), relation=task_text(f["relation"], f.get("language"))),
        member_id=member,
        org_id=str(number(f["org"][0])),
        relation_type=f["relation"],
    )
    role = add(ASSIGN, task_text('assign_role', f.get('language')) + f["role"][1], member_id=member, role_id=str(number(f["role"][0])))
    profile = add(READ[MEMBER], task_text('verify_profile', f.get('language')), member_id=member)
    orgs = add(
        READ[AFFILIATE], task_text("check_affiliation", f.get("language"), org=f["org"][0], relation=task_text(f["relation"], f.get("language"))), path={"id": member}
    )
    roles = add(
        READ[ASSIGN], f"Verify that the User role and role {f['role'][0]} and both assignments are active and unexpired" if f.get("language") == "en" else f"核对 User 与角色{f['role'][0]}的分配和角色均启用且未过期", path={"id": member}
    )
    for write, read in (
        (create, profile),
        (grant, roles),
        (activate, profile),
        (affiliation, orgs),
        (role, roles),
    ):
        checks.append(
            dict(requirement=rows[write - 1]["description"], verification_kind="state", steps=[write, read])
        )
    return rows, checks


def roster(f, source):
    require(set(f) - {"company_scope"} == {"kind", "language", "company", "units", "posts", "people"})
    if "company_scope" in f:
        scope = f["company_scope"]
        require(isinstance(scope, dict) and set(scope) == {"kind", "parent"})
        require(scope["kind"] in ("any", "independent", "subsidiary", "tenant"))
        if scope["parent"] != "":
            evidence(scope["parent"], source)
    root = f["company"]
    if root != "":
        evidence(root, source)
    for key, size in [("units", 4), ("posts", 4), ("people", 6)]:
        rows = f[key]
        require(isinstance(rows, list) and rows and all(isinstance(r, list) and len(r) == size for r in rows))
        if len({r[0] for r in rows}) != len(rows):
            raise MissingBatchInput(task_text('ambiguous_name', f.get('language')))
        for row in rows:
            evidence(row[0], source)
    units = {r[0] for r in f["units"]}
    require(root not in units and not root.isdecimal() and not any(u.isdecimal() for u in units))
    groups = {action: [] for action in ROSTER_TYPES}
    for unit, parent, kind, head in f["units"]:
        require(parent in units | {root})
        groups["组织设置"].append([unit, parent, {"dept": "部门", "team": "团队"}[kind]])
    for post, unit, kind, occupants in f["posts"]:
        require(unit in units and isinstance(occupants, list) and len(set(occupants)) == len(occupants))
        require(all(isinstance(person, str) and person for person in occupants))
        groups["岗位设置"].append(
            [post, unit, {"head": "主管", "other": "非主管", "unknown": "未说明"}[kind]]
        )
        groups["任职"].extend([[who, post] for who in occupants or [""]])
    assignments = set()
    for who, username, email, primary, extra, titles in f["people"]:
        require(isinstance(extra, list) and isinstance(titles, list))
        require(len(set(extra)) == len(extra) and len(set(titles)) == len(titles))
        require(primary in units and primary not in extra and set(extra) <= units)
        for value in (username, email):
            if value:
                evidence(value, source)
        if username:
            require(username != "____" and re.fullmatch(r"\S+", username))
        if email:
            require(re.fullmatch(r"[^\s@]+@[^\s@]+", email))
        # Bind validated identity values once, after applying the user's corrections.
        groups["成员建档"].append([who, "", ""])
        groups["主要归属"].append([who, primary])
        groups["附加归属"].extend([[who, org] for org in extra])
        assignments.update((who, title) for title in titles)
    require(assignments == {(who, post) for who, post in groups["任职"] if who})
    intents = []
    for action in ("组织设置", "岗位设置", "成员建档", "主要归属", "附加归属", "任职"):
        if groups[action]:
            batch = dict(action=action, rows=canonical_rows(action, groups[action]))
            require(valid_batch_shape(batch, unbound_company=not root))
            intents.append(
                dict(
                    id=action,
                    domain=ROSTER_TYPES[action][0],
                    description=action,
                    company=root,
                    check_existing=True,
                    exact_titles=True,
                    depends_on=ROSTER_TYPES[action][1],
                    source_details={"batch": batch},
                )
            )
    return intents


def disputed(f):
    reported = {(unit, head) for unit, _, _, head in f["units"] if head}
    actual = {(unit, title) for title, unit, kind, _ in f["posts"] if kind == "head"}
    return {org for org, title in reported ^ actual}


def repair_heads(f, conflicts, result):
    heads = dict(result["heads"])
    require(all(isinstance(title, str) and title for title in heads.values()))
    require(set(heads) == conflicts and len(heads) == len(result["heads"]))
    for row in f["units"]:
        if row[0] in conflicts:
            row[3] = heads[row[0]]
    for row in f["posts"]:
        if row[1] in conflicts:
            if heads[row[1]] == row[0]:
                row[2] = "head"
            elif row[2] == "head":
                row[2] = "unknown"
    require(not disputed(f))


def username_base(name):
    if re.search(r"[\u3400-\u9fff]", name):
        name = "".join(lazy_pinyin(name))
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    base = ".".join(re.findall("[a-z0-9]+", folded))
    require(base)
    return base


def preferred_username(name):
    base = username_base(name)
    return base if re.search(r"[\u3400-\u9fff]", name) else base.partition(".")[0]


def available_username(base, used):
    candidate = base
    suffix = 0
    while candidate.casefold() in used:
        suffix += 1
        candidate = f"{base}{suffix}"
    return candidate


def default_usernames(people, taken):
    used = {value.casefold() for value in taken}
    used.update(login.casefold() for _, login, *_ in people if login)
    result = {}
    for name, login, *_ in people:
        if not login:
            login = preferred_username(name)
            if login in used:
                login = available_username(username_base(name), used)
            used.add(login)
        result[name] = login
    return result


def form(f, defaults):
    english = f["language"] == "en"
    company = f.get("company")
    title = "Please fill in the missing email addresses" if english else "请补齐以下人员的邮箱"
    if company:
        title += f" for {company}" if english else f"（{company}）"
    title += "." if english else "。"
    if any(not row[1] and not row[2] for row in f["people"]):
        title += " You may edit the suggested usernames." if english else "默认用户名可以修改。"
    lines = [title]
    for name, login, email, *_ in f["people"]:
        if email:
            continue
        line = f"{name} Email: ____" if english else f"{name} 邮箱：____"
        if not login:
            line += (" Username: " if english else " 用户名：") + defaults[name]
        lines.append(line)
    return "\n".join(lines)


def apply_updates(result, answer, contacts, pending, previous=""):
    require(set(result) == {"updates", "question"} and isinstance(result["updates"], list))
    question = result["question"]
    require(isinstance(question, str) and len(question) <= 500)
    values = {name: list(pair) for name, pair in contacts.items()}
    candidates = {(name, field): value for name, field, value in pending}
    seen = set()
    for row in result["updates"]:
        require(isinstance(row, list) and len(row) == 5 and all(isinstance(x, str) for x in row))
        name, field, action, value, quote = row
        key = name, field
        require(name in values and field in ("username", "email") and key not in seen)
        seen.add(key)
        require(quote.strip() and quote in answer and action in ("set", "clear", "confirm", "propose", "reject"))
        candidate = candidates.pop(key, None)
        if action in ("confirm", "reject"):
            require(candidate == value)
            if action == "reject":
                values[name][int(field == "email")] = ""
                continue
        if action == "clear":
            require(value == "")
        else:
            pattern = r"[\w.+%-]+@[\w.-]+" if field == "email" else r"[\w.-]+"
            require(value != "____" and re.fullmatch(pattern, value))
            if field == "email":
                require(".." not in value and all(part.strip(".") == part for part in value.split("@")))
            if action == "set":
                require(value in quote or (field == "email" and value in previous and
                                           not any(value == email for _, email in contacts.values())))
                if field == "username":
                    require(value in re.sub(r"[\w.+%-]+@[\w.-]+", " ", answer))
            if action == "propose":
                candidates[key] = value
                continue
        values[name][int(field == "email")] = value
    emails = [email.casefold() for _, email in values.values() if email]
    require(len(emails) == len(set(emails)))
    return values, [[*key, value] for key, value in candidates.items()], question.strip()


def username_question(name, login, suggestion, language):
    if language == "en":
        return f"{name}: {login} is already taken. Reply with {suggestion} or another username."
    return f"{name}的用户名“{login}”已被占用。可以回复 {suggestion}，也可以另选用户名。"
