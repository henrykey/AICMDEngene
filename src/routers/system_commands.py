from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
import httpx
from src.core.config import settings
from src.mcp.auth_jwt import MCPJWTAuth, JWTAuthConfig
from src.utils.request_auth import extract_bearer_token
from src.services.system_command_library import SystemCommandLibrary

router = APIRouter()


async def require_system_root(request: Request):
    token = extract_bearer_token(request)
    if not token:
        raise HTTPException(401, 'Authentication required')
    claims = await MCPJWTAuth(JWTAuthConfig(settings.membership_service_url)).validate_token(token)
    member = claims.get('member_id')
    if claims.get('valid') is not True or claims.get('is_super_admin') is not True or not isinstance(member, int) or isinstance(member, bool) or member <= 0:
        raise HTTPException(403, 'Platform root access required')
    return {'member_id': str(member), 'token': token}


def library(request: Request):
    return SystemCommandLibrary(request.app.mongodb, getattr(request.app, 'docintel_command_sync', None),
                                getattr(request.app, 'mcp_registry', None))


class ImportDocument(BaseModel):
    document: str = Field(min_length=1)


class PublishDocument(ImportDocument):
    revision: int = Field(ge=0)
    source_hash: str = Field(pattern=r'^[0-9a-f]{64}$')


@router.get('/system/library')
async def get_library(service=Depends(library), actor=Depends(require_system_root)):
    return service.public_state(await service.state())


@router.post('/system/openapi/preview')
async def preview(body: ImportDocument, service=Depends(library), actor=Depends(require_system_root)):
    return await service.preview(body.document)


@router.post('/system/openapi/apply')
async def publish(body: PublishDocument, service=Depends(library), actor=Depends(require_system_root)):
    return await service.publish(body.document, body.revision, body.source_hash, actor)


@router.post('/system/sync')
async def sync(service=Depends(library), actor=Depends(require_system_root)):
    return await service.synchronize(actor)


class EnabledRequest(BaseModel):
    enabled: bool


@router.get('/system/publication')
async def publication(service=Depends(library), actor=Depends(require_system_root)):
    if service.sync is None:
        raise HTTPException(503, 'DocIntel synchronization is not configured')
    try:
        return await service.sync.system_publication_status(user_id=actor['member_id'], auth_token=actor['token'])
    except httpx.HTTPError:
        raise HTTPException(502, 'DocIntel publication status is unavailable')


@router.put('/system/enabled')
async def set_enabled(body: EnabledRequest, service=Depends(library), actor=Depends(require_system_root)):
    if service.sync is None:
        raise HTTPException(503, 'DocIntel synchronization is not configured')
    try:
        return await service.sync.set_system_library_enabled(body.enabled, user_id=actor['member_id'], auth_token=actor['token'])
    except httpx.HTTPError:
        raise HTTPException(502, 'Could not update system command availability')
