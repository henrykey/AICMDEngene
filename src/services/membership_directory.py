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
