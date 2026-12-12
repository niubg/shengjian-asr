"""python examples/submit.py meeting.wav --model 0.6B"""
import argparse
import os
import time
import uuid
from pathlib import Path

import httpx


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('file', type=Path)
    parser.add_argument('--model', choices=('0.6B', '1.7B'), default='0.6B')
    parser.add_argument('--key', help='Reuse this submission identifier when retrying after a network error.')
    args = parser.parse_args()
    api = os.getenv('ASR_API', 'http://127.0.0.1:8000')
    key = os.getenv('ASR_ACCESS_KEY')
    headers = {'Authorization': 'Bearer ' + key} if key else {}
    request_key = args.key or uuid.uuid4().hex
    print('Idempotency-Key', request_key, flush=True)
    with httpx.Client(base_url=api, headers=headers, timeout=120, follow_redirects=False) as c:
        with args.file.open('rb') as source:
            result = c.post('/api/jobs', files={'file': (args.file.name, source)}, data={'model': args.model},
                            headers={'Idempotency-Key': request_key}).raise_for_status().json()
        path = '/api/jobs/' + result['id']
        print(path, flush=True)
        while result['status'] not in ('done', 'failed', 'cancelled'):
            time.sleep(2)
            result = c.get(path).raise_for_status().json()
        if result['status'] != 'done':
            raise SystemExit(result.get('error') or result['status'])
        print(c.get(path + '/export?format=txt').raise_for_status().text)


if __name__ == '__main__':
    main()
