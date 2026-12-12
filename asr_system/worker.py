import logging
import re
import shutil
import threading
import wave

from .audio import BYTES_PER_SECOND, RATE, has_space, normalize, read_pcm, write_wav
from .engines import EngineError, LocalEngine, RemoteEngine, term_replacer
from .speakers import SpeakerPipeline, regions_for

log = logging.getLogger(__name__)


def segment(start, end, original, language, replace, **metadata):
    return {'start': round(start / RATE, 3), 'end': round(end / RATE, 3), 'original': original,
            'text': replace(original), 'language': language, **metadata}


def line(item, field):
    label = item.get('speaker_name') or item.get('speaker')
    return f'[{label}] {item[field]}' if label and label != 'UNKNOWN' else item[field]


def transcripts(segments):
    return {'text': '\n'.join(line(s, 'text') for s in segments if s['text'].strip()),
            'original_text': '\n'.join(line(s, 'original') for s in segments if s['original'].strip())}


class Worker:
    def __init__(self, cfg, store, registry, engine=None):
        self.cfg, self.store, self.registry = cfg, store, registry
        self.engine = engine or (LocalEngine(cfg) if cfg.backend == 'local' else RemoteEngine(cfg))
        self.speakers = SpeakerPipeline(cfg)
        self.inference = threading.Lock()
        self.live_waiting = threading.Event()
        self.live_count_lock = threading.Lock()
        self.live_count = 0
        self.changed = threading.Event()
        self.stopping = threading.Event()
        self.thread = None

    def start(self):
        self.stopping.clear()
        self.store.recover(self.recording_duration)
        for job_id in self.store.pending_deletions():
            self.cleanup_deleted(job_id)
        self.thread = threading.Thread(target=self.run, name='file-transcription', daemon=True)
        self.thread.start()

    def cleanup_deleted(self, job_id):
        if not re.fullmatch(r'[0-9a-f]{32}', job_id):
            return False
        try:
            shutil.rmtree(self.path(job_id))
        except FileNotFoundError:
            pass
        except OSError:
            log.exception('Audio cleanup pending for %s', job_id)
            return False
        self.store.deletion_complete(job_id)
        return True

    def stop(self):
        self.stopping.set()
        self.changed.set()
        if self.thread is not None:
            self.thread.join()
        if hasattr(self.engine, 'close'):
            self.engine.close()

    def path(self, job_id):
        return self.cfg.data_dir / 'uploads' / job_id

    def recording_duration(self, job_id):
        try:
            with wave.open(str(self.path(job_id) / 'source'), 'rb') as wav:
                return wav.getnframes() / wav.getframerate()
        except (OSError, EOFError, wave.Error):
            return 0

    def notify(self):
        self.changed.set()

    def transcribe(self, path, job, preview=False, live=False):
        if preview:
            if isinstance(self.engine, LocalEngine) and self.engine.loaded not in (None, job['model']):
                return None
            if self.live_waiting.is_set() or not self.inference.acquire(blocking=False):
                return None
        elif live:
            with self.live_count_lock:
                self.live_count += 1
                self.live_waiting.set()
            self.inference.acquire()
            with self.live_count_lock:
                self.live_count -= 1
                if not self.live_count:
                    self.live_waiting.clear()
        else:
            while True:
                if self.stopping.is_set():
                    raise InterruptedError
                if self.live_waiting.is_set():
                    self.stopping.wait(.02)
                elif self.inference.acquire(timeout=.02):
                    break
        try:
            return self.engine.transcribe(path, job['model'], job['language'], job['context'])
        finally:
            self.inference.release()

    def run(self):
        while not self.stopping.is_set():
            self.changed.clear()
            job = None
            try:
                job = self.store.claim()
                if job is None:
                    self.changed.wait(1)
                else:
                    self.process(job)
            except Exception as exc:
                if self.stopping.is_set():
                    return
                log.exception('Transcription failed for job %s', job['id'] if job else '-')
                if job is None:
                    self.stopping.wait(1)
                    continue
                message = str(exc)[:400] if isinstance(exc, (ValueError, EngineError)) else '任务处理失败，请检查日志和模型配置。'
                try:
                    self.store.update(job['id'], status='failed', error=message)
                except Exception:
                    log.exception('Failed to save job status for %s', job['id'])

    def process(self, job):
        def cancelled():
            if self.stopping.is_set():
                raise InterruptedError
            if self.store.cancelling(job['id']):
                self.store.update(job['id'], status='cancelled')
                return True
            return False

        folder = self.path(job['id'])
        parts = folder / 'parts'
        shutil.rmtree(parts, ignore_errors=True)
        parts.mkdir()
        normalized, clip = parts / 'normalized.wav', parts / 'clip.wav'
        replace = term_replacer(job.get('glossary', {}))
        speaker_mode = job.get('speaker_mode', 'none')
        warning = None
        turns = []
        matches = {}
        try:
            required = (self.cfg.max_duration_seconds + 1 + self.cfg.chunk_seconds) * BYTES_PER_SECOND
            if not has_space(folder, self.cfg.min_free_mb, required):
                raise ValueError('磁盘余量不足，无法安全解码音频。请清理历史任务。')
            samples = normalize(folder / 'source', normalized, self.cfg.max_duration_seconds)
            if cancelled():
                return
            duration = samples / RATE
            regions = [(0, samples, ())]
            if speaker_mode != 'none':
                try:
                    count = job.get('speaker_count', 0)
                    turns = (self.speakers.diarize(normalized, duration, count) if count
                             else self.speakers.diarize(normalized, duration))
                    if turns:
                        regions = regions_for(turns, samples)
                        if self.cfg.sherpa:
                            regions = [region for region in regions if region[2]]
                            if duration > 600:
                                warning = '本地说话人按 10 分钟窗口分组，跨窗口标签可能变化。'
                            elif count and len({t.label for t in turns}) != count:
                                warning = '检测到的说话人数量与指定人数不同，请核对时间轴。'
                    else:
                        warning = '声学模型未返回说话人区间，已按无分离模式转写。'
                except Exception:
                    log.exception('Diarization failed for job %s', job['id'])
                    warning = '说话人服务失败，已保留无身份标注的转写。'
            segments = []
            if cancelled():
                return
            with wave.open(str(normalized), 'rb') as wav:
                if turns and speaker_mode == 'voiceprint':
                    try:
                        matches = self.speakers.match(turns, regions, wav, clip, self.registry)
                        if not matches:
                            warning = '没有可信的声纹匹配，保留匿名说话人。'
                    except Exception:
                        log.exception('Voiceprint matching failed for job %s', job['id'])
                        warning = '声纹匹配失败，保留匿名说话人。'
                last_progress = 0
                for begin, limit, labels in regions:
                    for start in range(begin, limit, self.cfg.chunk_seconds * RATE):
                        if cancelled():
                            return
                        end = min(limit, start + self.cfg.chunk_seconds * RATE)
                        pcm = read_pcm(wav, start, end)
                        if not pcm.strip(b'\x00'):
                            continue
                        write_wav(clip, pcm)
                        original, language = self.transcribe(clip, job)
                        metadata = {}
                        if speaker_mode != 'none':
                            label = labels[0] if len(labels) == 1 else 'OVERLAP' if labels else 'UNKNOWN'
                            metadata = {'speaker': label, **(matches.get(label, {}) if len(labels) == 1 else {})}
                            if len(labels) > 1:
                                metadata['speakers'] = list(labels)
                        if original.strip():
                            segments.append(segment(start, end, original, language, replace, **metadata))
                        progress = min(95, int(95 * end / samples))
                        if progress >= last_progress + 5:
                            if self.store.update(job['id'], duration=duration, progress=progress)['status'] == 'cancelled':
                                return
                            last_progress = progress
            if not segments:
                raise ValueError('没有识别出语音，可检查音频、语言和模型设置后重新转写。')
            self.store.update(job['id'], status='done', progress=100, duration=duration, segments=segments,
                              warning=warning, speaker_turns=[{'start': t.start, 'end': t.end, 'speaker': t.label,
                                                              'confidence': t.confidence} for t in turns], **transcripts(segments))
        finally:
            shutil.rmtree(parts, ignore_errors=True)
