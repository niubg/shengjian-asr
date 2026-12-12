import os
import importlib.util
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


def string(key, default=''):
    return field(default_factory=lambda: os.getenv(key, default))


def integer(key, default):
    return field(default_factory=lambda: int(os.getenv(key, default)))


def offline_mode():
    value = os.getenv('ASR_OFFLINE', '1').strip().lower()
    if value in ('1', 'true', 'yes', 'on'):
        return True
    if value in ('0', 'false', 'no', 'off'):
        return False
    raise ValueError('ASR_OFFLINE 需要明确设置为 1 或 0。')


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.getenv('ASR_DATA_DIR', 'data')))
    backend: str = string('ASR_BACKEND', 'local')
    offline: bool = field(default_factory=offline_mode)
    device: str = string('ASR_DEVICE', 'auto')
    cpu_dtype: str = string('ASR_CPU_DTYPE', 'auto')
    model_06: str = string('ASR_MODEL_06', './models/Qwen3-ASR-0.6B')
    model_17: str = string('ASR_MODEL_17', './models/Qwen3-ASR-1.7B')
    remote_url: str = string('ASR_REMOTE_URL', 'http://127.0.0.1:8001/v1')
    remote_key: str = string('ASR_REMOTE_KEY')
    correction_url: str = string('CORRECTION_URL')
    correction_key: str = string('CORRECTION_KEY')
    correction_model: str = string('CORRECTION_MODEL')
    diarization_backend: str = string('DIARIZATION_BACKEND', 'auto')
    local_speaker_dir: Path = field(default_factory=lambda: Path(os.getenv('SPEAKER_MODEL_DIR', './models/speakers')))
    diarization_url: str = string('DIARIZATION_URL')
    diarization_key: str = string('DIARIZATION_KEY')
    diarization_model: str = string('DIARIZATION_MODEL')
    diarization_device: str = string('DIARIZATION_DEVICE', 'cpu')
    voiceprint_url: str = string('VOICEPRINT_URL')
    voiceprint_key: str = string('VOICEPRINT_KEY')
    voiceprint_model: str = string('VOICEPRINT_MODEL', 'default')
    voiceprint_dir: Path | None = field(default_factory=lambda: Path(os.environ['VOICEPRINT_DIR']) if os.getenv('VOICEPRINT_DIR') else None)
    speaker_threshold: float = field(default_factory=lambda: float(os.getenv('SPEAKER_THRESHOLD', '0.72')))
    cluster_threshold: float = field(default_factory=lambda: float(os.getenv('CLUSTER_THRESHOLD', '0.5')))
    access_key: str = string('ASR_ACCESS_KEY')
    external_origin: str = string('ASR_ORIGIN')
    client_origins: tuple[str, ...] = field(default_factory=lambda: tuple(
        value.strip() for value in os.getenv('ASR_CLIENT_ORIGINS', '').split(',') if value.strip()))
    max_upload_mb: int = integer('ASR_MAX_UPLOAD_MB', 512)
    max_duration_seconds: int = integer('ASR_MAX_DURATION_SECONDS', 14400)
    max_pending: int = integer('ASR_MAX_PENDING', 32)
    min_free_mb: int = integer('ASR_MIN_FREE_MB', 128)
    realtime_max_seconds: int = integer('REALTIME_MAX_SECONDS', 3600)
    realtime_max_clients: int = integer('REALTIME_MAX_CLIENTS', 2)
    realtime_segment_seconds: int = integer('REALTIME_SEGMENT_SECONDS', 12)
    realtime_window_seconds: int = integer('REALTIME_WINDOW_SECONDS', 3)
    realtime_idle_seconds: int = integer('REALTIME_IDLE_SECONDS', 30)
    chunk_seconds: int = 30

    def __post_init__(self):
        if self.cpu_dtype not in ('auto', 'float32', 'bfloat16'):
            raise ValueError('ASR_CPU_DTYPE 仅支持 auto、float32 或 bfloat16。')
        if self.backend not in ('local', 'remote') or self.diarization_backend not in ('none', 'http', 'pyannote', 'auto', 'sherpa'):
            raise ValueError('模型后端配置无效。')
        if min(self.max_upload_mb, self.max_duration_seconds, self.max_pending, self.realtime_max_clients,
               self.realtime_max_seconds, self.realtime_idle_seconds, self.min_free_mb) < 1:
            raise ValueError('资源限制必须为正数。')
        if not 1 <= self.realtime_window_seconds <= self.realtime_segment_seconds <= 30 or not 1 <= self.chunk_seconds <= 30:
            raise ValueError('转写窗口必须在 1–30 秒内，实时预览窗口不能超过分段上限。')
        if not 0 < self.speaker_threshold <= 1:
            raise ValueError('SPEAKER_THRESHOLD 必须在 (0, 1]。')
        if not 0 < self.cluster_threshold <= 1:
            raise ValueError('CLUSTER_THRESHOLD 必须在 (0, 1]。')
        if self.client_origins and not self.access_key:
            raise ValueError('第三方前端接入必须设置 ASR_ACCESS_KEY。')
        if self.external_origin and self.external_origin in self.client_origins:
            raise ValueError('ASR_CLIENT_ORIGINS 仅填写与工作台不同的第三方来源。')
        origins = tuple(self.client_origins) + ((self.external_origin,) if self.external_origin else ())
        for value in origins:
            origin = urlsplit(value)
            if (origin.scheme not in ('http', 'https') or not origin.hostname or origin.username is not None
                    or value != f'{origin.scheme}://{origin.netloc}' or '*' in value or not value.isascii()
                    or any(c.isspace() or c in '\\,%' for c in value) or origin.port == 0):
                raise ValueError('访问来源必须是精确的站点地址，不能带路径或通配符。')
            if origin.hostname not in ('localhost', '127.0.0.1', '::1') and not self.access_key:
                raise ValueError('外部站点需设置 ASR_ACCESS_KEY。')
            if value in self.client_origins and origin.scheme != 'https' and origin.hostname not in ('localhost', '127.0.0.1', '::1'):
                raise ValueError('外部前端必须使用 HTTPS。')

    def model_path(self, model):
        return {'0.6B': self.model_06, '1.7B': self.model_17}[model]

    @property
    def ai_correction(self):
        return bool(not self.offline and self.correction_url and self.correction_model)

    @property
    def sherpa(self):
        return (self.diarization_backend in ('auto', 'sherpa') and
                all((self.local_speaker_dir / name).is_file() for name in ('model.onnx', 'eres2net.onnx')) and
                all(importlib.util.find_spec(name) for name in ('sherpa_onnx', 'numpy')))

    @property
    def enrollment(self):
        return bool(self.sherpa or (not self.offline and self.voiceprint_url))

    @property
    def diarization(self):
        return bool(self.sherpa or self.diarization_backend == 'http' and not self.offline and self.diarization_url or
                    self.diarization_backend == 'pyannote' and self.diarization_model and
                    (not self.offline or Path(self.diarization_model).is_file()))

    @property
    def voiceprint(self):
        return bool(self.sherpa or self.diarization and not self.offline and (self.voiceprint_url or self.diarization_backend == 'http'))
