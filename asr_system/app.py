import asyncio
import fcntl
import hashlib
import hmac
import importlib.util
import json
import logging
import mimetypes
import os
import re
import shutil
import time
import uuid
from functools import partial
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware

from .access import ClientGrant, authenticate, issue, owner
from .audio import audio_mime, has_space, normalize
from .config import Settings
from .db import Conflict, Store, now
from .documents import analyze, docx, redact, subtitles
from .engines import LANGUAGES, correct_terms, llm_correct, term_replacer
from .realtime import LiveSession
from .speakers import Voiceprints
from .worker import Worker, line

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / 'static'
AUDIO_ID = re.compile(r'[0-9a-f]{32}')


class Edit(BaseModel):
    text: str = Field(max_length=500_000)
    revision: int = Field(ge=0)


class Correction(BaseModel):
    mode: str = 'terms'
    glossary: dict[str, str] | None = None


class SegmentEdit(BaseModel):
    revision: int = Field(ge=0)
    text: str | None = Field(None, max_length=25000)
    name: str | None = Field(None, max_length=100, pattern=r'^[^\x00-\x1f\[\]]*$')
    all_speaker: bool = False


class Restore(BaseModel):
    revision: int = Field(ge=0)
    index: int | None = Field(None, ge=0)


class Analysis(BaseModel):
    revision: int = Field(ge=0)
    mode: str = 'extract'
    target: str = 'English'


async def complete_in_thread(func, *args, **kwargs):
    """Keep request-owned files open until a cancelled copy has finished."""
    task = asyncio.create_task(asyncio.to_thread(partial(func, *args, **kwargs)))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class RequestLimit:
    """Bound both declared and streamed request sizes before multipart processing."""
    def __init__(self, app, cfg):
        self.app, self.cfg = app, cfg
        self.uploads = asyncio.Semaphore(2)

    async def __call__(self, scope, receive, send):
        state = owner.set('')
        try:
            await self.handle(scope, receive, send)
        finally:
            owner.reset(state)

    async def handle(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket'):
            await self.app(scope, receive, send)
            return
        headers = {key.decode('latin1'): value.decode('latin1') for key, value in scope['headers']}
        path = scope['path']
        socket = scope['type'] == 'websocket'
        host = headers.get('host', '')
        expected = urlsplit(self.cfg.external_origin).netloc
        allowed_host = host == expected if expected else bool(re.fullmatch(r'(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?', host))
        origin = headers.get('origin')
        secure_origin = self.cfg.external_origin or ('https://' if scope.get('scheme') in ('https', 'wss') else 'http://') + host
        fetch_site = headers.get('sec-fetch-site')
        client_origin = origin if origin and origin != secure_origin and origin in self.cfg.client_origins else None
        if (not allowed_host or any(sum(k == name for k, _ in scope['headers']) > 1 for name in (b'host', b'origin', b'authorization'))
                or (not client_origin and (origin and origin != secure_origin or fetch_site and fetch_site not in ('same-origin', 'none')))):
            return await self.reject(scope, receive, send, 403, '访问来源不受信任。')
        if client_origin and not (path == '/api/realtime' if socket else
                                  path in ('/api/health', '/api/jobs') or path.startswith('/api/jobs/')):
            return await self.reject(scope, receive, send, 403, '第三方令牌无权访问此接口。')
        scope['client_origin'] = client_origin
        if not socket and path.startswith('/api/'):
            original_send = send

            async def send(message):
                if message['type'] == 'http.response.start':
                    message.setdefault('headers', []).append((b'cache-control', b'private, no-store'))
                await original_send(message)

        if self.cfg.access_key and not socket and path.startswith('/api/'):
            scheme, _, token = headers.get('authorization', '').partition(' ')
            identity = authenticate(self.cfg, token, client_origin) if scheme.lower() == 'bearer' else None
            playback = False
            if not client_origin and scope['method'] == 'GET' and re.fullmatch(r'/api/jobs/[0-9a-f]{32}/audio', path):
                try:
                    cookie = SimpleCookie(headers.get('cookie', '')).get('shengjian_audio')
                    if cookie is not None:
                        expires, _, signature = cookie.value.partition('.')
                        playback = bool(re.fullmatch(r'\d{1,12}', expires) and 0 < int(expires) - time.time() <= 3600
                                        and hmac.compare_digest(signature.encode(), audio_signature(self.cfg, path, expires).encode()))
                except ValueError:
                    pass
            if identity is None and not playback:
                return await self.reject(scope, receive, send, 401, '访问密钥或令牌无效，请重新认证。')
            owner.set(identity or '')
        if socket or scope['method'] not in ('POST', 'PUT', 'PATCH'):
            await self.app(scope, receive, send)
            return
        big_upload = path in ('/api/jobs', '/api/speakers') and scope['method'] == 'POST'
        file_limit = (self.cfg.max_upload_mb if path == '/api/jobs' else min(self.cfg.max_upload_mb, 16)) * 1024 * 1024
        max_body = file_limit + 256 * 1024 if big_upload else 3 * 1024 * 1024
        try:
            lengths = [value for key, value in scope['headers'] if key == b'content-length']
            if len(lengths) > 1 or lengths and not lengths[0].isdigit():
                raise ValueError
            declared = int(lengths[0]) if lengths else 0
        except ValueError:
            return await self.reject(scope, receive, send, 400, '请求长度无效。')
        if declared > max_body:
            return await self.reject(scope, receive, send, 413, '请求体超过大小限制。')
        if big_upload and not has_space(self.cfg.data_dir, self.cfg.min_free_mb, declared):
            return await self.reject(scope, receive, send, 507, '磁盘余量不足，请清理历史任务。')
        size = 0

        async def limited_receive():
            nonlocal size
            try:
                message = await asyncio.wait_for(receive(), 30)
            except TimeoutError as exc:
                raise StarletteHTTPException(408, '上传空闲超时。') from exc
            size += len(message.get('body', b''))
            if size > max_body:
                raise StarletteHTTPException(413, '请求体超过大小限制。')
            if big_upload and not declared and size and not has_space(self.cfg.data_dir, self.cfg.min_free_mb):
                raise StarletteHTTPException(507, '磁盘余量不足，请清理历史任务。')
            return message

        if not big_upload:
            await self.app(scope, limited_receive, send)
        elif self.uploads.locked():
            await self.reject(scope, receive, send, 429, '上传繁忙，请稍后重试。')
        else:
            async with self.uploads:
                await self.app(scope, limited_receive, send)

    @staticmethod
    async def reject(scope, receive, send, status, detail):
        if scope['type'] == 'websocket':
            await send({'type': 'websocket.close', 'code': 1008})
        else:
            await JSONResponse({'detail': detail}, status_code=status)(scope, receive, send)


def glossary(value):
    if not isinstance(value, dict) or len(value) > 500 or any(
        not isinstance(k, str) or not 1 <= len(k) <= 100 or not isinstance(v, str) or len(v) > 200
        for k, v in value.items()
    ):
        raise ValueError('术语表须为最多 500 项的「原词=正确词」映射。')
    return value


def filename(value):
    return ''.join(c for c in (value or 'audio').replace('\\', '/').rsplit('/', 1)[-1] if ord(c) >= 32)[:240] or 'audio'


def audio_signature(cfg, path, expires):
    return hmac.digest(cfg.access_key.encode(), f'audio-v1:{path}:{expires}'.encode(), 'sha256').hex()


def audio_response(path, name, requested_range=None):
    try:
        size = path.stat().st_size
        media = audio_mime(path)
    except FileNotFoundError as exc:
        raise HTTPException(404, '音频已删除或不存在。') from exc
    disposition = 'inline' if media.startswith('audio/') else 'attachment'
    headers = {'Accept-Ranges': 'bytes', 'Content-Disposition': f"{disposition}; filename*=UTF-8''" + quote(name, safe=''),
               'X-Content-Type-Options': 'nosniff'}
    start, end, status = 0, size - 1, 200
    if requested_range:
        match = re.fullmatch(r'bytes=(\d{0,20})-(\d{0,20})', requested_range)
        if not match or not size or not any(match.groups()):
            return Response(status_code=416, headers={'Content-Range': f'bytes */{size}'})
        left, right = match.groups()
        if left:
            start = int(left)
            end = min(end, int(right)) if right else end
        else:
            start = max(0, size - int(right))
        if start > end:
            return Response(status_code=416, headers={'Content-Range': f'bytes */{size}'})
        status = 206
        headers['Content-Range'] = f'bytes {start}-{end}/{size}'
    headers['Content-Length'] = str(end - start + 1)

    async def stream():
        with path.open('rb') as source:
            source.seek(start)
            remaining = end - start + 1
            while remaining:
                chunk = await complete_in_thread(source.read, min(remaining, 65536))
                if not chunk:
                    return
                yield chunk
                remaining -= len(chunk)

    return StreamingResponse(stream(), status_code=status, headers=headers, media_type=media)


def create_app(settings=None, engine=None):
    cfg = settings or Settings()
    cfg.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    store = Store(cfg.data_dir / 'jobs.sqlite3')
    registry = Voiceprints(store, 'sherpa-eres2net-v1' if cfg.sherpa else cfg.voiceprint_model,
                           (cfg.voiceprint_dir or cfg.data_dir / 'voiceprints') / 'voiceprints.json')
    worker = Worker(cfg, store, registry, engine)
    live_slots = asyncio.Semaphore(cfg.realtime_max_clients)
    ai_slots = asyncio.Semaphore(2)
    enroll_slot = asyncio.Semaphore(1)

    @asynccontextmanager
    async def lifespan(app):
        if cfg.offline:
            os.environ['HF_HUB_OFFLINE'] = '1'
            os.environ['TRANSFORMERS_OFFLINE'] = '1'
        with (cfg.data_dir / '.worker.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError('数据目录已由另一个转写进程使用。') from exc
            worker.start()
            try:
                yield
            finally:
                await asyncio.to_thread(worker.stop)

    app = FastAPI(title='声笺 · 音频转写', lifespan=lifespan)
    app.add_middleware(RequestLimit, cfg=cfg)
    if cfg.client_origins:
        app.add_middleware(CORSMiddleware, allow_origins=list(cfg.client_origins),
                           allow_methods=['GET', 'POST', 'PUT', 'DELETE'], allow_headers=['Authorization', 'Range', 'Content-Type', 'Idempotency-Key'],
                           expose_headers=['Content-Disposition', 'Content-Range', 'Accept-Ranges'], max_age=600)
    app.state.worker, app.state.store = worker, store

    @app.exception_handler(Conflict)
    async def conflict(_request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid(_request, exc):
        return JSONResponse({'detail': str(exc)[:300]}, status_code=422)

    @app.exception_handler(KeyError)
    async def missing(_request, exc):
        return JSONResponse({'detail': '任务不存在。'}, status_code=404)

    def get_job(job_id):
        job = store.get(job_id) if AUDIO_ID.fullmatch(job_id) else None
        if job is None or owner.get() and job.get('owner') != owner.get():
            raise KeyError(job_id)
        return job

    def model_issue(model):
        if not worker.thread or not worker.thread.is_alive():
            return '后台转写线程没有运行，请重启服务。'
        check = getattr(worker.engine, 'issue', None)
        return check(model) if check else None

    def options(obj):
        model, language = obj.get('model', '0.6B'), obj.get('language', '')
        context, speaker_mode = obj.get('context', ''), obj.get('speaker_mode', 'none')
        if model not in ('0.6B', '1.7B') or language not in LANGUAGES or not isinstance(context, str) or len(context) > 2000:
            raise ValueError('请检查模型、语言或领域上下文。')
        if speaker_mode not in ('none', 'diarization', 'voiceprint'):
            raise ValueError('说话人模式无效。')
        if owner.get() and speaker_mode == 'voiceprint':
            raise HTTPException(403, '第三方前端不能访问工作空间声纹库。')
        count = obj.get('speaker_count', 0)
        if type(count) is not int or not 0 <= count <= 32 or count and (not cfg.sherpa or speaker_mode == 'none'):
            raise ValueError('仅本地 Sherpa 分离支持指定 1–32 位说话人，0 表示自动。')
        if speaker_mode == 'diarization' and not cfg.diarization or speaker_mode == 'voiceprint' and not cfg.voiceprint:
            raise ValueError('当前配置未启用该说话人模式。')
        if cfg.offline and cfg.backend == 'remote':
            raise ValueError('离线模式不能使用远程 ASR。')
        terms = glossary(obj.get('glossary', {}))
        issue = model_issue(model)
        if issue:
            raise HTTPException(503, f'{model} 暂不可用。{issue}')
        return dict(model=model, language=language, context=context, speaker_mode=speaker_mode, speaker_count=count, glossary=terms)

    def schedule(priority, run_at):
        if type(priority) is not int or not 0 <= priority <= 9:
            raise ValueError('优先级必须为 0–9 的整数。')
        if type(run_at) is not int or not 0 <= run_at <= 253402300799:
            raise ValueError('计划时间为 Unix 秒数，0 表示立即排队。')
        if owner.get() and priority:
            raise HTTPException(403, '仅管理员可以提高队列优先级。')
        return {'priority': priority, 'run_at': run_at}

    def create_job(opts, name, status, size, source=None, request_key=None):
        if not has_space(cfg.data_dir, cfg.min_free_mb, size):
            raise HTTPException(507, '磁盘余量不足，请清理历史任务。')
        job_id = uuid.uuid4().hex
        folder = worker.path(job_id)
        folder.mkdir(parents=True, mode=0o700)
        try:
            submission = None
            if source is not None:
                with (folder / 'source').open('wb') as target:
                    if request_key:
                        digest = hashlib.sha256(json.dumps([filename(name), opts], sort_keys=True).encode())
                        while block := source.read(1024 * 1024):
                            digest.update(block)
                            target.write(block)
                        submission = request_key, digest.hexdigest()
                    else:
                        shutil.copyfileobj(source, target, 1024 * 1024)
            job = store.create(dict(id=job_id, filename=filename(name), size=size, status=status, progress=0,
                                    duration=None, segments=[], original_text='', text='', revision=0, edited=False,
                                    history=[], owner=owner.get(), error=None, warning=None, created_at=now(), updated_at=now(), **opts),
                               cfg.max_pending, submission)
            if job['id'] != job_id:
                shutil.rmtree(folder, ignore_errors=True)
                return job
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        if status == 'queued':
            worker.notify()
        return job

    def check_upload(file, limit):
        if not shutil.which('ffmpeg'):
            raise HTTPException(503, '未安装 FFmpeg，无法解码音频。')
        if not file.size:
            raise HTTPException(422, '音频文件为空。')
        if file.size > limit * 1024 * 1024:
            raise HTTPException(413, f'音频超过 {limit} MB。')

    @app.get('/')
    async def index():
        return Response((STATIC / 'index.html').read_bytes(), media_type='text/html')

    @app.get('/static/{name}')
    async def asset(name: str):
        if name not in ('app.js', 'style.css', 'pcm.js'):
            raise HTTPException(404)
        return Response((STATIC / name).read_bytes(), media_type=mimetypes.guess_type(name)[0])

    @app.post('/api/client-tokens', status_code=201)
    async def client_token(grant: ClientGrant):
        return issue(cfg, grant)

    @app.get('/api/health')
    async def health():
        issues = {model: model_issue(model) for model in ('0.6B', '1.7B')}
        available = any(not issue for issue in issues.values())
        ffmpeg = bool(shutil.which('ffmpeg'))
        return dict(status='ok' if available and ffmpeg else 'degraded', model_issues=issues,
                    backend=cfg.backend, offline=cfg.offline, ffmpeg=ffmpeg, auth_required=bool(cfg.access_key),
                    model_dependency=bool(importlib.util.find_spec('qwen_asr')),
                    models=['0.6B', '1.7B'], model_paths={size: Path(cfg.model_path(size)).is_dir() for size in ('0.6B', '1.7B')},
                    max_upload_mb=cfg.max_upload_mb, llm_correction=cfg.ai_correction, realtime=available,
                    languages=LANGUAGES[1:], max_pending=cfg.max_pending, max_duration_seconds=cfg.max_duration_seconds,
                    realtime_max_seconds=cfg.realtime_max_seconds, realtime_max_clients=cfg.realtime_max_clients,
                    diarization=cfg.diarization, voiceprint=bool(cfg.voiceprint and not owner.get()),
                    local_speaker=cfg.sherpa, audio_enrollment=bool(cfg.enrollment and not owner.get()))

    @app.post('/api/jobs/{job_id}/audio-session', status_code=204)
    async def audio_session(job_id: str, request: Request):
        if owner.get():
            raise HTTPException(403, '第三方前端请使用 Bearer 令牌读取音频。')
        get_job(job_id)
        response = Response(status_code=204)
        if cfg.access_key:
            path = f'/api/jobs/{job_id}/audio'
            expires = str(int(time.time()) + 3600)
            response.set_cookie('shengjian_audio', f'{expires}.{audio_signature(cfg, path, expires)}', max_age=3600, httponly=True,
                                path=path, samesite='strict',
                                secure=request.url.scheme == 'https' or cfg.external_origin.startswith('https://'))
        return response

    @app.get('/api/jobs')
    async def jobs(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                   status: str = Query('', pattern='^(queued|running|recording|failed|done|cancelling|cancelled)?$'),
                   q: str = Query('', max_length=200)):
        return await asyncio.to_thread(store.list, limit, offset, owner.get(), status, q.strip())

    @app.post('/api/jobs', status_code=201)
    async def upload(file: UploadFile = File(...), model: str = Form('0.6B'), language: str = Form(''),
                     context: str = Form(''), glossary: str = Form('{}'), speaker_mode: str = Form('none'),
                     priority: int = Form(0), run_at: int = Form(0),
                     speaker_count: int = Form(0), idempotency_key: str | None = Header(None, pattern=r'^[A-Za-z0-9_.:-]{1,128}$')):
        check_upload(file, cfg.max_upload_mb)
        opts = options(dict(model=model, language=language, context=context, glossary=json.loads(glossary),
                            speaker_mode=speaker_mode, speaker_count=speaker_count))
        opts.update(schedule(priority, run_at))
        return await complete_in_thread(create_job, opts, file.filename, 'queued', file.size, file.file, idempotency_key)

    @app.post('/api/jobs/{job_id}/cancel')
    async def cancel(job_id: str):
        get_job(job_id)
        return store.cancel(job_id)

    @app.get('/api/jobs/{job_id}')
    async def detail(job_id: str):
        return get_job(job_id)

    @app.delete('/api/jobs/{job_id}', status_code=204)
    async def delete(job_id: str):
        get_job(job_id)
        store.remove(job_id)
        if not await complete_in_thread(worker.cleanup_deleted, job_id):
            return JSONResponse({'detail': '任务已移除。音频清理失败，下次启动会重试。'}, status_code=202)

    @app.get('/api/jobs/{job_id}/audio')
    async def audio(job_id: str, request: Request):
        job = get_job(job_id)
        if job['status'] == 'recording':
            raise Conflict('请结束录音后再播放。')
        return audio_response(worker.path(job_id) / 'source', filename(job['filename']), request.headers.get('range'))

    @app.post('/api/jobs/{job_id}/retranscribe', status_code=201)
    async def retranscribe(job_id: str, payload: dict):
        job = get_job(job_id)
        if job['status'] not in ('done', 'failed', 'cancelled'):
            raise Conflict('请等待当前任务结束。')
        if not shutil.which('ffmpeg'):
            raise HTTPException(503, '未安装 FFmpeg，无法解码音频。')
        if payload.get('speaker_mode') == 'none':
            payload.setdefault('speaker_count', 0)
        opts = options({**job, **payload})
        opts.update(schedule(payload.get('priority', 0), payload.get('run_at', 0)))
        source = worker.path(job_id) / 'source'

        def copy_recording():
            try:
                stream = source.open('rb')
            except FileNotFoundError as exc:
                raise HTTPException(404, '音频已删除或不存在。') from exc
            with stream:
                size = os.fstat(stream.fileno()).st_size
                if size > cfg.max_upload_mb * 1024 * 1024:
                    raise HTTPException(413, '音频超过重新转写大小限制。')
                return create_job(opts, job['filename'], 'queued', size, stream)

        return await complete_in_thread(copy_recording)

    @app.put('/api/jobs/{job_id}/text')
    async def edit(job_id: str, body: Edit):
        get_job(job_id)
        return await asyncio.to_thread(store.edit, job_id, body.text, body.revision)

    @app.put('/api/jobs/{job_id}/segments/{index}')
    async def edit_segment(job_id: str, index: int, body: SegmentEdit):
        get_job(job_id)
        return await asyncio.to_thread(store.edit_segment, job_id, index, body)

    @app.post('/api/jobs/{job_id}/restore')
    async def restore(job_id: str, body: Restore):
        get_job(job_id)
        return await asyncio.to_thread(store.restore, job_id, body.revision, body.index)

    @app.post('/api/jobs/{job_id}/analysis')
    async def analysis(job_id: str, body: Analysis):
        job = get_job(job_id)
        if job['status'] != 'done' or body.revision != job.get('revision', 0):
            raise Conflict('请等待任务完成并核对正文版本。')
        if ai_slots.locked():
            raise HTTPException(429, '文本处理繁忙，请稍后重试。')
        async with ai_slots:
            try:
                result = await complete_in_thread(analyze, job['text'], body.mode, body.target, cfg)
            except RuntimeError as exc:
                raise HTTPException(502, str(exc)) from exc
            key = 'translation' if body.mode == 'translate' else 'notes'
            return store.save_analysis(job_id, body.revision, key, result)

    @app.post('/api/jobs/{job_id}/correct')
    async def correct(job_id: str, body: Correction):
        job = get_job(job_id)
        if job['status'] != 'done':
            raise Conflict('任务完成后才能纠错。')
        if body.mode == 'terms':
            stored = job.get('glossary', {})
            terms = glossary({**stored, **(body.glossary or {})})
            if not job.get('edited') and job.get('segments'):
                replace = term_replacer(terms)
                text = '\n'.join(line({**item, 'text': corrected}, 'text') for item in job['segments']
                                 if (corrected := replace(item['text'] if item.get('manual') else item['original'])).strip())
            else:
                text = correct_terms(job['text'], terms)
        elif body.mode == 'llm':
            if ai_slots.locked():
                raise HTTPException(429, '纠错繁忙，请稍后重试。')
            async with ai_slots:
                try:
                    text = await complete_in_thread(llm_correct, job['text'], cfg)
                except RuntimeError as exc:
                    raise HTTPException(502, str(exc)) from exc
        else:
            raise ValueError('纠错模式无效。')
        return dict(text=text, mode=body.mode, requires_save=True, revision=job.get('revision', 0))

    @app.get('/api/jobs/{job_id}/export')
    async def export(job_id: str, format: str = 'txt'):
        job = get_job(job_id)
        if job['status'] != 'done' and not (job['status'] == 'failed' and job.get('segments')):
            raise Conflict('任务尚未完成。')
        suffix = format
        if format == 'json':
            content, media = json.dumps(job, ensure_ascii=False, indent=2), 'application/json'
        elif format == 'txt':
            content, media = job['text'], 'text/plain'
        elif format in ('srt', 'vtt'):
            if job.get('edited'):
                raise Conflict('全文已编辑，请恢复分段正文后导出字幕。')
            content = subtitles(job['segments'], format == 'vtt')
            media = 'text/vtt' if format == 'vtt' else 'application/x-subrip'
        elif format == 'docx':
            content = await asyncio.to_thread(docx, job['filename'], job['text'])
            media = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        elif format == 'redacted':
            content, media, suffix = redact(job['text']), 'text/plain', 'redacted.txt'
        elif format in ('notes', 'translation'):
            if not job.get(format):
                raise Conflict('请先生成对应内容。')
            content, media, suffix = job[format]['text'], 'text/plain', format + '.txt'
        else:
            raise ValueError('未知导出格式。')
        return Response(content, media_type=media, headers={'Content-Disposition': f'attachment; filename="transcript-{job_id[:8]}.{suffix}"'})

    @app.get('/api/speakers')
    async def speakers():
        return registry.list()

    @app.delete('/api/speakers/{speaker_id}', status_code=204)
    async def forget(speaker_id: str):
        if not registry.remove(speaker_id):
            raise HTTPException(404, '声纹不存在。')

    @app.post('/api/speakers', status_code=201)
    async def enroll(speaker_id: str = Form(...), name: str = Form(...), embedding: str | None = Form(None),
                     file: UploadFile | None = File(None)):
        if (embedding is None) == (file is None):
            raise ValueError('请选择录音文件或声纹向量。')
        if file is None:
            return registry.enroll(speaker_id.strip(), name.strip(), json.loads(embedding))
        check_upload(file, min(cfg.max_upload_mb, 16))
        if not cfg.enrollment:
            raise ValueError('当前配置未启用音频声纹提取。')
        if enroll_slot.locked():
            raise HTTPException(429, '声纹注册繁忙，请稍后重试。')

        def process():
            with TemporaryDirectory(prefix='shengjian-enroll-') as temporary:
                source, normalized = Path(temporary) / 'source', Path(temporary) / 'sample.wav'
                with source.open('wb') as target:
                    shutil.copyfileobj(file.file, target)
                if normalize(source, normalized, 20) < 2 * 16000:
                    raise ValueError('声纹样本至少需要 2 秒，建议选用单人清晰录音。')
                try:
                    return worker.speakers.embed(normalized)
                except ValueError:
                    raise
                except Exception as exc:
                    raise HTTPException(502, '声纹提取服务调用失败。') from exc

        async with enroll_slot:
            vector = await complete_in_thread(process)
        return registry.enroll(speaker_id.strip(), name.strip(), vector)

    @app.websocket('/api/realtime')
    async def realtime(ws: WebSocket):
        if live_slots.locked():
            await ws.close(code=1013)
            return
        async with live_slots:
            await ws.accept()
            if cfg.access_key:
                try:
                    hello = await asyncio.wait_for(ws.receive_json(), 5)
                    identity = authenticate(cfg, hello.get('token'), ws.scope.get('client_origin')) if isinstance(hello, dict) else None
                except WebSocketDisconnect:
                    return
                except (TimeoutError, ValueError, RuntimeError, KeyError):
                    identity = None
                if identity is None:
                    await ws.close(code=1008)
                    return
                owner.set(identity)
            await LiveSession(ws, worker, store, cfg, options, create_job, ai_slots).run()

    return app


app = create_app()
