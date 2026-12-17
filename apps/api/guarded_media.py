"""File responses that recheck access as each media block is sent."""
from __future__ import annotations

from collections.abc import Callable

from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse


class _BeforeResponseRevoked(Exception):
    pass


def _is_before_response_revoked(exc: Exception) -> bool:
    if isinstance(exc, _BeforeResponseRevoked):
        return True
    nested = getattr(exc, 'exceptions', ())
    return bool(nested) and all(_is_before_response_revoked(child) for child in nested)


class MediaStreamInterrupted(RuntimeError):
    """Access changed after headers; the server must abort the incomplete response."""


class GuardedMediaResponse(FileResponse):
    def __init__(self, path, *, allowed: Callable[[], bool], **kwargs):
        super().__init__(path, **kwargs)
        self.allowed = allowed

    async def __call__(self, scope, receive, send):
        started = False

        async def guarded_send(message):
            nonlocal started
            if message['type'] in ('http.response.start', 'http.response.body'):
                try:
                    permitted = await run_in_threadpool(self.allowed)
                except Exception:
                    permitted = False
                if not permitted:
                    if not started:
                        await send({'type': 'http.response.start', 'status': 404,
                                    'headers': [(b'cache-control', b'no-store'), (b'content-length', b'0')]})
                        await send({'type': 'http.response.body', 'body': b'', 'more_body': False})
                        raise _BeforeResponseRevoked()
                    raise MediaStreamInterrupted('Media access revoked during transfer')
            if message['type'] == 'http.response.start':
                started = True
            await send(message)

        # A server-side sendfile bypasses the per-block checks.
        guarded_scope = dict(scope)
        guarded_scope['extensions'] = {key: value for key, value in scope.get('extensions', {}).items()
                                       if key != 'http.response.pathsend'}
        try:
            await super().__call__(guarded_scope, receive, guarded_send)
        except Exception as exc:
            if not _is_before_response_revoked(exc):
                raise
