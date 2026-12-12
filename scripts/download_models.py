import argparse
from pathlib import Path

from huggingface_hub import snapshot_download


def main():
    parser = argparse.ArgumentParser(description='Download Qwen3-ASR weights before offline deployment.')
    parser.add_argument('--size', choices=('0.6B', '1.7B', 'all'), default='all')
    parser.add_argument('--output', type=Path, default=Path('models'))
    args = parser.parse_args()
    sizes = ('0.6B', '1.7B') if args.size == 'all' else (args.size,)
    for size in sizes:
        name = f'Qwen3-ASR-{size}'
        snapshot_download(repo_id=f'Qwen/{name}', local_dir=args.output / name)


if __name__ == '__main__':
    main()
