"""Local authenticated container readiness check. Never log credentials."""
import http.client
import json
import os
import sys
from urllib.parse import urlsplit


def main():
    host = urlsplit(os.getenv('ASR_ORIGIN', '')).netloc or 'localhost'
    key = os.getenv('ASR_ACCESS_KEY')
    headers = {'Host': host}
    if key:
        headers['Authorization'] = 'Bearer ' + key
    conn = http.client.HTTPConnection('127.0.0.1', int(os.getenv('ASR_PORT', '8000')), timeout=7)
    try:
        conn.request('GET', '/api/health', headers=headers)
        response = conn.getresponse()
        if response.status != 200 or json.load(response).get('status') != 'ok':
            sys.exit('ASR readiness check failed. Check model files, settings and FFmpeg.')
    finally:
        conn.close()


if __name__ == '__main__':
    main()
