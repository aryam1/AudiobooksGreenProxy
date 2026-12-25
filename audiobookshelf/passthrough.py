"""Narrow Audiobookshelf passthrough (ABS_PASSTHROUGH=true).

Lets the unmodified watch app use chapter splitting: set the app's "Server"
setting to this proxy. The proxy then forwards exactly the requests the app
sends to Audiobookshelf (SERVER_ENDPOINT) and answers two of them itself:

    GET /api/items/{id}                       file list, large files as chapters
    GET /api/items/{id}/file/{fid}/download   chapter segments

Any other path returns 404, so the proxy never exposes more of the
Audiobookshelf API than the watch needs.
"""

import functools
import logging
import os

import aiohttp
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse

import audiobookshelf.redused_api as abs_api
import audiobookshelf.split_service as split_api
from audiobookshelf import watch_log
from audiobookshelf.chapter_split import is_segment_id

logger = logging.getLogger(__name__)

_CHUNK = 64 * 1024
# Request headers worth forwarding; everything else stays at the proxy
_FORWARD_REQUEST_HEADERS = {
    "authorization",
    "content-type",
    "accept",
    "accept-encoding",
    "accept-language",
    "range",
    "if-range",
    "user-agent",
}
# Hop-by-hop response headers (RFC 9110 7.6.1) and ones the server sets itself
_DROP_RESPONSE_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "server",
    "date",
}


class _Settings:
    def __init__(self):
        self.enabled = os.getenv("ABS_PASSTHROUGH", "").strip().lower() in [
            "true",
            "1",
            "yes",
        ]
        self.session = None


settings = _Settings()


def upstream_url():
    # The fork's sanitze_server_name returns SERVER_ENDPOINT when it is set
    return abs_api.sanitze_server_name("")


async def start():
    if not settings.enabled:
        return
    if not os.getenv("SERVER_ENDPOINT"):
        # Without it every request would come back to this very proxy
        raise RuntimeError(
            "ABS_PASSTHROUGH=true requires SERVER_ENDPOINT "
            "(the address of Audiobookshelf as seen from the proxy)"
        )
    split_api.quiet_access_log()
    settings.session = aiohttp.ClientSession(
        # Pass compressed bodies through untouched, Content-Length stays valid
        auto_decompress=False,
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300),
    )
    logger.info(f"Audiobookshelf passthrough enabled. Upstream: {upstream_url()}")


async def stop():
    if settings.session is not None:
        await settings.session.close()
        settings.session = None


def _require_enabled():
    if not settings.enabled:
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(dependencies=[Depends(_require_enabled)])


def _token(authorization):
    if not authorization:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return abs_api.clear_token(authorization)


# *****************************************************************************
# Answered by the proxy


@router.get("/api/items/{item_id}")
async def item(item_id: str, authorization: str = Header(None)):
    service = split_api.split_service
    item, layout = await service.get_layout("", item_id, _token(authorization))
    info = abs_api.get_book_info(item)
    # Only the fields the watch reads: keeps the answer far below its
    # response size limit, whatever the size of the real item.
    return {
        "id": info["id"],
        "media": {
            "metadata": {"title": info["title"], "authors": [{"name": info["author"]}]},
            "audioFiles": [
                {
                    "ino": entry.id,
                    "metadata": {"filename": entry.filename},
                    "duration": entry.duration,
                }
                for entry in layout
            ],
        },
    }


@router.get("/api/items/{item_id}/file/{file_id}/download")
async def download(
    item_id: str, file_id: str, request: Request, authorization: str = Header(None)
):
    # Real ABS inos are plain numbers, segment ids are {ino}_{startMs}_{endMs}
    if is_segment_id(file_id):
        return await split_api.split_service.serve_segment(
            "", item_id, file_id, _token(authorization)
        )
    report = await split_api.split_service.whole_file_reporter(
        "", item_id, file_id, _token(authorization)
    )
    return await forward(request, report)


# *****************************************************************************
# Forwarded to Audiobookshelf


@router.post("/login")
@router.get("/api/playlists")
@router.get("/api/playlists/{playlist_id}")
@router.get("/api/items/{item_id}/cover")
@router.get("/api/me/progress/{item_id}")
async def pass_through(request: Request):
    log = functools.partial(
        watch_log.passed_through, request.url.path, await request.body()
    )
    return await forward(request, log=log)


async def forward(request: Request, report=None, log=None):
    if settings.session is None:
        raise HTTPException(status_code=503, detail="Passthrough is not running")
    url = upstream_url() + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    headers = {
        name: value
        for name, value in request.headers.items()
        if name.lower() in _FORWARD_REQUEST_HEADERS
    }
    body = await request.body()
    try:
        upstream = await settings.session.request(
            request.method,
            url,
            headers=headers,
            data=body or None,
            allow_redirects=False,
        )
    except aiohttp.ClientError as e:
        raise HTTPException(
            status_code=502, detail=f"Audiobookshelf is unreachable: {e}"
        )

    if upstream.status not in (200, 206):
        report = None  # errors are in the access log
    response = StreamingResponse(
        _stream(upstream, report, log), status_code=upstream.status
    )
    # The exact header bytes ABS sent, repeated ones (Set-Cookie) included.
    # Keeping Content-Length stops downloads from switching to chunked transfer.
    response.raw_headers = [
        (name.lower(), value)
        for name, value in upstream.raw_headers
        if name.decode("latin-1").lower() not in _DROP_RESPONSE_HEADERS
    ]
    return response


async def _stream(upstream, report=None, log=None):
    sent = 0
    body = b""  # only kept for the short answers that log looks into
    complete = False
    try:
        async for chunk in upstream.content.iter_chunked(_CHUNK):
            yield chunk
            sent += len(chunk)
            if log is not None:
                body += chunk
        complete = True
    finally:
        upstream.release()
        if report is not None:
            report(upstream.content_length or sent, sent, complete)
        if log is not None and complete:
            log(upstream.status, upstream.headers.get("Content-Encoding"), body)
