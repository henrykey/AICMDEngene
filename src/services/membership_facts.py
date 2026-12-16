"""Convert source-grounded business facts to existing planning intents. No I/O."""

import json
import re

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
    fill_roster_reply,
    missing_roster_inputs,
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


def parse_facts(raw):
    data = document(raw)
    require(data.get("kind") in ("other", "onboard", "roster", "list", "clarify", "revoke_record"))
    return data


def evidence(value, source):
    require(isinstance(value, str) and value.strip() == value and value and value in source)


def number(value):
    require(type(value) in (str, int) and re.fullmatch("[1-9][0-9]*", str(value)))
    return int(value)


def missing_identity(f):
    return [field for field in ("username", "email") if not f.get(field)]


def identity_question(f):
    missing = missing_identity(f)
    if f["language"] == "en":
        return f"Please provide {f['name']}'s " + " and ".join(missing) + "."
    labels = {"username": "用户名", "email": "邮箱"}
    return f"请补充{f['name']}的" + "和".join(labels[k] for k in missing) + "。"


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


def fill_identity(f, values, answer):
    require(isinstance(values, dict) and values and values.keys() <= set(missing_identity(f)))
    require(all(isinstance(value, str) and value.strip() for value in values.values()))
    return {**f, **check_identity(values, answer)}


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
        dict(id=d, description=DIRECTORIES[d], depends_on=[], source_details={"fixed": {"directory": d}})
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


def fixed_plan(f):
    if "record_id" in f:
        return (
            [dict(command="DELETE /v2/permissions/{id}", description=f["label"],
                  params={"path": {"id": f["record_id"]}})],
            [dict(requirement=f["label"], verification_kind="state", steps=[1])],
        )
    if "directory" in f:
        label = DIRECTORIES[f["directory"]]
        return (
            [dict(command="GET /v2/" + label, description="查询 " + label, params={})],
            [dict(requirement="查询 " + label, verification_kind="query", steps=[1])],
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
        query(CHECK_MEMBER, f"按{field}查重，仅空结果继续，重复或无权限即停", search=f[field])
    for kind, key in ((ORG, "org"), (POSITION, "role")):
        ident, name = f[key]
        query(
            READ[kind],
            f"核对租户{f['tenant']}内{name}的编号及启用状态，缺失或不符即停",
            path={"id": number(ident)},
        )
    user = query(
        "MCP.membership.lookup_role",
        "核对本租户已有且启用的普通 User，非唯一匹配即停",
        query="User",
        response_format="json",
    )
    create = add(
        MEMBER,
        "创建普通人类成员，不设密码、不邀请，响应不明即停且不重试",
        full_name=f["name"],
        username=f["username"],
        email=f["email"],
    )
    member = f"$.steps[{create - 1}].response.id"
    grant = add(ASSIGN, "授予普通 User", member_id=member, role_id=user)
    activate = add("POST /v2/members/{id}/activate", "激活成员", path={"id": member})
    affiliation = add(
        "MCP.membership.assign_member_to_org",
        "添加单条组织归属 " + f["relation"],
        member_id=member,
        org_id=str(number(f["org"][0])),
        relation_type=f["relation"],
    )
    role = add(ASSIGN, "分配已有角色 " + f["role"][1], member_id=member, role_id=str(number(f["role"][0])))
    profile = add(READ[MEMBER], "核对姓名、用户名、邮箱、非虚拟和 active", member_id=member)
    orgs = add(
        READ[AFFILIATE], f"核对组织{f['org'][0]}有效归属 relation_type={f['relation']}", path={"id": member}
    )
    roles = add(
        READ[ASSIGN], f"核对 User 与角色{f['role'][0]}的分配和角色均启用且未过期", path={"id": member}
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
    require(set(f) == {"kind", "language", "company", "units", "posts", "people"})
    root = f["company"]
    evidence(root, source)
    for key, size in [("units", 4), ("posts", 4), ("people", 6)]:
        rows = f[key]
        require(isinstance(rows, list) and rows and all(isinstance(r, list) and len(r) == size for r in rows))
        if len({r[0] for r in rows}) != len(rows):
            raise MissingBatchInput("有同名对象，请分别提供唯一标识。")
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
        groups["成员建档"].append([who, username, email])
        groups["主要归属"].append([who, primary])
        groups["附加归属"].extend([[who, org] for org in extra])
        assignments.update((who, title) for title in titles)
    require(assignments == {(who, post) for who, post in groups["任职"] if who})
    intents = []
    for action in ("组织设置", "岗位设置", "成员建档", "主要归属", "附加归属", "任职"):
        if groups[action]:
            batch = dict(action=action, rows=canonical_rows(action, groups[action]))
            require(valid_batch_shape(batch))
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


def form(f):
    english = f["language"] == "en"
    header = (
        "Name | Primary | Additional | Positions | Username | Work Email"
        if english
        else "姓名 | 主归属 | 附加归属 | 全部任职 | 用户名 | 工作邮箱"
    )
    lines = [
        (
            "Please complete the missing fields and confirm the existing company ID for "
            if english
            else "请补齐空栏并确认已有公司编号，"
        )
        + f["company"]
        + " ____",
        "",
        header,
        "---|---|---|---|---|---",
    ]
    for name, login, email, primary, extra, titles in f["people"]:
        lines.append(
            " | ".join(
                v.replace("|", r"\|")
                for v in (
                    name,
                    primary,
                    ", ".join(extra) or "—",
                    ", ".join(titles),
                    login or "____",
                    email or "____",
                )
            )
        )
    return "\n".join(lines)


def table_reply(f, text):
    """Accept the filled form verbatim, never treat edits to known facts as blanks."""
    expected = form(f).splitlines()
    lines = text.strip().splitlines()
    prefix = expected[0].removesuffix("____")
    require(len(lines) == len(expected) and lines[0].startswith(prefix) and lines[1:4] == expected[1:4])
    members = []
    for original, line, person in zip(expected[4:], lines[4:], f["people"]):
        fixed, login, email = line.rsplit(" | ", 2)
        require(fixed == original.rsplit(" | ", 2)[0])
        members.append([person[0], login, email])
    return {"company_id": lines[0][len(prefix) :].strip(), "members": members}


def supplement(intents, f, text):
    data = document(text) if text.lstrip().startswith("{") else table_reply(f, text)
    require(set(data) == {"company_id", "members"})
    members = {}
    require(isinstance(data["members"], list))
    for row in data["members"]:
        require(isinstance(row, list) and len(row) == 3 and all(isinstance(v, str) for v in row))
        name, login, email = row
        require(login != "____" and login.strip() == login and re.fullmatch(r"[^\s@]+@[^\s@]+", email))
        require(name not in members and login and email)
        member_create_payload(login, email, full_name=name)
        members[name] = [login, email]
    require(set(members) == {row[0] for row in f["people"]})
    question = missing_roster_inputs([(i, []) for i in intents])
    fill_roster_reply(intents, question, ({f["company"]: str(number(data["company_id"]))}, members))
