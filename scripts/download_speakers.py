"""Fetch fixed ONNX assets and verify digests before installing them."""
import argparse
import hashlib
import io
import tarfile
from pathlib import Path

import httpx

BASE = 'https://github.com/k2-fsa/sherpa-onnx/releases/download/'
SEGMENT = 'sherpa-onnx-pyannote-segmentation-3-0'
EMBED = '3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx'


def verified(url, digest, cache):
    path = cache / url.rsplit('/', 1)[-1] if cache else None
    data = path.read_bytes() if path else httpx.get(BASE + url, follow_redirects=True, timeout=120).raise_for_status().content
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('下载的文件校验失败。')
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache', type=Path, help='Read the two downloaded upstream files from this folder.')
    parser.add_argument('--output', type=Path, default=Path('models/speakers'))
    args = parser.parse_args()
    archive = verified('speaker-segmentation-models/' + SEGMENT + '.tar.bz2',
                       '24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488', args.cache)
    embed = verified('speaker-recongition-models/' + EMBED,
                     'f1ee61be04000b50392a63442e5dd9feaea7e81dddd494d3647cf1c3d88a1498', args.cache)
    args.output.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive), mode='r:bz2') as bundle:
        for name in ('model.onnx', 'LICENSE'):
            (args.output / name).write_bytes(bundle.extractfile(SEGMENT + '/' + name).read())
    (args.output / 'eres2net.onnx').write_bytes(embed)


if __name__ == '__main__':
    main()
