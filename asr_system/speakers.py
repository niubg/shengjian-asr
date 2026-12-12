import json
import logging
import math
import re
import threading
import wave
from dataclasses import dataclass
from pathlib import Path

from .audio import RATE, read_pcm, write_wav
from .db import Store
from .engines import api_client, auth

log = logging.getLogger(__name__)


@dataclass
class Turn:
    start: float
    end: float
    label: str
    confidence: float | None = None
    embedding: list | None = None


def unit(vector):
    if not isinstance(vector, list) or not 8 <= len(vector) <= 4096:
        raise ValueError('声纹向量维度无效。')
    if any(type(x) not in (float, int) or abs(x) > 1e12 or not math.isfinite(x) for x in vector):
        raise ValueError('声纹向量必须为有限数字。')
    norm = math.hypot(*vector)
    if not norm:
        raise ValueError('声纹向量不能为零。')
    return [x / norm for x in vector]


class Voiceprints:
    def __init__(self, store: Store, model: str, legacy: Path):
        self.store, self.model = store, model
        with store.connect(write=True) as db:
            db.execute('CREATE TABLE IF NOT EXISTS voiceprints (id TEXT PRIMARY KEY, name TEXT, model TEXT, vector TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS imports (name TEXT PRIMARY KEY)')
            if not legacy.is_file() or db.execute("SELECT 1 FROM imports WHERE name='voiceprints.json'").fetchone():
                return
            try:
                data = json.loads(legacy.read_text(encoding='utf-8'))
            except (OSError, ValueError) as exc:
                raise RuntimeError('旧声纹库不可读取，请修复该文件后启动。') from exc
            if not isinstance(data, dict):
                raise RuntimeError('旧声纹库格式无效。')
            for identity, item in data.items():
                try:
                    vector = unit(item['embedding'])
                    name = item['name']
                    if not isinstance(name, str) or not name.strip():
                        continue
                except (KeyError, TypeError, ValueError):
                    continue
                db.execute('INSERT OR IGNORE INTO voiceprints VALUES (?, ?, ?, ?)', (identity, name, 'default', json.dumps(vector)))
            db.execute("INSERT INTO imports VALUES ('voiceprints.json')")

    def list(self):
        with self.store.connect() as db:
            return [dict(id=i, name=n) for i, n in db.execute('SELECT id,name FROM voiceprints ORDER BY name')]

    def enroll(self, identity, name, vector):
        if not re.fullmatch(r'\w[\w.-]{0,99}', identity) or not name.strip() or len(name) > 100 or any(ord(x) < 32 for x in name):
            raise ValueError('声纹编号可使用 1–100 个字母、数字、汉字、点、下划线或连字符，名称不能为空。')
        vector = unit(vector)
        with self.store.connect(write=True) as db:
            if db.execute('SELECT 1 FROM voiceprints WHERE model=? AND json_array_length(vector) != ? LIMIT 1',
                          (self.model, len(vector))).fetchone():
                raise ValueError('向量维度与已有同模型声纹不一致。')
            db.execute('INSERT OR REPLACE INTO voiceprints VALUES (?, ?, ?, ?)', (identity, name, self.model, json.dumps(vector)))
        return {'id': identity, 'name': name}

    def remove(self, identity):
        with self.store.connect(write=True) as db:
            return db.execute('DELETE FROM voiceprints WHERE id=?', (identity,)).rowcount > 0

    def identify(self, vector, threshold):
        vector = unit(vector)
        with self.store.connect() as db:
            refs = db.execute('SELECT id,name,vector FROM voiceprints WHERE model=?', (self.model,)).fetchall()
        candidates = []
        for identity, name, raw in refs:
            ref = json.loads(raw)
            if len(ref) == len(vector):
                score = float(sum(a * b for a, b in zip(vector, ref)))
                candidates.append((score, identity, name))
        candidates.sort(reverse=True)
        if candidates and candidates[0][0] >= threshold:
            score, identity, name = candidates[0]
            if len(candidates) == 1 or score - candidates[1][0] >= 0.05:
                return {'speaker_id': identity, 'speaker_name': name, 'speaker_score': round(min(score, 1), 4)}
        return {}


class SpeakerPipeline:
    def __init__(self, cfg):
        self.cfg = cfg
        self.pipeline = None
        self.cluster_count = None
        self.extractor = None
        self.extract_lock = threading.Lock()

    def embedding_config(self):
        import sherpa_onnx as sherpa
        return sherpa.SpeakerEmbeddingExtractorConfig(model=str(self.cfg.local_speaker_dir / 'eres2net.onnx'), num_threads=1)

    def offline_turns(self, path, count):
        import numpy as np
        import sherpa_onnx as sherpa
        if self.pipeline is None or self.cluster_count != count:
            config = sherpa.OfflineSpeakerDiarizationConfig(
                segmentation=sherpa.OfflineSpeakerSegmentationModelConfig(
                    pyannote=sherpa.OfflineSpeakerSegmentationPyannoteModelConfig(
                        model=str(self.cfg.local_speaker_dir / 'model.onnx'), window_shift_ratio=0.1)),
                embedding=self.embedding_config(),
                clustering=sherpa.FastClusteringConfig(num_clusters=count or -1, threshold=self.cfg.cluster_threshold),
                min_duration_on=0.3, min_duration_off=0.5)
            if not config.validate():
                raise ValueError('本地说话人配置无效。')
            self.pipeline = sherpa.OfflineSpeakerDiarization(config)
            self.cluster_count = count
        # Bound RAM during clustering. Speaker numbers are local to each window.
        rows = []
        with wave.open(str(path), 'rb') as source:
            window = RATE * 600
            for start in range(0, source.getnframes(), window):
                audio = np.frombuffer(source.readframes(window), dtype='<i2').astype('float32') / 32768
                if len(audio) < RATE // 2 or not audio.any():
                    continue
                for turn in self.pipeline.process(audio).sort_by_start_time():
                    label = f'SPEAKER_{start // window:02}_{turn.speaker:02}'
                    rows.append(dict(start=start / RATE + turn.start, end=start / RATE + turn.end, speaker=label))
        return rows

    def embed(self, path):
        if self.cfg.sherpa:
            import numpy as np
            import sherpa_onnx as sherpa
            with self.extract_lock, wave.open(str(path), 'rb') as source:
                samples = np.frombuffer(source.readframes(RATE * 20), dtype='<i2').astype('float32') / 32768
                if not len(samples) or np.mean(samples**2) < 1e-6:
                    raise ValueError('声纹录音为空或音量过低。')
                if self.extractor is None:
                    self.extractor = sherpa.SpeakerEmbeddingExtractor(self.embedding_config())
                stream = self.extractor.create_stream()
                stream.accept_waveform(RATE, samples)
                stream.input_finished()
                if not self.extractor.is_ready(stream):
                    raise ValueError('声纹录音太短。')
                return unit(list(map(float, self.extractor.compute(stream))))
        if self.cfg.offline or not self.cfg.voiceprint_url:
            raise ValueError('请配置声纹提取服务 VOICEPRINT_URL。')
        payload = self.upload(path, self.cfg.voiceprint_url, '/embed', self.cfg.voiceprint_key, 30)
        if not isinstance(payload, dict) or payload.get('model', 'default') != self.cfg.voiceprint_model:
            raise ValueError('声纹模型与注册库不一致。')
        return unit(payload.get('embedding'))

    @staticmethod
    def upload(path, url, route, key, timeout):
        with api_client(timeout) as client, path.open('rb') as source:
            response = client.post(url.rstrip('/') + route, headers=auth(key), files={'file': ('audio.wav', source, 'audio/wav')})
            response.raise_for_status()
            return response.json()

    def diarize(self, path, duration, count=0):
        cfg = self.cfg
        if not cfg.diarization:
            raise RuntimeError('说话人分离未配置。')
        if cfg.sherpa:
            rows = self.offline_turns(path, count)
            model = None
        elif cfg.diarization_backend == 'http':
            payload = self.upload(path, cfg.diarization_url, '/diarize', cfg.diarization_key, 120)
            rows = payload.get('turns') if isinstance(payload, dict) else payload
            model = payload.get('embedding_model', 'default') if isinstance(payload, dict) else 'default'
        else:
            if self.pipeline is None:
                import torch
                from pyannote.audio import Pipeline
                self.pipeline = Pipeline.from_pretrained(cfg.diarization_model, use_auth_token=cfg.diarization_key or None)
                if self.pipeline is None:
                    raise RuntimeError('说话人模型加载失败。')
                self.pipeline.to(torch.device(cfg.diarization_device))
            annotation = self.pipeline(str(path))
            rows = [{'start': region.start, 'end': region.end, 'speaker': label}
                    for region, _, label in annotation.itertracks(yield_label=True)]
            model = None
        if not isinstance(rows, list) or len(rows) > 50000:
            raise ValueError('说话人服务返回格式错误。')
        turns = []
        for row in rows:
            start, end, label = row['start'], row['end'], row['speaker']
            if not (type(start) in (int, float) and type(end) in (int, float) and math.isfinite(start) and math.isfinite(end)
                    and isinstance(label, str) and 1 <= len(label) <= 100 and not any(ord(x) < 32 for x in label)):
                raise ValueError('说话人时间段或标签无效。')
            start, end = max(start, 0), min(end, duration)
            if end <= start:
                continue
            score = row.get('confidence')
            score = score if type(score) in (int, float) and 0 <= score <= 1 else None
            embedding = row.get('embedding') if model == cfg.voiceprint_model else None
            try:
                embedding = unit(embedding) if embedding is not None else None
            except ValueError:
                embedding = None
            turns.append(Turn(start, end, label, score, embedding))
        return turns

    def match(self, turns, regions, wav, temp, registry):
        # One representative clean clip per speaker keeps the number of calls bounded.
        samples = {}
        for start, end, labels in regions:
            if len(labels) == 1 and end - start >= RATE:
                label = labels[0]
                if label not in samples or end - start > samples[label][1] - samples[label][0]:
                    samples[label] = (start, end)
        embeddings = {}
        for turn in turns:
            if turn.label in samples and turn.embedding and turn.end - turn.start >= 1:
                if turn.label not in embeddings or turn.end - turn.start > embeddings[turn.label][0]:
                    embeddings[turn.label] = (turn.end - turn.start, turn.embedding)
        result = {}
        for label, (start, end) in sorted(samples.items(), key=lambda p: p[1][1] - p[1][0], reverse=True)[:32]:
            if self.cfg.enrollment:
                write_wav(temp, read_pcm(wav, start, min(end, start + 8 * RATE)))
                try:
                    vector = self.embed(temp)
                except Exception:
                    log.warning('Skipped unavailable speaker embedding')
                    continue
            elif label in embeddings:
                _, vector = embeddings[label]
            else:
                continue
            match = registry.identify(vector, self.cfg.speaker_threshold)
            if match:
                result[label] = match
        return result


def regions_for(turns, total):
    """Sweep time boundaries. Overlap has multiple labels and no assigned identity."""
    events = {0: [], total: []}
    for turn in turns:
        start, end = round(turn.start * RATE), round(turn.end * RATE)
        if end > start:
            events.setdefault(start, []).append((turn.label, 1))
            events.setdefault(end, []).append((turn.label, -1))
    active, result = {}, []
    last = 0
    for sample, changes in sorted(events.items()):
        if sample > last:
            labels = tuple(sorted(active))
            if result and result[-1][2] == labels:
                result[-1] = (result[-1][0], sample, labels)
            else:
                result.append((last, sample, labels))
        for label, delta in changes:
            active[label] = active.get(label, 0) + delta
            if active[label] == 0:
                del active[label]
        last = sample
    return result
