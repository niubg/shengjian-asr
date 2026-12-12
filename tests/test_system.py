import asyncio
import io
import json
import os
import struct
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import httpx

# Importing the ASGI module also creates the default app. Keep its files temporary.
module_data = tempfile.TemporaryDirectory()
with patch.dict(os.environ, ASR_DATA_DIR=module_data.name):
    from asr_system.app import create_app

from asr_system.audio import RATE
from asr_system.config import Settings
from asr_system.db import now
from asr_system.engines import llm_correct
from asr_system.speakers import Turn


def pcm(seconds, level=1800):
    return struct.pack('<h', level) * round(RATE * seconds)


def audio(seconds):
    file = io.BytesIO()
    with wave.open(file, 'wb') as wav:
        wav.setparams((1, 2, RATE, 0, 'NONE', 'not compressed'))
        wav.writeframes(pcm(seconds))
    return file.getvalue()


class Recognizer:
    def __init__(self):
        self.calls = []

    def transcribe(self, path, model, language, context):
        with wave.open(str(path), 'rb') as wav:
            self.calls.append((wav.getnframes(), model, language, context))
        return '今天讨论千问模型和版本 42。', 'Chinese'


class CorrectionRegression(unittest.TestCase):
    def test_correction_keeps_numbers_and_speaker_identity(self):
        cfg = Settings(offline=False, correction_url='http://text', correction_model='adapter-test')
        original = '[SPEAKER_00] 交付 42 件。'
        for candidate in ('[SPEAKER_01] 交付 42 件。', '[SPEAKER_00] 交付 24 件。', '[SPEAKER_00] 交付 42 件！'):
            def request(_):
                return httpx.Response(200, json={'choices': [{'message': {'content': candidate}}]})

            with patch('asr_system.engines.api_client', return_value=httpx.Client(transport=httpx.MockTransport(request))):
                if candidate.endswith('！'):
                    self.assertEqual(llm_correct(original, cfg), candidate)
                else:
                    with self.assertRaisesRegex(ValueError, '数字或说话人标签'):
                        llm_correct(original, cfg)


class APIRegression(unittest.TestCase):
    def run_async(self, test):
        # The executor sandbox intermittently suppresses selector wakeups from
        # other threads. Keep the test loop ticking, including during shutdown.
        async def pulse():
            while True:
                await asyncio.sleep(.01)

        async def run():
            wakeup = asyncio.create_task(pulse())
            try:
                await asyncio.wait_for(test(), 15)
            finally:
                await asyncio.get_running_loop().shutdown_default_executor()
                wakeup.cancel()
        asyncio.run(run())

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = Recognizer()

    def app(self, **kwargs):
        return create_app(Settings(data_dir=Path(self.temp.name), max_upload_mb=1, max_duration_seconds=30, **kwargs), self.engine)

    async def wait_job(self, client, job_id):
        for _ in range(100):
            job = (await client.get('/api/jobs/' + job_id)).json()
            if job['status'] in ('done', 'failed'):
                return job
            await asyncio.sleep(.02)
        self.fail('job did not finish')

    def test_upload_roles_revision_and_audio_range(self):
        async def run():
            app = self.app(offline=False, diarization_backend='http', diarization_url='http://acoustic')
            diarizer = app.state.worker.speakers
            diarizer.diarize = lambda path, duration: [Turn(0, 2, 'A', embedding=[1]+[0]*7),
                                                       Turn(1.5, 3, 'B', embedding=[0, 1]+[0]*6)]
            async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://localhost') as client:
                enrolled = await client.post('/api/speakers', data={'speaker_id':'a','name':'小安','embedding':json.dumps([1]+[0]*7)})
                self.assertEqual(enrolled.status_code, 201, enrolled.text)
                response = await client.post('/api/jobs', files={'file':('中文会议.wav',audio(3),'audio/wav')},
                                             data={'model':'1.7B','speaker_mode':'voiceprint','glossary':json.dumps({'千问':'通义千问'})})
                self.assertEqual(response.status_code, 201, response.text)
                job = await self.wait_job(client, response.json()['id'])
                self.assertEqual(job['status'], 'done', job)
                self.assertEqual([s['speaker'] for s in job['segments']], ['A','OVERLAP','B'])
                self.assertEqual([call[0] for call in self.engine.calls], [24000, 8000, 16000])
                self.assertEqual(self.engine.calls[0][1], '1.7B')
                self.assertEqual(job['segments'][0]['speaker_name'], '小安')
                self.assertNotIn('speaker_name', job['segments'][1])
                self.assertNotIn('通义千问', job['original_text'])
                base = '/api/jobs/' + job['id']
                partial = await client.get(base+'/audio', headers={'Range':'bytes=4-12'})
                self.assertEqual(partial.status_code, 206)
                self.assertEqual(partial.content, audio(3)[4:13])
                self.assertIn('%E4%B8%AD', partial.headers['content-disposition'])
                self.assertIn('[OVERLAP]', (await client.get(base+'/export?format=srt')).text)
                preview = await client.post(base+'/correct', json={'mode':'terms','glossary':{'模型':'系统'}})
                self.assertIn('系统', preview.json()['text'])
                first, second = await asyncio.gather(*(client.put(base+'/text', json={'text':s,'revision':0}) for s in ['one','two']))
                self.assertEqual(sorted([first.status_code,second.status_code]), [200,409])
                self.assertEqual((await client.get(base+'/export?format=srt')).status_code, 409)
                retry = await client.post(base+'/retranscribe', json={'model':'0.6B'})
                self.assertEqual(retry.status_code, 201)
                self.assertEqual((await self.wait_job(client,retry.json()['id']))['status'],'done')
                self.assertEqual((await client.delete(base)).status_code,204)
                self.assertEqual((await client.get(base+'/audio')).status_code,404)
        self.run_async(run)

    def test_limits_and_authenticated_media(self):
        async def stream(data):
            for start in range(0,len(data),65536):
                yield data[start:start+65536]

        async def run():
            app = self.app(access_key='test-only-key')
            headers = {'Authorization':'Bearer test-only-key'}
            async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://localhost') as client:
                self.assertEqual((await client.get('/api/jobs')).status_code,401)
                self.assertEqual((await client.get('/api/jobs',headers={**headers,'Origin':'http://other.invalid'})).status_code,403)
                large = b'--limit\r\nContent-Disposition: form-data; name="file"; filename="big.wav"\r\n\r\n' + b'x'*1400000 + b'\r\n--limit--\r\n'
                result = await client.post('/api/jobs', headers={**headers,'Content-Type':'multipart/form-data; boundary=limit'}, content=stream(large))
                self.assertEqual(result.status_code,413, result.text)
                client.headers.update(headers)
                response = await client.post('/api/jobs',files={'file':('meeting.wav',audio(1),'audio/wav')})
                self.assertEqual(response.status_code,201)
                job = await self.wait_job(client,response.json()['id'])
                self.assertEqual(job['status'],'done')
                self.assertEqual((await client.post('/api/jobs/'+job['id']+'/audio-session')).status_code,204)
                client.headers.pop('Authorization')
                self.assertEqual((await client.get('/api/jobs')).status_code,401)
                audio_url = '/api/jobs/'+job['id']+'/audio'
                self.assertEqual((await client.get(audio_url,headers={'Range':'bytes=-10'})).status_code,206)
                self.assertEqual((await client.get(audio_url,headers={'Range':'bytes=999999-'})).status_code,416)
        self.run_async(run)

    def test_restart_recovers_running_job_and_rejects_duplicate_worker(self):
        async def run():
            app = self.app()
            job_id = '1' * 32
            folder = app.state.worker.path(job_id)
            folder.mkdir(parents=True)
            (folder/'source').write_bytes(audio(1))
            (folder/'parts').mkdir()
            (folder/'parts'/'old.wav').write_bytes(b'old')
            app.state.store.create(dict(id=job_id,status='running',updated_at=now(),model='0.6B',language='',context='',glossary={}), 10)
            live_id = '2' * 32
            recording = app.state.worker.path(live_id)
            recording.mkdir(parents=True)
            (recording/'source').write_bytes(audio(1))
            app.state.store.create(dict(id=live_id,status='recording',updated_at=now(),segments=[]), 10)
            app.state.store.append_recording(live_id, dict(sequence=0,start=0,end=1,original='原文',text='校对文本'))
            duplicate = self.app()
            async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://localhost') as client:
                with self.assertRaisesRegex(RuntimeError,'另一个转写进程'):
                    async with duplicate.router.lifespan_context(duplicate):
                        self.fail('duplicate acquired lock')
                self.assertEqual((await self.wait_job(client,job_id))['status'],'done')
                self.assertEqual(len(self.engine.calls),1)
                self.assertFalse((folder/'parts').exists())
                recovered = app.state.store.get(live_id)
                self.assertEqual((recovered['status'], recovered['duration'], recovered['text']), ('done', 1, '校对文本'))
        self.run_async(run)

    def test_real_websocket_route_flushes_and_does_not_wait_for_ai(self):
        async def run():
            app = self.app(offline=False, correction_url='http://text', correction_model='fake', access_key='token')
            client, server = asyncio.Queue(), asyncio.Queue()
            key = threading.Event()

            def slow_correct(text, cfg):
                key.wait(5)
                return text + '。'

            async def send_json(value):
                await client.put({'type':'websocket.receive','text':json.dumps(value)})

            async def next_message():
                while True:
                    message = await asyncio.wait_for(server.get(),2)
                    event = json.loads(message['text']) if message['type'] == 'websocket.send' else message
                    if event['type'] != 'buffered':
                        return event

            scope = {'type':'websocket','asgi':{'version':'3.0'},'scheme':'ws','path':'/api/realtime',
                     'query_string':b'','headers':[(b'host',b'localhost'),(b'origin',b'http://localhost')],
                     'client':('127.0.0.1',5000),'server':('127.0.0.1',8000),'subprotocols':[]}
            replacement = patch('asr_system.realtime.llm_correct', slow_correct)
            replacement.start()
            self.addCleanup(replacement.stop)
            async with app.router.lifespan_context(app):
                await client.put({'type':'websocket.connect'})
                connection = asyncio.create_task(app(scope,client.get,server.put))
                try:
                    self.assertEqual((await next_message())['type'],'websocket.accept')
                    await send_json({'token':'token'})
                    await send_json({'type':'start','enable_llm_correction':True,'glossary':{'千问':'通义千问'}})
                    ready = await next_message()
                    self.assertEqual(ready['type'],'ready',ready)
                    for chunk in (pcm(.7), pcm(.55,0), pcm(.7)):
                        await client.put({'type':'websocket.receive','bytes':chunk})
                    stable = await next_message()
                    self.assertEqual(stable['type'],'stable',stable)
                    self.assertIn('通义千问',stable['text'])
                    await send_json({'type':'stop'})
                    self.assertEqual((await next_message())['type'],'stable')
                    self.assertEqual((await next_message())['type'],'finished')
                    job = app.state.store.get(ready['job_id'])
                    self.assertEqual(job['status'],'done')
                    self.assertEqual(len(job['segments']),2)
                    self.assertAlmostEqual(job['duration'],1.95)
                finally:
                    key.set()
                    await client.put({'type':'websocket.disconnect','code':1000})
                    await asyncio.wait_for(connection,3)
        self.run_async(run)
