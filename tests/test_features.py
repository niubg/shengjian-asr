import asyncio
import io
import json
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

import httpx
import test_system as fixtures

from asr_system.app import create_app
from asr_system.config import Settings
from asr_system.engines import EngineError
from asr_system.speakers import SpeakerPipeline


class FeatureTests(unittest.TestCase):
    setUp = fixtures.APIRegression.setUp
    app = fixtures.APIRegression.app
    run_async = fixtures.APIRegression.run_async
    wait_job = fixtures.APIRegression.wait_job

    @staticmethod
    def client(app):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost')

    async def connect(self, app, messages, origin='http://localhost'):
        queue = asyncio.Queue()
        await queue.put({'type': 'websocket.connect'})
        for item in messages:
            if item is None:
                await queue.put({'type': 'websocket.disconnect', 'code': 1006})
            elif isinstance(item, bytes):
                await queue.put({'type': 'websocket.receive', 'bytes': item})
            else:
                await queue.put({'type': 'websocket.receive', 'text': json.dumps(item)})
        events = []

        async def send(event):
            events.append(json.loads(event['text']) if 'text' in event else event)

        scope = {'type': 'websocket', 'asgi': {'version': '3.0'}, 'scheme': 'ws', 'path': '/api/realtime',
                 'query_string': b'', 'headers': [(b'host', b'localhost'), (b'origin', origin.encode())],
                 'client': ('127.0.0.1', 5001), 'server': ('127.0.0.1', 8000), 'subprotocols': []}
        await asyncio.wait_for(app(scope, queue.get, send), 5)
        return events

    def test_third_party_grants_cors_isolation_and_idempotency(self):
        async def run():
            origin = 'https://app.example.org'
            app = self.app(access_key='private', client_origins=(origin, 'https://second.example.org'))
            async with app.router.lifespan_context(app), self.client(app) as c:
                admin = {'Authorization': 'Bearer private'}
                cors = {'origin': origin, 'sec-fetch-site': 'cross-site'}
                preflight = await c.options('/api/jobs', headers={**cors, 'access-control-request-method': 'POST',
                                          'access-control-request-headers': 'authorization,idempotency-key'})
                self.assertEqual(preflight.status_code, 200)
                self.assertEqual(preflight.headers['access-control-allow-origin'], origin)

                async def grant(subject):
                    result = await c.post('/api/client-tokens', headers=admin, json={'subject': subject, 'origin': origin})
                    self.assertEqual(result.status_code, 201, result.text)
                    return {**cors, 'Authorization': 'Bearer ' + result.json()['token']}

                alice, bob = await grant('alice'), await grant('bob')
                self.assertEqual((await c.get('/api/jobs', headers={**admin, **cors})).status_code, 401)
                self.assertEqual((await c.get('/api/jobs', headers={**alice, 'origin': 'https://second.example.org'})).status_code, 401)
                self.assertEqual((await c.get('/api/jobs', headers={**alice, 'origin': 'https://bad.org'})).status_code, 403)
                self.assertEqual((await c.get('/api/speakers', headers=alice)).status_code, 403)
                self.assertEqual((await c.post('/api/client-tokens', headers=alice, json={})).status_code, 403)
                with patch('asr_system.access.time.time', return_value=time.time() + 1000):
                    self.assertEqual((await c.get('/api/jobs', headers=alice)).status_code, 401)

                async def upload(subject, duration=1):
                    return await c.post('/api/jobs', files={'file': ('secret.wav', fixtures.audio(duration))},
                                        headers={**subject, 'Idempotency-Key': 'retry-1'})

                first, repeat = await asyncio.gather(upload(alice), upload(alice))
                self.assertEqual(first.status_code, 201, first.text)
                self.assertEqual(first.json()['id'], repeat.json()['id'])
                self.assertEqual((await upload(alice, 2)).status_code, 409)
                url = '/api/jobs/' + first.json()['id']
                self.assertEqual((await c.get('/api/jobs', headers=bob)).json(), [])
                self.assertEqual((await c.get(url, headers=bob)).status_code, 404)
                self.assertEqual((await c.get(url + '/audio', headers=bob)).status_code, 404)
                self.assertEqual((await c.put(url + '/text', headers=bob, json={'text': 'other', 'revision': 0})).status_code, 404)
                self.assertEqual((await c.delete(url, headers=bob)).status_code, 404)
                self.assertEqual((await c.post(url + '/cancel', headers=bob)).status_code, 404)
                self.assertEqual((await c.get(url + '/audio', headers=alice)).status_code, 200)
                self.assertEqual((await c.post(url + '/audio-session', headers=alice)).status_code, 403)
                self.assertEqual((await c.get(url, headers=await grant('alice'))).status_code, 200)
                self.assertNotEqual((await upload(bob)).json()['id'], first.json()['id'])
                events = await self.connect(app, [{'token': alice['Authorization'][7:]}, {'type': 'start'},
                                                  fixtures.pcm(.6), {'type': 'stop'}], origin)
                self.assertEqual(events[-2]['status'], 'done', events)
                live = '/api/jobs/' + events[-2]['job_id']
                self.assertEqual((await c.get(live, headers=alice)).status_code, 200)
                self.assertEqual((await c.get(live, headers=bob)).status_code, 404)
                denied = await self.connect(app, [{'token': 'private'}], origin)
                self.assertEqual(denied[-1]['code'], 1008)
        self.run_async(run)

    def test_cancel_queued_and_running_does_not_overwrite_terminal_state(self):
        async def run():
            entered, release = threading.Event(), threading.Event()
            def recognize(*args):
                entered.set()
                release.wait(4)
                return '不应覆盖取消结果', 'Chinese'

            self.engine.transcribe = recognize
            app = self.app()
            async with app.router.lifespan_context(app), self.client(app) as c:
                async def submit():
                    r = await c.post('/api/jobs', files={'file': ('audio.wav', fixtures.audio(1))})
                    return '/api/jobs/' + r.json()['id']
                try:
                    url = await submit()
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    other = await submit()
                    self.assertEqual((await c.post(other + '/cancel')).json()['status'], 'cancelled')
                    self.assertEqual((await c.post(url + '/cancel')).json()['status'], 'cancelling')
                    self.assertEqual((await c.delete(url)).status_code, 409)
                finally:
                    release.set()
                for _ in range(50):
                    if (await c.get(url)).json()['status'] == 'cancelled':
                        break
                    await asyncio.sleep(.02)
                self.assertEqual(len((await c.get('/api/jobs?status=cancelled')).json()), 2)
                self.assertEqual((await c.post(url + '/retranscribe', json={})).status_code, 201)
        self.run_async(run)

    def test_edit_restore_export_privacy_and_search(self):
        async def run():
            app = self.app()
            async with app.router.lifespan_context(app), self.client(app) as c:
                r = await c.post('/api/jobs', files={'file': ('a <b>.wav', fixtures.audio(1))},
                                 data={'language': 'Cantonese', 'glossary': json.dumps({'千问': '通义千问'})})
                job = await self.wait_job(c, r.json()['id'])
                path = '/api/jobs/' + job['id']
                self.assertEqual(len((await c.get('/api/jobs?q=通义&status=done')).json()), 1)
                preview = (await c.post(path + '/correct', json={'glossary': {'千问': '通义千问', '模型': '系统'}})).json()
                self.assertIn('通义千问系统', preview['text'])
                self.assertNotIn('通义通义', preview['text'])
                update = {'text': '决定让负责人联系 13812345678 和 me@example.org', 'name': '千问', 'revision': 0}
                changed = (await c.put(path + '/segments/0', json=update)).json()
                self.assertFalse(changed['edited'])
                self.assertEqual(changed['original_text'], job['original_text'])
                self.assertEqual((await c.put(path + '/segments/0', json=update)).status_code, 409)
                vtt = await c.get(path + '/export?format=vtt')
                self.assertTrue(vtt.text.startswith('WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.000'))
                self.assertIn('[千问]', vtt.text)
                redacted = (await c.get(path + '/export?format=redacted')).text
                self.assertNotIn('13812345678', redacted)
                self.assertNotIn('me@example.org', redacted)
                word = await c.get(path + '/export?format=docx')
                with zipfile.ZipFile(io.BytesIO(word.content)) as z:
                    xml = ElementTree.fromstring(z.read('word/document.xml'))
                    self.assertIn(changed['text'], ''.join(xml.itertext()))
                notes = await c.post(path + '/analysis', json={'revision': 1})
                self.assertIn('负责人', notes.json()['text'])
                self.assertEqual((await c.post(path + '/analysis', json={'revision': 1, 'mode': 'summary'})).status_code, 422)
                new = await c.put(path + '/text', json={'revision': 1, 'text': '[千问] 通义千问 千问'})
                self.assertNotIn('notes', new.json())
                self.assertEqual((await c.get(path + '/export?format=vtt')).status_code, 409)
                self.assertEqual((await c.post(path + '/correct', json={})).json()['text'], '[千问] 通义千问 通义千问')
                restored = await c.post(path + '/restore', json={'revision': 2, 'index': 0})
                self.assertEqual(restored.json()['text'], job['text'])
                self.assertEqual(restored.json()['segments'], job['segments'])
                self.assertEqual((await c.get(path + '/export?format=srt')).status_code, 200)
                self.assertEqual((await c.post(path + '/restore', json={'revision': 2})).status_code, 409)
        self.run_async(run)

    def test_live_disconnect_silence_and_partial_inference_failure(self):
        async def run():
            app = self.app()
            async with app.router.lifespan_context(app), self.client(app) as c:
                start = {'type': 'start'}
                events = await self.connect(app, [start, fixtures.pcm(.61), None])
                saved = app.state.store.get(events[1]['job_id'])
                self.assertEqual(saved['status'], 'done')
                self.assertAlmostEqual(saved['duration'], .61)
                self.assertTrue(saved['warning'])
                silent = await self.connect(app, [start, fixtures.pcm(.7, 0), {'type': 'stop'}])
                self.assertEqual(silent[-2]['status'], 'failed')
                with patch.object(self.engine, 'transcribe', side_effect=[('第一段', 'Chinese'), EngineError('错误')]):
                    events = await self.connect(app, [start, fixtures.pcm(.7), {'type': 'final'}, fixtures.pcm(.7), {'type': 'stop'}])
                path = '/api/jobs/' + events[1]['job_id']
                saved = (await c.get(path)).json()
                self.assertEqual(saved['status'], 'failed')
                self.assertEqual(saved['error'], '错误')
                self.assertEqual((await c.get(path + '/export')).text, '第一段')
        self.run_async(run)

    def test_startup_preserves_unknown_recordings_and_checks_model(self):
        async def run():
            root = Path(self.temp.name)
            app = create_app(Settings(data_dir=root, model_06=str(root / 'not-installed'), model_17=str(root / 'absent')))
            old, removed = (app.state.worker.path(c * 32) for c in '34')
            for path in (old, removed):
                path.mkdir(parents=True)
                (path/'source').write_bytes(fixtures.audio(1))
            with app.state.store.connect(write=True) as db:
                db.execute('INSERT INTO pending_deletions VALUES(?)', (removed.name,))
            async with app.router.lifespan_context(app), self.client(app) as c:
                self.assertTrue((old/'source').exists())
                self.assertFalse(removed.exists())
                self.assertEqual((await c.get('/api/health')).json()['status'], 'degraded')
                result = await c.post('/api/jobs', files={'file': ('audio.wav', fixtures.audio(1))})
                self.assertEqual(result.status_code, 503)
                self.assertEqual((await c.get('/api/jobs')).json(), [])
        self.run_async(run)

    def test_voiceprint_dimensions_and_malformed_embedding(self):
        app = self.app()
        registry = app.state.worker.registry
        registry.enroll('s1', 'A', [1] + [0]*7)
        with self.assertRaises(ValueError):
            registry.enroll('s2', 'B', [1] + [0]*8)
        pipeline = SpeakerPipeline(Settings(offline=False, diarization_backend='http', diarization_url='http://service'))
        pipeline.upload = lambda *args: {'turns': [{'start': 0, 'end': 1, 'speaker': 'S', 'embedding': [0]}]}
        turn = pipeline.diarize(None, 1)[0]
        self.assertIsNone(turn.embedding)
        self.assertEqual(turn.label, 'S')

    def test_priority_fifo_and_schedule_survive_restart(self):
        async def run():
            app = self.app()
            async with app.router.lifespan_context(app), self.client(app) as c:
                future = int(time.time()) + 7200
                ids = []
                for priority in (0, 9, 9, 5):
                    result = await c.post('/api/jobs', files={'file': ('scheduled.wav', fixtures.audio(1))},
                                          data={'run_at': str(future), 'priority': str(priority)})
                    self.assertEqual(result.status_code, 201, result.text)
                    ids.append(result.json()['id'])
                self.assertIsNone(app.state.store.claim())
                await c.post('/api/jobs/' + ids[-1] + '/cancel')
            restarted = self.app()
            store = restarted.state.store
            store.recover(lambda job_id: 0)
            self.assertIsNone(store.claim())
            with patch('asr_system.db.time.time', return_value=future + 1):
                self.assertEqual([store.claim()['id'] for _ in range(3)], [ids[1], ids[2], ids[0]])
                self.assertIsNone(store.claim())
                self.assertEqual(store.get(ids[-1])['status'], 'cancelled')
        self.run_async(run)

    def test_realtime_pause_and_voiceprint(self):
        async def run():
            with patch.object(Settings, 'sherpa', True):
                app = self.app()
                worker = app.state.worker
                vector = [1] + [0]*7
                worker.registry.enroll('a', '小安', vector)
                worker.speakers.embed = lambda _: vector
                async with app.router.lifespan_context(app):
                    events = await self.connect(app, [
                        {'type': 'start', 'speaker_mode': 'voiceprint'}, fixtures.pcm(1), fixtures.pcm(1),
                        {'type': 'pause'}, {'type': 'ping'}, {'type': 'resume'}, fixtures.pcm(.5), {'type': 'stop'}])
                    stable = [item for item in events if item['type'] == 'stable']
                    self.assertEqual(stable[0]['speaker_name'], '小安')
                    self.assertNotIn('speaker_name', stable[1])
                    self.assertEqual([e['type'] for e in events if e['type'] in ('paused','pong','resumed')],
                                     ['paused','pong','resumed'])
                    saved = app.state.store.get(events[1]['job_id'])
                    self.assertAlmostEqual(saved['duration'], 2.5)
                    self.assertEqual(saved['size'], 80044)
                    self.assertIn('[小安]', saved['text'])
        self.run_async(run)

    def test_analysis_model_translation_and_stale_result(self):
        async def run():
            app = self.app(offline=False, correction_url='http://text', correction_model='text-model')
            async with app.router.lifespan_context(app), self.client(app) as c:
                result = await c.post('/api/jobs', files={'file': ('demo.wav', fixtures.audio(1))})
                job = await self.wait_job(c, result.json()['id'])
                url = '/api/jobs/' + job['id']
                def reply(request):
                    self.assertEqual(request.url.path, '/chat/completions')
                    return httpx.Response(200, json={'choices':[{'message':{'content':'Review version 42.'}}]})
                with patch('asr_system.documents.api_client', return_value=httpx.Client(transport=httpx.MockTransport(reply))):
                    r = await c.post(url + '/analysis', json={'mode':'translate', 'target':'English', 'revision':0})
                self.assertEqual(r.json()['text'], 'Review version 42.')
                self.assertEqual((await c.get(url + '/export?format=translation')).text, 'Review version 42.')
                await c.put(url + '/text', json={'revision':0, 'text':'新版'})
                self.assertEqual((await c.post(url + '/analysis', json={'mode':'summary', 'revision':0})).status_code, 409)
                self.assertEqual((await c.get(url + '/export?format=translation')).status_code, 409)
        self.run_async(run)
