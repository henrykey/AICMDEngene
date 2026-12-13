"""Trusted Membership identity for business planning and execution APIs."""
from fastapi import HTTPException, Request

from src.core.config import settings
from src.mcp.auth_jwt import JWTAuthConfig, MCPJWTAuth
from src.utils.request_auth import extract_bearer_token


async def require_execution_actor(request: Request):
    if any(len(request.headers.getlist(header)) > 1
           for header in ('Authorization', 'X-Tenant-ID', 'X-User-ID')):
        raise HTTPException(403, 'Duplicate identity headers are not allowed')
    token = extract_bearer_token(request)
    if not token:
        raise HTTPException(401, 'Authentication required')
    claims = await MCPJWTAuth(JWTAuthConfig(settings.membership_service_url)).validate_token(token)
    tenant, member = claims.get('tenant_id'), claims.get('member_id')
    if claims.get('valid') is not True or any(
        not isinstance(value, int) or isinstance(value, bool) or value <= 0
        for value in (tenant, member)
    ):
        raise HTTPException(403, 'Verified business tenant and member required')
    for header, value in (('X-Tenant-ID', tenant), ('X-User-ID', member)):
        supplied = request.headers.get(header)
        if supplied is not None and supplied != str(value):
            raise HTTPException(403, 'Request identity does not match authenticated identity')
    return {'tenant_id': tenant, 'member_id': str(member), 'token': token}


def require_matching_token(body_token, actor):
    if body_token is not None and body_token != actor['token']:
        raise HTTPException(403, 'Body credential does not match authenticated identity')
    return actor['token']
