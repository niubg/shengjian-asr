"""Only parse the supported audio containers and normalize them to seekable PCM."""
import shutil
import subprocess
import wave

RATE = 16000
BYTES_PER_SECOND = RATE * 2


def has_space(path, free_mb, extra_bytes=0):
    return shutil.disk_usage(path).free >= free_mb * 1024 * 1024 + extra_bytes


def audio_format(path):
    with path.open('rb') as source:
        header = source.read(16)
    if header[:4] in (b'RIFF', b'RF64') and header[8:12] == b'WAVE':
        return 'wav', 'audio/wav'
    if header[:4] == b'fLaC':
        return 'flac', 'audio/flac'
    if header[:4] == b'OggS':
        return 'ogg', 'audio/ogg'
    if header[4:8] == b'ftyp':
        return 'mov', 'audio/mp4'
    if header.startswith(b'\x1aE\xdf\xa3'):
        return 'matroska', 'audio/webm'
    if len(header) >= 2 and header[0] == 255 and header[1] & 246 == 240:
        return 'aac', 'audio/aac'
    if header[:3] == b'ID3' or len(header) >= 2 and header[0] == 255 and header[1] & 224 == 224:
        return 'mp3', 'audio/mpeg'
    raise ValueError('无法解码，请上传有效的 WAV、MP3、M4A、FLAC、OGG、AAC、MP4 或 WebM 文件。')


def normalize(source, target, max_seconds):
    demuxer, _ = audio_format(source)
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-y', '-protocol_whitelist', 'file', '-f', demuxer]
    if demuxer == 'mov':
        command += ['-enable_drefs', '0']
    command += ['-i', str(source), '-map', '0:a:0', '-vn', '-sn', '-dn', '-t', str(max_seconds + 1),
                '-ac', '1', '-ar', str(RATE), '-c:a', 'pcm_s16le', str(target)]
    try:
        result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600)
    except FileNotFoundError as exc:
        raise RuntimeError('未安装 FFmpeg。') from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('音频解码超时。') from exc
    if result.returncode:
        raise ValueError('无法解码音频，请检查文件是否损坏或包含音轨。')
    with wave.open(str(target), 'rb') as wav:
        frames = wav.getnframes()
    if not frames or frames > max_seconds * RATE:
        raise ValueError('音频为空或超过最大时长。')
    return frames


def write_wav(path, pcm):
    with wave.open(str(path), 'wb') as wav:
        wav.setparams((1, 2, RATE, 0, 'NONE', 'not compressed'))
        wav.writeframes(pcm)


def read_pcm(wav, start, end):
    wav.setpos(start)
    return wav.readframes(end - start)


def audio_mime(path):
    try:
        return audio_format(path)[1]
    except ValueError:
        return 'application/octet-stream'
