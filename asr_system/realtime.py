import asyncio
import json
import logging
import math
import wave
from array import array
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import HTTPException, WebSocketDisconnect

from .audio import RATE, has_space, write_wav
from .db import Conflict
from .engines import EngineError, llm_correct, term_replacer
from .worker import segment

log = logging.getLogger(__name__)
FRAME_LIMIT = RATE * 2
BLOCK = RATE // 50  # 20 ms


def decode_control(raw):
    if len(raw) > 192000:
        raise ValueError('实时控制消息过大。')
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError('控制消息必须为 JSON 对象。')
    return payload


class LiveSession:
    def __init__(self, websocket, worker, store, settings, settings_for_job, create_job, ai_slots):
        self.ws, self.worker, self.store, self.cfg = websocket, worker, store, settings
        self.settings_for_job, self.create_job = settings_for_job, create_job
        self.ai_slots = ai_slots
        self.job = None
        self.wav = None
        self.audio = None
        self.total = 0
        self.begin = None
        self.pcm = bytearray()
        self.pre_roll = bytearray()
        self.carry = b''
        self.silent = 0
        self.last_partial = 0
        self.sequence = 0
        self.send_lock = asyncio.Lock()
        self.ai_tasks = set()
        self.ai_enabled = False
        self.disconnected = False
        self.failure = None
        self.preview = None
        self.live_voiceprint = False
        self.paused = False
        self.pause_started = 0

    async def send(self, kind, **fields):
        if self.disconnected:
            return
        async with self.send_lock:
            await asyncio.wait_for(self.ws.send_json({'type': kind, **fields}), 5)

    async def run(self):
        try:
            await self.loop()
        except WebSocketDisconnect:
            return
        except (Conflict, ValueError, TimeoutError) as exc:
            if self.job and self.begin is not None:
                self.failure = str(exc) or '录音未完整提交。'
            await self.error(str(exc) or '实时连接空闲超时。', 1008)
        except HTTPException as exc:
            await self.error(str(exc.detail), 1011)
        except EngineError as exc:
            self.failure = str(exc)
            await self.error(str(exc), 1011)
        except Exception:
            log.exception('Live session failed')
            self.failure = '实时转写失败，请检查模型状态。'
            await self.error('实时转写失败，请检查模型状态。已提交的片段仍可查看。', 1011)
        finally:
            try:
                self.finish('连接结束，已保留已提交片段。')
            finally:
                self.disconnected = True
                for task in tuple(self.ai_tasks):
                    task.cancel()
                if self.preview:
                    await asyncio.gather(self.preview, return_exceptions=True)

    def finish(self, warning=None):
        try:
            if self.wav is not None:
                self.wav.close()
        except OSError:
            self.failure = '录音文件写入失败，请检查磁盘空间。'
        finally:
            self.wav = None
            if self.audio is not None:
                self.audio.close()
                self.audio = None
        if self.job is not None:
            self.store.finish_recording(self.job['id'], self.total / RATE, warning, self.failure)
            self.job = None

    async def error(self, message, code):
        try:
            await self.send('error', message=message)
            await self.ws.close(code=code)
        except (RuntimeError, TimeoutError, WebSocketDisconnect):
            pass

    async def loop(self):
        self.started_at = asyncio.get_running_loop().time()
        with TemporaryDirectory(prefix='shengjian-live-') as folder:
            self.clip = Path(folder) / 'clip.wav'
            while True:
                try:
                    message = await asyncio.wait_for(self.ws.receive(), self.cfg.realtime_idle_seconds)
                except TimeoutError:
                    await self.flush_tail()
                    await self.finalize()
                    raise
                if message['type'] == 'websocket.disconnect':
                    self.disconnected = True
                    await self.flush_tail()
                    await self.finalize()
                    return
                if message.get('text') is not None:
                    payload = decode_control(message['text'])
                    event = payload.get('type')
                    if event != 'stop' and asyncio.get_running_loop().time() - self.started_at > self.cfg.realtime_max_seconds + 900:
                        await self.flush_tail()
                        await self.finalize()
                        raise ValueError('实时连接已达到最长时限。')
                    if event == 'start' and self.job is None:
                        await self.start(payload)
                    elif self.job is not None and event == 'pause' and not self.paused:
                        await self.flush_tail()
                        await self.finalize()
                        self.pre_roll.clear()
                        self.paused = True
                        self.pause_started = asyncio.get_running_loop().time()
                        await self.send('paused')
                    elif self.job is not None and self.paused and event in ('resume', 'ping'):
                        if asyncio.get_running_loop().time() - self.pause_started > 900:
                            raise ValueError('暂停超过 15 分钟，录音已结束。')
                        if event == 'resume':
                            self.paused = False
                            await self.send('resumed')
                        else:
                            await self.send('pong')
                    elif self.job is not None and event in ('final', 'stop'):
                        await self.flush_tail()
                        await self.finalize()
                        if event == 'stop':
                            job_id = self.job['id']
                            self.finish()
                            saved = self.store.get(job_id)
                            await self.send('finished', job_id=job_id, status=saved['status'], error=saved['error'])
                            await self.ws.close()
                            return
                    else:
                        raise ValueError('请先发送 start，每条连接只支持一场录音。')
                elif message.get('bytes') is not None:
                    await self.accept_frame(message['bytes'])
                    await self.send('buffered', bytes=len(self.pcm), session_bytes=self.total * 2)

    async def start(self, payload):
        options = self.settings_for_job(payload)
        self.live_voiceprint = options['speaker_mode'] == 'voiceprint' and self.cfg.sherpa
        if options['speaker_mode'] != 'none' and not self.live_voiceprint:
            raise ValueError('实时声纹需要本地 Sherpa，完整说话人分离请在录音结束后执行。')
        if options.get('speaker_count'):
            raise ValueError('实时模式无需指定说话人数。')
        if type(payload.get('enable_llm_correction', False)) is not bool:
            raise ValueError('enable_llm_correction 必须为布尔值。')
        self.ai_enabled = self.cfg.ai_correction and payload.get('enable_llm_correction', False)
        self.job = self.create_job(options, '实时录音.wav', 'recording', 0)
        self.audio = (self.worker.path(self.job['id']) / 'source').open('wb', buffering=0)
        self.wav = wave.open(self.audio, 'wb')
        self.wav.setparams((1, 2, RATE, 0, 'NONE', 'not compressed'))
        self.wav.writeframes(b'')
        self.replace = term_replacer(options['glossary'])
        await self.send('ready', job_id=self.job['id'], auto_vad=True, ai_correction=self.ai_enabled,
                        sample_rate=RATE, frame_limit=FRAME_LIMIT, voiceprint=self.live_voiceprint,
                        idle_seconds=self.cfg.realtime_idle_seconds)

    async def accept_frame(self, data):
        if self.paused:
            raise ValueError('请先恢复录音再发送音频。')
        if self.job is None or not data or len(data) > FRAME_LIMIT or len(data) % 2:
            raise ValueError('请发送长度为偶数且不超过 1 秒的 PCM16 帧。')
        if self.total + len(data)//2 > RATE * self.cfg.realtime_max_seconds:
            await self.flush_tail()
            await self.finalize()
            raise ValueError('录音已达到最大时长。')
        if asyncio.get_running_loop().time() - self.started_at > self.cfg.realtime_max_seconds + 900:
            await self.flush_tail()
            await self.finalize()
            raise ValueError('实时连接已达到最长时限。')
        if self.total // RATE != (self.total + len(data)//2) // RATE:
            if not has_space(self.cfg.data_dir, self.cfg.min_free_mb, len(data)):
                await self.flush_tail()
                await self.finalize()
                raise ValueError('磁盘余量不足，录音已结束。')
        offset = self.total - len(self.carry)//2
        self.wav.writeframes(data)
        self.total += len(data)//2
        data = self.carry + data
        for index in range(0, len(data) - 2 * BLOCK + 1, 2 * BLOCK):
            await self.block(data[index:index+2*BLOCK], offset)
            offset += BLOCK
        self.carry = data[2 * (len(data)//(2*BLOCK)) * BLOCK:]
        if (self.begin is not None and (not self.preview or self.preview.done())
                and len(self.pcm) >= max(self.cfg.realtime_window_seconds * RATE * 2, self.last_partial + RATE * 4)):
            self.last_partial = len(self.pcm)
            self.preview = asyncio.create_task(self.show_preview(bytes(self.pcm), self.begin, self.sequence, self.job))

    async def show_preview(self, pcm, begin, sequence, job):
        # The receive loop may advance or finalize while inference is running.
        try:
            with TemporaryDirectory(prefix='shengjian-preview-') as folder:
                clip = Path(folder) / 'preview.wav'
                write_wav(clip, pcm)
                result = await self.recognize(clip, job, preview=True)
                if result and begin == self.begin and sequence == self.sequence and self.job is job:
                    await self.send('partial', sequence=sequence, text=self.replace(result[0]), original=result[0])
        except Exception:
            log.info('Realtime preview unavailable')

    async def flush_tail(self):
        if self.carry:
            tail, self.carry = self.carry, b''
            await self.block(tail, self.total - len(tail) // 2)

    async def block(self, data, offset):
        from sys import byteorder
        samples = array('h', data)
        if byteorder != 'little':
            samples.byteswap()
        speech = math.sqrt(sum(x*x for x in samples) / len(samples)) >= 220
        if speech and self.begin is None:
            self.begin = offset - len(self.pre_roll) // 2
            self.pcm.extend(self.pre_roll)
            self.pre_roll.clear()
        if self.begin is None:
            self.pre_roll.extend(data)
            del self.pre_roll[:-(RATE // 2)]
            return
        self.pcm.extend(data)
        self.silent = 0 if speech else self.silent + len(samples)
        if self.silent >= RATE//2 or len(self.pcm) >= self.cfg.realtime_segment_seconds * RATE * 2:
            await self.finalize()

    async def recognize(self, clip, job, preview=False):
        # Wait for the thread on cancellation before the context deletes its input file.
        call = asyncio.create_task(asyncio.to_thread(self.worker.transcribe, clip, job, preview, True))
        try:
            return await asyncio.shield(call)
        except asyncio.CancelledError:
            await asyncio.gather(call, return_exceptions=True)
            raise

    async def finalize(self):
        if self.begin is None:
            return
        begin, end = self.begin, self.begin + len(self.pcm)//2
        result = None
        if len(self.pcm) >= RATE//4:
            write_wav(self.clip, self.pcm)
            result = await self.recognize(self.clip, self.job)
        self.begin, self.silent, self.last_partial = None, 0, 0
        self.pcm.clear()
        if not result or not result[0].strip():
            await self.send('clear_partial', sequence=self.sequence)
            return
        original, language = result
        item = segment(begin, end, original, language, self.replace, sequence=self.sequence, speaker='UNKNOWN')
        if self.live_voiceprint and end - begin >= 2 * RATE:
            def match():
                vector = self.worker.speakers.embed(self.clip)
                return self.worker.registry.identify(vector, self.cfg.speaker_threshold)
            task = asyncio.create_task(asyncio.to_thread(match))
            try:
                item.update(await asyncio.shield(task))
            except asyncio.CancelledError:
                await asyncio.gather(task, return_exceptions=True)
                raise
            except Exception:
                log.warning('Realtime voiceprint unavailable')
                item['voiceprint_warning'] = '声纹提取失败，保留匿名片段。'
        self.store.append_recording(self.job['id'], item)
        self.sequence += 1
        await self.send('stable', **item)
        if not self.disconnected and self.ai_enabled and len(item['text'].strip()) >= 8 and not self.ai_slots.locked():
            await self.ai_slots.acquire()
            task = asyncio.create_task(self.suggest(item))
            self.ai_tasks.add(task)
            task.add_done_callback(self.suggestion_finished)

    def suggestion_finished(self, task):
        self.ai_tasks.discard(task)
        self.ai_slots.release()

    async def suggest(self, item):
        call = asyncio.create_task(asyncio.to_thread(llm_correct, item['text'], self.cfg))
        try:
            proposed = await asyncio.shield(call)
            if proposed != item['text']:
                await self.send('correction', sequence=item['sequence'], base=item['text'], text=proposed)
        except asyncio.CancelledError:
            # Keep the slot occupied until the actual model request finishes.
            await asyncio.gather(call, return_exceptions=True)
            raise
        except Exception:
            log.info('Optional correction unavailable for sequence %s', item['sequence'])
