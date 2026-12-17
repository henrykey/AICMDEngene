"""Bounded, complete Membership directory reads shared by lookup and verification."""


class DirectoryIncomplete(Exception):
    pass


async def read_directory(client, command, auth_token, tenant_id, query=None, key='data', page_size=100, max_pages=20):
    seen, total = {}, None
    for page in range(1, max_pages + 1):
        response = await client.execute(command=command,
            params={'query': {**(query or {}), 'page': page, 'page_size': page_size, 'limit': page_size}},
            auth_token=auth_token, tenant_id=tenant_id)
        rows = response.get('data', response.get(key)) if isinstance(response, dict) else None
        meta = response.get('meta') if isinstance(response, dict) else None
        reported = meta.get('total') if isinstance(meta, dict) else None
        if not isinstance(rows, list) or isinstance(reported, bool) or not isinstance(reported, int) or reported < 0:
            raise DirectoryIncomplete('Directory has no readable total')
        if total is not None and reported != total:
            raise DirectoryIncomplete('Directory changed during pagination')
        total, fresh = reported, 0
        for item in rows:
            if not isinstance(item, dict) or item.get('id') is None:
                raise DirectoryIncomplete('Directory contains an invalid identity')
            identifier = item['id']
            if identifier in seen and seen[identifier] != item:
                raise DirectoryIncomplete('Directory identity changed during pagination')
            if identifier not in seen:
                seen[identifier], fresh = item, fresh + 1
        if len(seen) == total:
            return list(seen.values())
        if len(seen) > total or not fresh:
            raise DirectoryIncomplete('Directory cannot be read completely')
    raise DirectoryIncomplete('Directory page budget exhausted')


def company_paths(rows, tenant_id, company, scope):
    """Return business paths only. The management container is never a business parent."""
    by_id = {}
    for row in rows:
        key = row['id']
        if (type(key) is not int or key <= 0 or key in by_id or type(row['tenantId']) is not int
                or row['tenantId'] != tenant_id or row['isTenant'] is not (key == tenant_id)
                or not isinstance(row['name'], str) or not row['name'] or 'parentId' not in row
                or (row['parentId'] is not None and type(row['parentId']) is not int)):
            raise DirectoryIncomplete('Invalid organization identity')
        by_id[key] = row
    manager = by_id.get(tenant_id)
    if not manager or manager['type'] not in ('tenant', 'company', 'container') or manager['parentId'] is not None:
        raise DirectoryIncomplete('Unknown tree mode')
    if manager['active'] is not True or manager.get('status') == 'inactive':
        return [], ['inactive']

    options, issues = [], []
    for target in rows:
        if company is None:
            if target['type'] not in ('company', 'tenant'):
                continue
        elif target['name'] != company:
            continue
        node, seen, path = target, set(), []
        while node and node['id'] not in seen:
            seen.add(node['id'])
            path.append(node['name'])
            if node['active'] is not True or node.get('status') == 'inactive':
                issues.append('inactive')
                break
            if (node.get('isTemporary') or node['id'] >= 999999
                    or node['type'] in ('system', 'system_inactive', 'container')
                    or (node is target and node is not manager and node['type'] != 'company')
                    or (node is not manager and node['type'] == 'tenant')):
                issues.append('type')
                break
            if node['parentId'] is None:
                if node is not manager and (manager['type'] != 'container' or node['type'] != 'company'):
                    issues.append('hierarchy')
                    break
                kind = 'subsidiary' if len(path) > 1 else ('tenant' if target is manager else 'independent')
                parent = scope.get('parent')
                if (scope.get('kind', 'any') not in ('any', kind)
                        or (parent and (len(path) < 2 or path[1] != parent))):
                    issues.append('hierarchy')
                else:
                    options.append((target['id'], path[::-1]))
                break
            node = by_id.get(node['parentId'])
            if node is manager and manager['type'] == 'container':
                node = None
        else:
            issues.append('hierarchy')
    return options, issues
