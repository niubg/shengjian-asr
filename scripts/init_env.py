"""Prepare a private, non-overwriting Compose configuration."""
import os
from pathlib import Path
import secrets


def main():
    root = Path(__file__).resolve().parents[1]
    contents = (root / '.env.example').read_text(encoding='utf-8')
    contents += '\nASR_ACCESS_KEY=' + secrets.token_urlsafe(48) + '\n'
    try:
        descriptor = os.open(root / '.env', os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit('已保留现有 .env，请检查其中的 ASR_ACCESS_KEY 和 ASR_ORIGIN。')
    with os.fdopen(descriptor, 'w', encoding='utf-8') as f:
        f.write(contents)
    print('已创建 .env，使用其中的 ASR_ACCESS_KEY 登录工作台。')


if __name__ == '__main__':
    main()
