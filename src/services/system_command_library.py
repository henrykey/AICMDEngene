"""Versioned system command publication in the existing command collections."""
from datetime import datetime, timedelta
import hashlib
import json
from uuid import uuid4
import logging

logger = logging.getLogger(__name__)

from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
import yaml

LIBRARY_ID = 'system:membership-openapi'
LIBRARY_NAME = 'membership-system-openapi'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def parse_openapi(document):
    from src.routers.command_sets import _extract_request_body_parameters, _extract_response_schema_from_openapi, _resolve_schema_ref
    if len(document.encode()) > 4 * 1024 * 1024:
        raise HTTPException(422, 'OpenAPI document exceeds 4 MiB')
    class UniqueKeyLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
            if len(keys) != len(set(keys)):
                raise yaml.YAMLError('Duplicate mapping keys')
            return super().construct_mapping(node, deep=deep)

    try:
        spec = yaml.load(document, Loader=UniqueKeyLoader)
    except (yaml.YAMLError, TypeError, RecursionError):
        raise HTTPException(422, 'Invalid OpenAPI YAML or JSON')
    if not isinstance(spec, dict) or not str(spec.get('openapi', '')).startswith('3.') or not isinstance(spec.get('paths'), dict):
        raise HTTPException(422, 'An OpenAPI 3 document with paths is required')

    def check_refs(value):
        if isinstance(value, dict):
            if '$ref' in value and (not isinstance(value['$ref'], str) or not _resolve_schema_ref(value['$ref'], spec)):
                raise HTTPException(422, 'Unresolved or external references must be bundled before import')
            for child in value.values():
                check_refs(child)
        elif isinstance(value, list):
            for child in value:
                check_refs(child)
    try:
        check_refs(spec)
    except RecursionError:
        raise HTTPException(422, 'Recursive YAML aliases are not supported')
    def referenced_components(value):
        # Keep a closed, lossless contract, including recursive schemas, without
        # copying unrelated API components into each command.
        components = {}
        seen = set()
        def visit(node):
            if isinstance(node, dict):
                ref = node.get('$ref')
                if ref and ref not in seen:
                    seen.add(ref)
                    target = _resolve_schema_ref(ref, spec)
                    parts = [part.replace('~1', '/').replace('~0', '~') for part in ref[2:].split('/')]
                    cursor = components
                    for part in parts[1:-1]:
                        cursor = cursor.setdefault(part, {})
                    cursor[parts[-1]] = target
                    visit(target)
                for child in node.values():
                    visit(child)
            elif isinstance(node, list):
                for child in node:
                    visit(child)
        visit(value)
        for requirement in value.get('security', spec.get('security', [])):
            for name in requirement:
                scheme = spec.get('components', {}).get('securitySchemes', {}).get(name)
                if not isinstance(scheme, dict):
                    raise HTTPException(422, 'Unresolved OpenAPI security scheme')
                components.setdefault('securitySchemes', {})[name] = scheme
                visit(scheme)
        return components

    commands = []
    try:
        for path, item in spec['paths'].items():
            if not isinstance(path, str) or not path.startswith('/') or not isinstance(item, dict):
                raise ValueError()
            if '$ref' in item:
                item = _resolve_schema_ref(item['$ref'], spec)
            for method, operation in item.items():
                if method not in ('get', 'post', 'put', 'patch', 'delete', 'options', 'head', 'trace'):
                    continue
                if not isinstance(operation, dict) or '$ref' in operation:
                    raise ValueError()
                parameters = {}
                for p in item.get('parameters', []) + operation.get('parameters', []):
                    p = _resolve_schema_ref(p['$ref'], spec) if '$ref' in p else p
                    parameters[(p['in'], p['name'])] = p
                operation = dict(operation, responses={str(k): v for k, v in operation.get('responses', {}).items()})
                available = operation.get('x-assistant-available', True)
                if type(available) is not bool:
                    raise ValueError()
                commands.append({
                    'command': f'{method.upper()} {path}',
                    'summary': operation.get('summary', f'{method.upper()} {path}'),
                    'description': '\n'.join(str(text) for text in (operation.get('description'), operation.get('x-implementation-notes')) if text),
                    # This system snapshot serves the current API, not legacy-profile routes.
                    'available': available and operation.get('x-spring-profile') != 'legacy',
                    'parameters': list(parameters.values()) + _extract_request_body_parameters(operation, spec),
                    'request_body': operation.get('requestBody'),
                    'responses': operation.get('responses', {}),
                    'components': referenced_components(operation),
                    'response_schema': _extract_response_schema_from_openapi(operation, method.upper(), spec),
                    'security': operation.get('security', spec.get('security', [])),
                    'tags': operation.get('tags', []),
                    'riskLevel': 'normal' if method in ('get', 'head', 'options') else 'high',
                })
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise HTTPException(422, 'Unsupported or invalid OpenAPI operation/schema')
    if not commands:
        raise HTTPException(422, 'OpenAPI contains no operations; empty replacement is not allowed')
    return sorted(commands, key=lambda c: c['command'])


def command_diff(old, new):
    def contract(c):
        return {k: v for k, v in c.items() if k not in ('_id', 'tenant_id', 'command_set_id', 'generation', 'docintel_external_id')}
    a = {c['command']: contract(c) for c in old}
    b = {c['command']: contract(c) for c in new}
    return {
        'added': sorted(b.keys() - a.keys()),
        'updated': sorted(k for k in a.keys() & b.keys() if a[k] != b[k]),
        'removed': sorted(a.keys() - b.keys()),
        'unchanged': sorted(k for k in a.keys() & b.keys() if a[k] == b[k]),
    }


class SystemCommandLibrary:
    def __init__(self, db, sync, mcp_registry=None):
        self.db, self.sync, self.mcp_registry = db, sync, mcp_registry

    async def state(self):
        return await self.db.command_sets.find_one({'_id': LIBRARY_ID, 'tenant_id': 0}) or {
            '_id': LIBRARY_ID, 'tenant_id': 0, 'name': LIBRARY_NAME, 'revision': 0,
            'sync_status': 'not_imported', 'command_count': 0,
        }

    async def commands(self, state):
        if not state.get('generation'):
            return []
        return [c async for c in self.db.commands.find({
            'command_set_id': LIBRARY_ID, 'tenant_id': 0, 'generation': state['generation'],
        })]

    def import_commands(self, document):
        from src.services.command_document_builder import CommandDocumentBuilder
        commands = [dict(command, source_type='command') for command in parse_openapi(document)]
        membership = self.mcp_registry.get_mcp('membership') if self.mcp_registry else None
        if membership:
            builder = CommandDocumentBuilder()
            for tool in membership.get_info().get('tools', []):
                base = builder.build_from_mcp_tool('membership', tool, 'system', {}, tenant_id=0)
                schema = tool.get('inputSchema', {})
                parameters = [dict(p, schema=schema.get('properties', {}).get(p['name'], {})) for p in base['parameters']]
                tags = base['tags']
                read_only = bool({'lookup', 'list', 'tree', 'visualization'}.intersection(tags)) and not {'create', 'update', 'delete', 'write', 'assignment', 'admin', 'security'}.intersection(tags)
                commands.append({'command': base['command'], 'summary': base['summary'],
                                 'description': base['description'], 'parameters': parameters,
                                 'input_schema': schema, 'output_description': tool.get('output_description', ''),
                                 'use_cases': tool.get('use_cases', []), 'source_type': 'mcp_tool', 'tags': tags,
                                 'examples': base['examples'], 'riskLevel': 'normal' if read_only else 'high'})
        return sorted(commands, key=lambda command: command['command'])

    async def preview(self, document):
        commands = self.import_commands(document)
        state = await self.state()
        return {'revision': state['revision'], 'source_hash': digest(commands),
                'command_count': len(commands), 'openapi_count': sum(c['source_type'] == 'command' for c in commands),
                'mcp_count': sum(c['source_type'] == 'mcp_tool' for c in commands), 'diff': command_diff(await self.commands(state), commands)}

    async def publish(self, document, revision, source_hash, actor):
        commands = self.import_commands(document)
        if digest(commands) != source_hash:
            raise HTTPException(409, 'Document changed; preview again')
        state = await self.state()
        if state['revision'] != revision:
            raise HTTPException(409, 'Library changed; preview again')
        if state.get('sync_lease_until', datetime.min) > datetime.utcnow():
            raise HTTPException(409, 'DocIntel synchronization is in progress')
        if state.get('source_hash') == source_hash:
            return self.public_state(state)
        generation = uuid4().hex
        docs = []
        for command in commands:
            identity = digest([LIBRARY_ID, command['command']])
            docs.append(dict(command, _id=f'{generation}:{identity}', tenant_id=0,
                             command_set_id=LIBRARY_ID, generation=generation,
                             docintel_external_id=f'command:0:{identity}'))
        pending_deletes = state.get('pending_deletes', [])
        # Stage a complete generation; readers switch through a single compare-and-set.
        await self.db.commands.insert_many(docs)
        changes = dict(name=LIBRARY_NAME, tenant_id=0, source_type='openapi', revision=revision + 1,
                       source_hash=source_hash, generation=generation, command_count=len(docs),
                       sync_status='pending', pending_deletes=pending_deletes, updated_at=datetime.utcnow(),
                       updated_by=actor['member_id'])
        try:
            result = await self.db.command_sets.update_one(
                {'_id': LIBRARY_ID, 'revision': revision,
                 '$or': [{'sync_lease_until': {'$exists': False}}, {'sync_lease_until': {'$lte': datetime.utcnow()}}]},
                {'$set': changes}, upsert=revision == 0)
            if not result.matched_count and not result.upserted_id:
                raise HTTPException(409, 'Library changed; preview again')
        except (DuplicateKeyError, HTTPException) as error:
            await self.db.commands.delete_many({'command_set_id': LIBRARY_ID, 'tenant_id': 0, 'generation': generation})
            raise HTTPException(409, 'Library changed; preview again') from error
        return self.public_state(await self.state())

    @staticmethod
    def public_state(state):
        return {k: state[k] for k in ('tenant_id', 'name', 'revision', 'source_hash', 'command_count', 'sync_status', 'updated_at', 'synced_at') if k in state}

    async def synchronize(self, actor):
        if self.sync is None:
            raise HTTPException(503, 'DocIntel synchronization is not configured')
        owner = uuid4().hex
        state = await self.db.command_sets.find_one_and_update(
            {'_id': LIBRARY_ID, 'tenant_id': 0, 'generation': {'$exists': True},
             '$or': [{'sync_lease_until': {'$exists': False}}, {'sync_lease_until': {'$lte': datetime.utcnow()}}]},
            {'$set': {'sync_status': 'syncing', 'sync_owner': owner,
                      'sync_lease_until': datetime.utcnow() + timedelta(minutes=10)}},
            return_document=ReturnDocument.AFTER)
        if state is None:
            raise HTTPException(409, 'Import a library first, or wait for the active synchronization')
        lock = {'_id': LIBRARY_ID, 'sync_owner': owner, 'revision': state['revision']}
        publication_started = False
        try:
            docs = await self.commands(state)
            if len(docs) != state['command_count']:
                raise RuntimeError('Incomplete local command generation')
            docs = [dict(doc, docintel_external_id=f"{doc['docintel_external_id']}:{owner}",
                         library_publication=owner, library_revision=state['revision'],
                         library_source_hash=state['source_hash']) for doc in docs]
            # Persist every attempted external identity before writing it. A crashed/failed
            # attempt can then be retired by the next successful publication.
            retired = sorted(set(state.get('pending_deletes', [])) | set(state.get('docintel_document_ids', [])))
            recorded = await self.db.command_sets.update_one(lock, {'$set': {
                'pending_deletes': retired, 'docintel_document_ids': [doc['docintel_external_id'] for doc in docs]}})
            if not recorded.matched_count:
                raise RuntimeError('Synchronization ownership changed')
            await self.sync.begin_system_publication(owner, state['revision'], state['source_hash'], len(docs),
                                                     user_id=actor['member_id'], auth_token=actor['token'])
            publication_started = True
            # Batch calls stay within the existing DocIntel endpoint and remain retryable.
            for offset in range(0, len(docs), 20):
                if not (await self.db.command_sets.update_one(lock, {'$set': {'sync_lease_until': datetime.utcnow() + timedelta(minutes=10)}})).matched_count:
                    raise RuntimeError('Synchronization ownership changed')
                if offset:
                    await self.sync.begin_system_publication(owner, state['revision'], state['source_hash'], len(docs),
                                                             user_id=actor['member_id'], auth_token=actor['token'])
                count = await self.sync.sync_commands_with_auth(docs[offset:offset + 20], LIBRARY_NAME,
                                                              user_id=actor['member_id'], auth_token=actor['token'])
                if count != len(docs[offset:offset + 20]):
                    raise RuntimeError('Incomplete DocIntel synchronization')
            for offset in range(0, len(retired), 20):
                if not (await self.db.command_sets.update_one(lock, {'$set': {'sync_lease_until': datetime.utcnow() + timedelta(minutes=10)}})).matched_count:
                    raise RuntimeError('Synchronization ownership changed')
                await self.sync.begin_system_publication(owner, state['revision'], state['source_hash'], len(docs),
                                                         user_id=actor['member_id'], auth_token=actor['token'])
                await self.sync.delete_commands_with_auth(0, retired[offset:offset + 20], user_id=actor['member_id'], auth_token=actor['token'])
            await self.sync.finish_system_publication(owner, True, user_id=actor['member_id'], auth_token=actor['token'])
            await self.db.commands.delete_many({'command_set_id': LIBRARY_ID, 'tenant_id': 0, 'generation': {'$ne': state['generation']}})
            await self.db.command_sets.update_one(lock, {'$set': {'sync_status': 'synced', 'synced_at': datetime.utcnow(), 'publication_id': owner, 'pending_deletes': []},
                                                        '$unset': {'sync_owner': '', 'sync_lease_until': ''}})
        except Exception:
            if publication_started:
                try:
                    await self.sync.finish_system_publication(owner, False, user_id=actor['member_id'], auth_token=actor['token'])
                except Exception:
                    logger.warning('System command publication failure could not be acknowledged (revision=%s)', state['revision'])
            await self.db.command_sets.update_one(lock, {'$set': {'sync_status': 'failed'}, '$unset': {'sync_owner': '', 'sync_lease_until': ''}})
            raise HTTPException(502, 'DocIntel synchronization failed; retry synchronization without reimporting')
        return self.public_state(await self.state())
