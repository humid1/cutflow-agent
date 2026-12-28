"""Local planning API prototype. Do not expose it to untrusted networks."""
from pathlib import Path
from urllib.parse import urlsplit
import os
import re
import sqlite3
import sys
import uuid

from fastapi import FastAPI, HTTPException, Header, Request, Query, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'packages' / 'planner'))
from planner import Sentence, select, validate_sentences, diagnose_empty
from local_reranker import configured as configured_reranker
from edit import EditError, build_edit, keyword_matches
from apps.api.auth_store import AuthStore, LoginRateLimited
from apps.api.client_source import parse_trusted_proxies, resolve_client_source
from apps.api.guarded_media import GuardedMediaResponse
from apps.api.local_revisions import LocalRevisions, Conflict
from apps.api.local_uploads import LocalUploads, UploadError, MAX_CHUNK
from apps.api.local_jobs import LocalJobs
from apps.api.instance_identity import InstanceError, components as instance_components, verify_expected
from workers.media.probe import probe as probe_media, MediaError, media_error_detail
from workers.media.render_profile import RENDER_VERSION, LEGACY_RETRY_RENDER_VERSIONS
from workers.media.revision_render import revision_srt

SESSION_COOKIE = 'cutflow_session'
CSRF_COOKIE = 'cutflow_csrf'

app = FastAPI(title='CutFlow local planning prototype')
_instance_items = instance_components(
    *(Path(os.environ[name]) if os.getenv(name) else None for name in
      ('CUTFLOW_LOCAL_DB', 'CUTFLOW_JOBS_DB', 'CUTFLOW_UPLOAD_DIR', 'CUTFLOW_ARTIFACT_DIR', 'CUTFLOW_AUTH_DB')))
_instance_id = os.getenv('CUTFLOW_INSTANCE_ID')
_instance_recovery_id = os.getenv('CUTFLOW_RECOVERY_ID')
_instance_auth_configured = bool(os.getenv('CUTFLOW_AUTH_DB'))
if _instance_items:
    try:
        verify_expected(_instance_items, _instance_id, _instance_recovery_id, _instance_auth_configured)
    except InstanceError as exc:
        raise RuntimeError(f'Local instance storage check failed: {exc}') from None
app.state.revisions = LocalRevisions(Path(os.environ['CUTFLOW_LOCAL_DB'])) if os.getenv('CUTFLOW_LOCAL_DB') else None
app.state.uploads = LocalUploads(Path(os.environ['CUTFLOW_UPLOAD_DIR'])) if os.getenv('CUTFLOW_UPLOAD_DIR') else None
app.state.jobs = LocalJobs(Path(os.environ['CUTFLOW_JOBS_DB'])) if os.getenv('CUTFLOW_JOBS_DB') else None
app.state.auth = AuthStore(Path(os.environ['CUTFLOW_AUTH_DB'])) if os.getenv('CUTFLOW_AUTH_DB') else None
app.state.model = Path(os.environ['CUTFLOW_MODEL_DIR']).resolve() if os.getenv('CUTFLOW_MODEL_DIR') else None
app.state.artifact_dir = Path(os.environ['CUTFLOW_ARTIFACT_DIR']).resolve() if os.getenv('CUTFLOW_ARTIFACT_DIR') else None
app.state.trusted_proxies = parse_trusted_proxies(os.getenv('CUTFLOW_TRUSTED_PROXIES'))
COOKIE_SECURE = os.getenv('CUTFLOW_COOKIE_SECURE', '').lower() in ('1', 'true', 'yes')


def error_detail(request: Request, detail, default_code: str = 'REQUEST_FAILED'):
    trace_id = getattr(request.state, 'trace_id', None)
    if isinstance(detail, dict):
        result = dict(detail)
        result.setdefault('message', '请求失败，请检查后重试。')
    elif isinstance(detail, list):
        result = {'code': 'VALIDATION_ERROR', 'message': '请求参数无效。',
                  'errors': jsonable_encoder(detail)}
    else:
        result = {'code': default_code, 'message': str(detail) if detail else '请求失败，请检查后重试。'}
    if trace_id is not None:
        result['traceId'] = trace_id
    return result


def error_response(request: Request, status: int, detail, default_code: str = 'REQUEST_FAILED', headers=None):
    return JSONResponse(status_code=status, content={'detail': error_detail(request, detail, default_code)},
                        headers=headers)


@app.middleware('http')
async def fence_expired_projects(request: Request, call_next):
    if request.url.path.startswith('/api/local/') and app.state.revisions is not None:
        try:
            await run_in_threadpool(app.state.revisions.expire_due)
        except Exception:
            return error_response(request, 503, 'Project lifecycle storage unavailable', 'PROJECT_LIFECYCLE_UNAVAILABLE')
    return await call_next(request)


@app.middleware('http')
async def authenticate_local_requests(request: Request, call_next):
    """Require an active session cookie and CSRF header when auth storage is configured."""
    path = request.url.path
    if not path.startswith('/api/local/'):
        return await call_next(request)
    expected_account = request.headers.get('x-cutflow-expected-account')
    if app.state.auth is None:
        if not (path == '/api/local/session' and request.method in ('GET', 'POST')) and expected_account not in (None, 'local'):
            return error_response(request, 409, {'code': 'SESSION_CHANGED'},
                                  headers={'X-Cutflow-Session-Changed': '1', 'Cache-Control': 'no-store'})
        return await call_next(request)
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        origin = request.headers.get('origin')
        if origin:
            try:
                parsed = urlsplit(origin)
                same_origin = (parsed.scheme == request.url.scheme and
                               parsed.netloc == request.headers.get('host', '') and
                               not parsed.path and not parsed.query and not parsed.fragment and
                               parsed.username is None and parsed.password is None)
            except ValueError:
                same_origin = False
            if not same_origin:
                return error_response(request, 403, {'code': 'ORIGIN_MISMATCH'})
    if path == '/api/local/session' and request.method in ('GET', 'POST'):
        if request.method == 'POST' and request.headers.get('x-cutflow-login') != '1':
            return error_response(request, 403, {'code': 'LOGIN_HEADER_REQUIRED'})
        return await call_next(request)
    token = request.cookies.get(SESSION_COOKIE)
    account = await run_in_threadpool(app.state.auth.authenticate, token) if token else None
    if account is None:
        return error_response(request, 401, {'code': 'UNAUTHENTICATED'})
    if expected_account is not None and expected_account != account:
        return error_response(request, 409, {'code': 'SESSION_CHANGED'},
                              headers={'X-Cutflow-Session-Changed': '1', 'Cache-Control': 'no-store'})
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        csrf = request.headers.get('x-cutflow-csrf', '')
        verified = await run_in_threadpool(app.state.auth.authenticate, token, csrf, True)
        if verified is None:
            return error_response(request, 403, {'code': 'CSRF_FAILED'})
    request.state.account_id = account
    response = await call_next(request)
    response.headers['X-Cutflow-Account'] = account
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.middleware('http')
async def attach_trace_id(request: Request, call_next):
    trace_id = uuid.uuid4().hex
    request.state.trace_id = trace_id
    response = await call_next(request)
    response.headers['X-Trace-Id'] = trace_id
    return response


@app.middleware('http')
async def verify_local_instance(request: Request, call_next):
    if request.url.path.startswith('/api/local/') and _instance_items:
        try:
            if _instance_auth_configured and app.state.auth is None:
                raise InstanceError('INSTANCE_AUTH_UNAVAILABLE')
            await run_in_threadpool(verify_expected, _instance_items, _instance_id, _instance_recovery_id, _instance_auth_configured)
        except (InstanceError, OSError):
            return error_response(request, 503, 'Local instance storage unavailable', 'INSTANCE_STORAGE_UNAVAILABLE')
    return await call_next(request)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    default_code = 'SERVER_ERROR' if exc.status_code >= 500 else 'REQUEST_FAILED'
    return error_response(request, exc.status_code, exc.detail, default_code, getattr(exc, 'headers', None))


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return error_response(request, 422, exc.errors(), 'VALIDATION_ERROR')


class TranscriptSentence(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    startMs: int = Field(ge=0)
    endMs: int = Field(gt=0)
    text: str = Field(min_length=1, max_length=5000)


class PlanRequest(BaseModel):
    topic: str = Field(min_length=1, max_length=200)
    targetSec: int = 45
    requiredKeyword: str = Field(default='', max_length=200)
    useLocalModel: bool = False
    sentences: list[TranscriptSentence] = Field(max_length=2000)


class Caption(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    startMs: int = Field(ge=0)
    endMs: int = Field(gt=0)
    text: str = Field(max_length=5000)


class CaptionOverride(BaseModel):
    cueId: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=100)


class EditRequest(BaseModel):
    durationMs: int = Field(gt=0)
    firstSentenceId: str
    lastSentenceId: str
    requiredKeyword: str = Field(default='', max_length=200)
    layout: str = 'contain'
    style: str = Field(default='standard', max_length=20)
    highlightWords: list[str] = Field(default_factory=list, max_length=20)
    sentences: list[TranscriptSentence] = Field(max_length=2000)
    cues: list[Caption] = Field(max_length=5000)
    captionOverrides: list[CaptionOverride] = Field(default_factory=list, max_length=5000)


class KeywordCheckRequest(BaseModel):
    firstSentenceId: str = Field(min_length=1, max_length=100)
    lastSentenceId: str = Field(min_length=1, max_length=100)
    requiredKeyword: str = Field(default='', max_length=200)
    sentences: list[TranscriptSentence] = Field(min_length=1, max_length=2000)


class LocalProjectRequest(BaseModel):
    durationMs: int = Field(gt=0)
    uploadId: str | None = None
    topic: str = Field(default='', max_length=200)
    targetSec: int = 45
    requiredKeyword: str = Field(default='', max_length=200)
    sentences: list[TranscriptSentence] = Field(min_length=1, max_length=2000)
    cues: list[Caption] = Field(max_length=5000)


class LocalRevisionRequest(BaseModel):
    intentId: str
    baseRevision: int = Field(ge=0)
    firstSentenceId: str
    lastSentenceId: str
    layout: str = 'contain'
    style: str = Field(default='standard', max_length=20)
    highlightWords: list[str] = Field(default_factory=list, max_length=20)
    captionOverrides: list[CaptionOverride] = Field(default_factory=list, max_length=5000)


class LocalRestoreRequest(BaseModel):
    intentId: str
    baseRevision: int = Field(ge=0)
    targetRevision: int = Field(gt=0)


class LocalIntentRequest(BaseModel):
    baseIntentId: str = Field(min_length=1, max_length=128)
    topic: str = Field(min_length=1, max_length=200)
    targetSec: int
    requiredKeyword: str = Field(default='', max_length=200)


class LocalUploadRequest(BaseModel):
    size: int = Field(gt=0, le=1024 ** 3)
    sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    joinExisting: bool = Field(default=False, strict=True)


class LocalAnalysisRequest(BaseModel):
    uploadId: str
    topic: str = Field(min_length=1, max_length=200)
    targetSec: int = 45
    requiredKeyword: str = Field(default='', max_length=200)
    useLocalModel: bool = False


class LocalPreviewRequest(BaseModel):
    intentId: str
    revision: int = Field(gt=0)


class LocalRetryRequest(BaseModel):
    confirmed: bool = False
    previewJobId: str | None = Field(default=None, min_length=1, max_length=128)


class LocalExportRequest(LocalPreviewRequest):
    previewJobId: str
    confirmed: bool


def job_store() -> LocalJobs:
    if app.state.jobs is None:
        raise HTTPException(status_code=503, detail='Local job storage is not configured')
    return app.state.jobs


def upload_store() -> LocalUploads:
    if app.state.uploads is None:
        raise HTTPException(status_code=503, detail='Local upload storage is not configured')
    return app.state.uploads


def conflict_http_error(exc: Conflict) -> HTTPException:
    code = str(exc)
    status = 404 if code in ('PROJECT_NOT_FOUND', 'REVISION_NOT_FOUND') else 409
    return HTTPException(status_code=status, detail={'code': code})


def upload_http_error(exc: UploadError) -> HTTPException:
    code = str(exc)
    status = {'NOT_FOUND': 404, 'EXPIRED': 410, 'UPLOAD_DISCARDED': 410, 'DISCARD_PENDING': 503,
              'OFFSET_CONFLICT': 409, 'UPLOAD_CLOSED': 409, 'IDEMPOTENCY_CONFLICT': 409,
              'PREFIX_CORRUPT': 409, 'INTEGRITY_STATE_INVALID': 409, 'DATA_MISSING': 409,
              'INCOMPLETE': 409, 'DIGEST_MISMATCH': 422, 'SIZE_EXCEEDED': 413}.get(code, 422)
    return HTTPException(status_code=status, detail={'code': code})


def revision_store() -> LocalRevisions:
    if app.state.revisions is None:
        raise HTTPException(status_code=503, detail='Local revision storage is not configured')
    return app.state.revisions


def auth_store() -> AuthStore:
    if app.state.auth is None:
        raise HTTPException(status_code=503, detail='Local auth storage is not configured')
    return app.state.auth


def owner_of(request: Request) -> str | None:
    """Account id from the verified session, or None for the legacy local mode."""
    return getattr(request.state, 'account_id', None)


def trace_id_of(request: Request) -> str | None:
    return getattr(request.state, 'trace_id', None)


class LocalSessionRequest(BaseModel):
    invitation: str = Field(min_length=1, max_length=200)


@app.get('/api/local/session')
def get_local_session(request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    if app.state.auth is None:
        return {'authRequired': False, 'authenticated': False}
    token = request.cookies.get(SESSION_COOKIE)
    account = app.state.auth.authenticate(token) if token else None
    result = {'authRequired': True, 'authenticated': account is not None}
    if account is not None:
        result['accountId'] = account
    return result


@app.post('/api/local/session')
def create_local_session(body: LocalSessionRequest, request: Request, response: Response):
    store = auth_store()
    try:
        peer = request.client.host if request.client else None
        source = resolve_client_source(peer, request.headers.get('x-forwarded-for'), app.state.trusted_proxies)
        session = store.redeem_invitation(body.invitation, previous_session=request.cookies.get(SESSION_COOKIE),
                                          enforce_rate_limit=True, source=source)
    except LoginRateLimited as exc:
        raise HTTPException(status_code=429, detail={'code': 'LOGIN_RATE_LIMITED'},
                            headers={'Retry-After': str(exc.retry_after)}) from exc
    if session is None:
        raise HTTPException(status_code=401, detail={'code': 'INVALID_INVITATION'})
    max_age = 7 * 24 * 60 * 60
    response.headers['Cache-Control'] = 'no-store'
    response.set_cookie(SESSION_COOKIE, session['sessionToken'], max_age=max_age,
                        httponly=True, samesite='strict', secure=COOKIE_SECURE, path='/')
    # Readable by same-origin scripts only; verified against the session's stored hash.
    response.set_cookie(CSRF_COOKIE, session['csrfToken'], max_age=max_age,
                        httponly=False, samesite='strict', secure=COOKIE_SECURE, path='/')
    return {'accountId': session['accountId'], 'csrfToken': session['csrfToken'], 'expiresAt': session['expiresAt']}


@app.delete('/api/local/session', status_code=204)
def delete_local_session(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token and app.state.auth is not None:
        app.state.auth.revoke_session(token)
    response = Response(status_code=204)
    response.delete_cookie(SESSION_COOKIE, path='/')
    response.delete_cookie(CSRF_COOKIE, path='/')
    return response


def require_available_upload(upload_id: str) -> None:
    if app.state.revisions is not None and app.state.revisions.upload_retiring(upload_id):
        raise HTTPException(status_code=404, detail='Upload not found')


def media_session_active(request: Request, owner_id: str | None) -> bool:
    if _instance_items:
        try:
            if _instance_auth_configured and app.state.auth is None:
                return False
            verify_expected(_instance_items, _instance_id, _instance_recovery_id, _instance_auth_configured)
        except (InstanceError, OSError):
            return False
    store = app.state.auth
    if store is None:
        return owner_id is None
    token = request.cookies.get(SESSION_COOKIE)
    return owner_id is not None and token is not None and store.authenticate(token) == owner_id


def accessible_job(job_id: str, owner_id: str | None = None) -> dict:
    store = job_store()
    try:
        scope = store.access_scope(job_id, owner_id)
        if scope is None:
            raise HTTPException(status_code=404, detail='Job not found')
        if scope['projectIds']:
            revisions = revision_store()
            if any(not revisions.project_active(project_id, owner_id) for project_id in scope['projectIds']):
                raise HTTPException(status_code=404, detail='Job not found')
        if scope['uploadId']:
            require_available_upload(scope['uploadId'])
            if owner_id is not None and not upload_store().owned_by(scope['uploadId'], owner_id):
                raise HTTPException(status_code=404, detail='Job not found')
        job = store.get(job_id, owner_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail='Job not found') from None
    if job is None:
        raise HTTPException(status_code=404, detail='Job not found')
    return job


@app.get('/health')
def health():
    return {'status': 'ok'}


@app.get('/api/local/capabilities')
def local_capabilities():
    return {'rerankConfigured': configured_reranker() is not None}


@app.post('/api/local/plan')
def plan(request: PlanRequest):
    try:
        sentences = [Sentence(s.id, s.startMs, s.endMs, s.text) for s in request.sentences]
        ranker = configured_reranker() if request.useLocalModel else None
        reorder = (ranker.rank if ranker is not None else lambda _: None) if request.useLocalModel else None
        ranking = {}
        candidates = select(sentences, request.topic, request.targetSec, request.requiredKeyword, reorder=reorder, ranking_info=ranking)
        return {'candidates': candidates, 'diagnostics': None if candidates else diagnose_empty(sentences, request.topic, request.requiredKeyword),
                'ranking': ranking}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post('/api/local/edit/validate')
def validate_edit(request: EditRequest):
    try:
        sentences = [Sentence(s.id, s.startMs, s.endMs, s.text) for s in request.sentences]
        return build_edit(sentences, [cue.model_dump() for cue in request.cues], request.durationMs,
                          request.firstSentenceId, request.lastSentenceId, request.requiredKeyword,
                          [override.model_dump() for override in request.captionOverrides], request.layout,
                          request.style, request.highlightWords)
    except EditError as exc:
        raise HTTPException(status_code=422, detail={'code': exc.code, 'message': str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={'code': 'INVALID_TRANSCRIPT', 'message': str(exc)}) from exc


@app.post('/api/local/edit/keyword-check')
def check_edit_keyword(request: KeywordCheckRequest):
    sentences = [Sentence(s.id, s.startMs, s.endMs, s.text) for s in request.sentences]
    try:
        validate_sentences(sentences)
        positions = {sentence.id: index for index, sentence in enumerate(sentences)}
        first, last = positions[request.firstSentenceId], positions[request.lastSentenceId]
        if first > last:
            raise ValueError('Invalid range')
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail={'code': 'INVALID_RANGE', 'message': '请检查转写和首尾句。'}) from exc
    return {'matched': keyword_matches(sentences[first:last + 1], request.requiredKeyword)}


@app.post('/api/local/projects', status_code=201)
def create_local_project(http_request: Request, request: LocalProjectRequest, idempotency_key: str = Header(min_length=1, max_length=128)):
    try:
        if request.targetSec not in (30, 45, 60):
            raise ValueError('Unsupported target duration')
        sentences = [Sentence(s.id, s.startMs, s.endMs, s.text) for s in request.sentences]
        validate_sentences(sentences)
        if any(s.end_ms > request.durationMs for s in sentences):
            raise ValueError('Transcript exceeds duration')
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        owner = owner_of(http_request)
        if request.uploadId is not None:
            require_available_upload(request.uploadId)
            source = upload_store().completed_path(request.uploadId, owner)
            metadata = probe_media(source)
            if request.durationMs > metadata['durationMs']:
                raise ValueError('Transcript duration exceeds uploaded media')
        return revision_store().create([s.model_dump() for s in request.sentences],
                                       [cue.model_dump() for cue in request.cues], request.durationMs,
                                       request.requiredKeyword, idempotency_key, request.topic, request.targetSec, request.uploadId, owner)
    except UploadError as exc:
        raise upload_http_error(exc) from exc
    except MediaError as exc:
        raise HTTPException(status_code=422, detail=media_error_detail(exc)) from exc
    except Conflict as exc:
        raise conflict_http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get('/api/local/projects')
def list_local_projects(http_request: Request, limit: int = Query(default=20, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    return revision_store().list_projects(limit, offset, owner_of(http_request))


@app.get('/api/local/project-request-status')
def get_project_request_status(http_request: Request, response: Response, kind: str, projectId: str | None = None,
                               idempotency_key: str = Header(min_length=1, max_length=128)):
    try:
        result = revision_store().request_outcome(kind, idempotency_key, projectId, owner_of(http_request))
    except ValueError:
        raise HTTPException(status_code=422, detail={'code': 'INVALID_REQUEST'}) from None
    response.headers['Cache-Control'] = 'no-store'
    return {'state': 'committed', **result} if result is not None else {'state': 'unknown'}


@app.get('/api/local/deletions')
def list_local_deletions(http_request: Request, limit: int = Query(default=20, ge=1, le=100)):
    revisions = revision_store()
    owner = owner_of(http_request)
    receipts = revisions.deletion_receipts(limit, owner)
    for receipt in receipts['deletions']:
        if receipt['state'] != 'CLEANING':
            continue
        if app.state.jobs is None:
            receipt['blocker'] = 'DIAGNOSTICS_UNAVAILABLE'
            continue
        try:
            upload_id = revisions.pending_deletion_upload(receipt['id'], owner)
            status = revisions.retired_upload_status(upload_id) if upload_id else None
            if status == 'CONFLICT':
                receipt['blocker'] = 'CONSISTENCY_REVIEW'
                continue
            retired_upload = upload_id if status == 'PENDING' else None
            if app.state.jobs.has_unconfirmed_cleanup_execution(receipt['id'], retired_upload):
                receipt['blocker'] = 'UNCONFIRMED_EXECUTION'
        except (sqlite3.Error, ValueError, TypeError):
            # Diagnostic queries are advisory: retain the owner-filtered receipt on failure.
            receipt['blocker'] = 'DIAGNOSTICS_UNAVAILABLE'
    return receipts


@app.delete('/api/local/projects/{project_id}', status_code=202)
def request_local_project_deletion(project_id: str, http_request: Request, x_cutflow_confirm: str = Header(default='')):
    if x_cutflow_confirm != 'delete':
        raise HTTPException(status_code=422, detail={'code': 'CONFIRMATION_REQUIRED'})
    revisions = revision_store()
    job_store()
    upload_store()
    if app.state.artifact_dir is None:
        raise HTTPException(status_code=503, detail='Local artifact storage is not configured')
    if not revisions.begin_deletion(project_id, owner_id=owner_of(http_request)):
        raise HTTPException(status_code=404, detail='Project not found')
    return {'id': project_id, 'state': 'DELETING'}


@app.post('/api/local/projects/{project_id}/intent')
def change_local_intent(project_id: str, request: LocalIntentRequest, http_request: Request,
                        idempotency_key: str = Header(min_length=1, max_length=128)):
    try:
        intent = revision_store().change_intent(project_id, request.baseIntentId, request.requiredKeyword,
                                                request.topic, request.targetSec, idempotency_key, owner_id=owner_of(http_request))
        return {'intentId': intent}
    except Conflict as exc:
        raise conflict_http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post('/api/local/projects/{project_id}/revisions')
def save_local_revision(project_id: str, request: LocalRevisionRequest, http_request: Request,
                        idempotency_key: str = Header(min_length=1, max_length=128)):
    try:
        return revision_store().save(project_id, request.intentId, request.baseRevision,
                                     request.firstSentenceId, request.lastSentenceId,
                                     [cue.model_dump() for cue in request.captionOverrides], request.layout,
                                     request_key=idempotency_key, owner_id=owner_of(http_request),
                                     style=request.style, highlight_words=request.highlightWords)
    except Conflict as exc:
        raise conflict_http_error(exc) from exc
    except EditError as exc:
        raise HTTPException(status_code=422, detail={'code': exc.code, 'message': str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get('/api/local/projects/{project_id}/revisions')
def list_local_revisions(project_id: str, http_request: Request, limit: int = Query(default=20, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    result = revision_store().list_revisions(project_id, limit, offset, owner_of(http_request))
    if result is None:
        raise HTTPException(status_code=404, detail='Project not found')
    return result


@app.post('/api/local/projects/{project_id}/revisions/restore')
def restore_local_revision(project_id: str, request: LocalRestoreRequest, http_request: Request,
                           idempotency_key: str = Header(min_length=1, max_length=128)):
    try:
        return revision_store().restore(project_id, request.intentId, request.baseRevision,
                                        request.targetRevision, request_key=idempotency_key, owner_id=owner_of(http_request))
    except Conflict as exc:
        raise conflict_http_error(exc) from exc
    except EditError as exc:
        raise HTTPException(status_code=422, detail={'code': exc.code, 'message': str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get('/api/local/projects/{project_id}/revisions/{revision}')
def get_local_revision(project_id: str, revision: int, http_request: Request):
    result = revision_store().get(project_id, revision, owner_of(http_request))
    if result is None:
        raise HTTPException(status_code=404, detail='Revision not found')
    return result


@app.get('/api/local/projects/{project_id}/revisions/{revision}/subtitles.srt')
def get_local_revision_srt(project_id: str, revision: int, http_request: Request):
    owner = owner_of(http_request)
    if not revision_store().project_active(project_id, owner):
        raise HTTPException(status_code=404, detail='Revision not found')
    document = revision_store().get(project_id, revision, owner)
    if document is None:
        raise HTTPException(status_code=404, detail='Revision not found')
    try:
        body = revision_srt(document)
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=409, detail={'code': 'SUBTITLE_UNAVAILABLE'}) from None
    return Response(content=body.encode('utf-8'), media_type='text/srt; charset=utf-8', headers={
        'Content-Disposition': f'attachment; filename="cutflow-v{revision}.srt"',
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
    })


@app.get('/api/local/projects/{project_id}')
def get_local_project(project_id: str, http_request: Request):
    project = revision_store().get_project(project_id, owner_of(http_request))
    if project is None:
        raise HTTPException(status_code=404, detail='Project not found')
    return project


@app.get('/api/local/projects/{project_id}/availability', status_code=204)
def get_local_project_availability(project_id: str, http_request: Request):
    if not revision_store().project_active(project_id, owner_of(http_request)):
        raise HTTPException(status_code=404, detail='Project not found')
    return Response(status_code=204, headers={'Cache-Control': 'no-store'})


@app.get('/api/local/projects/{project_id}/jobs')
def get_local_project_jobs(project_id: str, http_request: Request):
    owner = owner_of(http_request)
    project = revision_store().get_project(project_id, owner)
    if project is None:
        raise HTTPException(status_code=404, detail='Project not found')
    return {'revision': project['revision'], 'intentId': project['intentId'],
            'jobs': job_store().latest_revision_jobs(project_id, project['intentId'], project['revision'], owner)}


@app.post('/api/local/uploads', status_code=201)
def create_local_upload(request: LocalUploadRequest, http_request: Request, idempotency_key: str | None = Header(default=None, min_length=1, max_length=128)):
    try:
        store = upload_store()
        owner = owner_of(http_request)
        upload_id = store.create(request.size, request.sha256, idempotency_key, owner, request.joinExisting)
        require_available_upload(upload_id)
        return {'id': upload_id, 'offset': store.status(upload_id, owner)['offset']}
    except UploadError as exc:
        raise upload_http_error(exc) from exc


@app.get('/api/local/uploads/{upload_id}')
def get_local_upload(upload_id: str, http_request: Request):
    require_available_upload(upload_id)
    try:
        return upload_store().status(upload_id, owner_of(http_request))
    except UploadError as exc:
        raise upload_http_error(exc) from exc


@app.get('/api/local/uploads/{upload_id}/media')
def get_local_upload_media(upload_id: str, http_request: Request):
    require_available_upload(upload_id)
    try:
        path = upload_store().completed_path(upload_id, owner_of(http_request))
    except UploadError as exc:
        raise HTTPException(status_code=404, detail='Media not found') from exc
    owner = owner_of(http_request)
    def allowed():
        if not media_session_active(http_request, owner):
            return False
        require_available_upload(upload_id)
        return upload_store().completed_path(upload_id, owner) == path
    return GuardedMediaResponse(path, allowed=allowed, media_type='video/mp4',
                                headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


@app.patch('/api/local/uploads/{upload_id}')
async def append_local_upload(upload_id: str, request: Request, upload_offset: int = Header(ge=0)):
    require_available_upload(upload_id)
    if request.headers.get('content-type') != 'application/octet-stream':
        raise HTTPException(status_code=415, detail='Expected application/octet-stream')
    chunks = bytearray()
    async for part in request.stream():
        if len(chunks) + len(part) > MAX_CHUNK:
            raise HTTPException(status_code=413, detail='Chunk too large')
        chunks.extend(part)
    try:
        require_available_upload(upload_id)
        offset = await run_in_threadpool(upload_store().append, upload_id, upload_offset, bytes(chunks), owner_of(request))
        return {'offset': offset}
    except UploadError as exc:
        raise upload_http_error(exc) from exc


@app.post('/api/local/uploads/{upload_id}/finish')
def finish_local_upload(upload_id: str, http_request: Request):
    require_available_upload(upload_id)
    try:
        media = {}
        def validate(path):
            media.update(probe_media(path))
        upload_store().finish(upload_id, validate=validate, owner_id=owner_of(http_request))
        return {'id': upload_id, 'state': 'COMPLETE', 'media': media}
    except UploadError as exc:
        raise upload_http_error(exc) from exc
    except MediaError as exc:
        raise HTTPException(status_code=422, detail=media_error_detail(exc)) from exc


@app.delete('/api/local/uploads/{upload_id}', status_code=204)
def discard_local_upload(upload_id: str, http_request: Request):
    require_available_upload(upload_id)
    try:
        if not upload_store().discard(upload_id, owner_of(http_request)):
            raise HTTPException(status_code=404, detail={'code': 'NOT_FOUND'})
    except UploadError as exc:
        raise upload_http_error(exc) from exc


@app.post('/api/local/analyses', status_code=202)
def create_local_analysis(request: LocalAnalysisRequest, http_request: Request, idempotency_key: str = Header(min_length=1, max_length=128)):
    if not request.topic.strip() or request.targetSec not in (30, 45, 60):
        raise HTTPException(status_code=422, detail='Invalid analysis target')
    if app.state.model is None or not app.state.model.is_dir():
        raise HTTPException(status_code=503, detail='Local model is not configured')
    owner = owner_of(http_request)
    try:
        def create():
            source = upload_store().completed_path(request.uploadId, owner)
            payload = {'source': str(source), 'model': str(app.state.model), 'uploadId': request.uploadId,
                       'topic': request.topic, 'targetSec': request.targetSec, 'requiredKeyword': request.requiredKeyword}
            if request.useLocalModel:
                payload['useLocalModel'] = True
            return job_store().create('analyze', payload, idempotency_key, owner_id=owner,
                                       trace_id=trace_id_of(http_request))
        job_id = (app.state.revisions.with_available_upload(request.uploadId, create)
                  if app.state.revisions is not None else create())
        return {'jobId': job_id}
    except UploadError as exc:
        raise upload_http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={'code': str(exc)}) from exc


@app.get('/api/local/jobs/{job_id}')
def get_local_job(job_id: str, http_request: Request):
    job = accessible_job(job_id, owner_of(http_request))
    if job['kind'] in ('preview', 'export'):
        job['renderVersionCompatible'] = (job['state'] == 'SUCCEEDED'
                                          and isinstance(job['result'], dict)
                                          and job['result'].get('renderVersion') == RENDER_VERSION)
    return job


def local_media_path(job):
    if not job or job['kind'] not in ('preview', 'export') or job['state'] != 'SUCCEEDED' or not isinstance(job['result'], dict):
        return None
    name = job['result'].get('artifact')
    if not isinstance(name, str) or not re.fullmatch(re.escape(job['id']) + r'-[0-9a-f]{32}\.mp4', name):
        return None
    if app.state.artifact_dir is None:
        return None
    root = app.state.artifact_dir.resolve()
    path = (root / name).resolve()
    if path.parent != root or not path.is_file():
        return None
    return path


def current_render_artifact(job):
    path = local_media_path(job)
    if path is None or job['result'].get('renderVersion') != RENDER_VERSION:
        return None
    return path


def preserve_incompatible_render(job):
    """Keep readable historical media available without reusing it as current."""
    return local_media_path(job) is not None and job['result'].get('renderVersion') != RENDER_VERSION


def require_current_preview(preview, project_id: str, revision: int):
    if (not preview or preview['kind'] != 'preview' or preview['state'] != 'SUCCEEDED'
            or not isinstance(preview['result'], dict) or preview['result'].get('projectId') != project_id
            or preview['result'].get('revision') != revision):
        raise Conflict('PREVIEW_MISMATCH')
    if preview['result'].get('renderVersion') != RENDER_VERSION:
        raise Conflict('PREVIEW_VERSION_MISMATCH')


@app.get('/api/local/jobs/{job_id}/media')
def get_local_job_media(job_id: str, http_request: Request):
    if app.state.artifact_dir is None:
        raise HTTPException(status_code=503, detail='Local artifact storage is not configured')
    path = local_media_path(accessible_job(job_id, owner_of(http_request)))
    if path is None:
        raise HTTPException(status_code=404, detail='Media not found')
    owner = owner_of(http_request)
    def allowed():
        return media_session_active(http_request, owner) and local_media_path(accessible_job(job_id, owner)) == path
    return GuardedMediaResponse(path, allowed=allowed, media_type='video/mp4',
                                headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


@app.post('/api/local/jobs/{job_id}/cancel')
def cancel_local_job(job_id: str, http_request: Request):
    owner = owner_of(http_request)
    accessible_job(job_id, owner)
    if not job_store().cancel(job_id, owner):
        raise HTTPException(status_code=409, detail='Job cannot be cancelled')
    return {'state': 'CANCELLED'}


@app.post('/api/local/jobs/{job_id}/retry', status_code=202)
def retry_local_job(job_id: str, request: LocalRetryRequest, http_request: Request,
                    idempotency_key: str = Header(min_length=1, max_length=128)):
    owner = owner_of(http_request)
    accessible_job(job_id, owner)
    store = job_store()
    try:
        original = store.retry_source(job_id, owner)
        if original is None:
            raise HTTPException(status_code=404, detail={'code': 'JOB_NOT_FOUND'})
        kind, payload = original['kind'], original['payload']
        context = request.model_dump()
        if kind == 'analyze':
            if request.confirmed or request.previewJobId is not None:
                raise HTTPException(status_code=422, detail={'code': 'INVALID_RETRY_REQUEST'})
            upload_id = payload.get('uploadId')
            if not isinstance(upload_id, str) or not upload_id:
                raise ValueError('INVALID_JOB')
            if app.state.model is None or not app.state.model.is_dir():
                raise HTTPException(status_code=503, detail='Local model is not configured')
            def retry_analysis():
                source = upload_store().completed_path(upload_id, owner)
                if payload.get('source') != str(source) or payload.get('model') != str(app.state.model):
                    raise ValueError('JOB_CONTEXT_CHANGED')
                return store.retry(job_id, idempotency_key, original, owner, request_context=context,
                                   trace_id=trace_id_of(http_request))
            retry_id = (app.state.revisions.with_available_upload(upload_id, retry_analysis)
                        if app.state.revisions is not None else retry_analysis())
        elif kind in ('preview', 'export'):
            project_id, intent, revision = payload.get('projectId'), payload.get('intentId'), payload.get('revision')
            if not isinstance(project_id, str) or not isinstance(intent, str) or type(revision) is not int or revision <= 0:
                raise ValueError('INVALID_JOB')
            if kind == 'export' and (not request.confirmed or not request.previewJobId):
                raise HTTPException(status_code=422, detail={'code': 'CONFIRMATION_REQUIRED'})
            if kind == 'preview' and (request.confirmed or request.previewJobId is not None):
                raise HTTPException(status_code=422, detail={'code': 'INVALID_RETRY_REQUEST'})
            next_payload = {**payload, 'renderVersion': RENDER_VERSION}
            def retry_render(upload_id, document):
                source = upload_store().completed_path(upload_id, owner)
                if payload.get('source') != str(source) or payload.get('document') != document:
                    raise ValueError('JOB_CONTEXT_CHANGED')
                replayed = store.replay_retry(job_id, idempotency_key, original, owner, context,
                                              LEGACY_RETRY_RENDER_VERSIONS)
                if replayed is not None:
                    return replayed
                dedupe = f'{kind}:{project_id}:{revision}:{RENDER_VERSION}'
                if kind == 'export':
                    preview = store.get(request.previewJobId, owner)
                    require_current_preview(preview, project_id, revision)
                    if local_media_path(preview) is None:
                        raise Conflict('PREVIEW_MISMATCH')
                return store.retry(job_id, idempotency_key, original, owner, dedupe_key=dedupe,
                                   reusable=lambda job: current_render_artifact(job) is not None,
                                   request_context=context, next_payload=next_payload,
                                   trace_id=trace_id_of(http_request), preserve_unusable=preserve_incompatible_render,
                                   legacy_context_versions=LEGACY_RETRY_RENDER_VERSIONS)
            retry_id = revision_store().with_current_revision(project_id, intent, revision, retry_render, owner)
        else:
            raise ValueError('INVALID_JOB')
        return {'jobId': retry_id}
    except Conflict as exc:
        raise conflict_http_error(exc) from exc
    except UploadError as exc:
        raise upload_http_error(exc) from exc
    except ValueError as exc:
        code = str(exc)
        raise HTTPException(status_code=404 if code == 'JOB_NOT_FOUND' else 409, detail={'code': code}) from exc


@app.post('/api/local/projects/{project_id}/previews', status_code=202)
def create_local_preview(project_id: str, request: LocalPreviewRequest, http_request: Request,
                         idempotency_key: str = Header(min_length=1, max_length=128)):
    owner = owner_of(http_request)
    try:
        def create_job(upload_id, revision):
            source = upload_store().completed_path(upload_id, owner)
            return job_store().create('preview', {'projectId': project_id, 'intentId': request.intentId,
                                      'revision': request.revision, 'source': str(source), 'document': revision,
                                      'renderVersion': RENDER_VERSION},
                                      idempotency_key, f'preview:{project_id}:{request.revision}:{RENDER_VERSION}',
                                      reusable=lambda job: current_render_artifact(job) is not None, owner_id=owner,
                                      trace_id=trace_id_of(http_request), preserve_unusable=preserve_incompatible_render)
        return {'jobId': revision_store().with_current_revision(project_id, request.intentId, request.revision, create_job, owner)}
    except Conflict as exc:
        raise conflict_http_error(exc) from exc
    except UploadError as exc:
        raise upload_http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={'code': str(exc)}) from exc


@app.post('/api/local/projects/{project_id}/exports', status_code=202)
def create_local_export(project_id: str, request: LocalExportRequest, http_request: Request,
                        idempotency_key: str = Header(min_length=1, max_length=128)):
    if not request.confirmed:
        raise HTTPException(status_code=422, detail={'code': 'CONFIRMATION_REQUIRED'})
    owner = owner_of(http_request)
    try:
        def create_job(upload_id, revision):
            preview = job_store().get(request.previewJobId, owner)
            require_current_preview(preview, project_id, request.revision)
            # Verify the preview is still registered and readable before confirmation.
            get_local_job_media(request.previewJobId, http_request)
            source = upload_store().completed_path(upload_id, owner)
            payload = {'projectId': project_id, 'intentId': request.intentId, 'revision': request.revision,
                       'source': str(source), 'document': revision, 'renderVersion': RENDER_VERSION}
            return job_store().create('export', payload, idempotency_key, f'export:{project_id}:{request.revision}:{RENDER_VERSION}',
                                      reusable=lambda job: current_render_artifact(job) is not None, owner_id=owner,
                                      trace_id=trace_id_of(http_request), preserve_unusable=preserve_incompatible_render)
        return {'jobId': revision_store().with_current_revision(project_id, request.intentId, request.revision, create_job, owner)}
    except Conflict as exc:
        raise conflict_http_error(exc) from exc
    except UploadError as exc:
        raise upload_http_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={'code': str(exc)}) from exc
