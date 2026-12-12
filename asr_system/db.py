import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc).isoformat()


class Conflict(ValueError):
    pass


class Store:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS live_segments (job_id TEXT, seq INTEGER, payload TEXT, PRIMARY KEY (job_id,seq))')
            db.execute('CREATE TABLE IF NOT EXISTS pending_deletions (job_id TEXT PRIMARY KEY)')
            db.execute('''CREATE TABLE IF NOT EXISTS submissions (
                owner TEXT, key TEXT, digest TEXT NOT NULL, job_id TEXT NOT NULL UNIQUE, PRIMARY KEY(owner,key))''')
            db.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs(json_extract(payload, '$.status'))")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_owner ON jobs(json_extract(payload, '$.owner'))")

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                if write:
                    db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    def create(self, job, limit, submission=None):
        with self.connect(write=True) as db:
            if submission:
                key, digest = submission
                identity = job.get('owner', '')
                row = db.execute('SELECT digest, job_id FROM submissions WHERE owner=? AND key=?', (identity, key)).fetchone()
                if row:
                    if row[0] != digest:
                        raise Conflict('此 Idempotency-Key 已绑定不同的文件或转写参数。')
                    return self.load(db, row[1])
                db.execute('INSERT INTO submissions VALUES (?,?,?,?)', (identity, key, digest, job['id']))
            pending = db.execute("SELECT count(*) FROM jobs WHERE json_extract(payload, '$.status') IN ('queued','running','recording','cancelling')").fetchone()[0]
            if pending >= limit:
                raise Conflict('任务队列已满，请稍后重试。')
            db.execute('INSERT INTO jobs VALUES (?, ?)', (job['id'], json.dumps(job, ensure_ascii=False)))
        return job

    @staticmethod
    def load(db, job_id):
        row = db.execute('SELECT payload FROM jobs WHERE id=?', (job_id,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def save(db, job):
        job['updated_at'] = now()
        db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps(job, ensure_ascii=False), job['id']))
        return job

    def get(self, job_id):
        with self.connect() as db:
            return self.load(db, job_id)

    def pending_deletions(self):
        with self.connect() as db:
            return [job_id for job_id, in db.execute('SELECT job_id FROM pending_deletions')]

    def deletion_complete(self, job_id):
        with self.connect(write=True) as db:
            db.execute('DELETE FROM pending_deletions WHERE job_id=?', (job_id,))

    def list(self, limit, offset, owner='', status='', query=''):
        filters, args = [], []
        if owner:
            filters.append("json_extract(payload, '$.owner')=?")
            args.append(owner)
        if status:
            filters.append("json_extract(payload, '$.status')=?")
            args.append(status)
        if query:
            filters.append("""(instr(lower(json_extract(payload, '$.filename')), lower(?)) > 0
                            OR instr(lower(json_extract(payload, '$.text')), lower(?)) > 0)""")
            args.extend([query, query])
        where = ' WHERE ' + ' AND '.join(filters) if filters else ''
        with self.connect() as db:
            rows = db.execute('''SELECT json_remove(payload, '$.segments', '$.speaker_turns', '$.text',
                              '$.original_text', '$.history', '$.glossary', '$.context', '$.notes',
                              '$.translation', '$.owner') FROM jobs''' + where +
                              ' ORDER BY rowid DESC LIMIT ? OFFSET ?', (*args, limit, offset)).fetchall()
            return [json.loads(row[0]) for row in rows]

    def cancel(self, job_id):
        with self.connect(write=True) as db:
            job = self.load(db, job_id)
            if not job:
                raise KeyError(job_id)
            if job['status'] in ('cancelled', 'cancelling'):
                return job
            if job['status'] not in ('queued', 'running'):
                raise Conflict('只可取消排队或转写中的文件任务。')
            job['status'] = 'cancelled' if job['status'] == 'queued' else 'cancelling'
            return self.save(db, job)

    def cancelling(self, job_id):
        with self.connect() as db:
            return bool(db.execute("SELECT 1 FROM jobs WHERE id=? AND json_extract(payload, '$.status')='cancelling'", (job_id,)).fetchone())

    def recover(self, live_duration):
        # The process owns the data directory lock before this method runs.
        with self.connect(write=True) as db:
            for (raw,) in db.execute("SELECT payload FROM jobs WHERE json_extract(payload, '$.status') IN ('running','recording','cancelling')").fetchall():
                job = json.loads(raw)
                if job['status'] == 'cancelling':
                    job.update(status='cancelled')
                elif job['status'] == 'running':
                    job.update(status='queued', progress=0, segments=[], error=None)
                else:
                    self.complete_recording(db, job, live_duration(job['id']), '服务中断，已保留最后提交的实时片段。')
                    continue
                self.save(db, job)

    def append_recording(self, job_id, segment):
        with self.connect(write=True) as db:
            db.execute('INSERT INTO live_segments VALUES (?,?,?)', (job_id, segment['sequence'], json.dumps(segment, ensure_ascii=False)))

    def complete_recording(self, db, job, duration, warning, error=None):
        from .worker import transcripts
        rows = db.execute('SELECT payload FROM live_segments WHERE job_id=? ORDER BY seq', (job['id'],))
        segments = [json.loads(raw) for raw, in rows] or job.get('segments', [])
        if not segments:
            error = error or ('没有识别出语音，可检查录音后重新转写。' if duration else '录音没有接收到音频。')
        job.update(status='failed' if error else 'done', progress=100, duration=duration, warning=warning,
                   size=round(duration * 32000) + 44 if duration else 0, error=error, segments=segments, **transcripts(segments))
        self.save(db, job)
        db.execute('DELETE FROM live_segments WHERE job_id=?', (job['id'],))

    def finish_recording(self, job_id, duration, warning=None, error=None):
        with self.connect(write=True) as db:
            job = self.load(db, job_id)
            self.complete_recording(db, job, duration, warning, error)

    def claim(self):
        with self.connect(write=True) as db:
            row = db.execute("""SELECT payload FROM jobs WHERE json_extract(payload, '$.status')='queued'
                              AND coalesce(json_extract(payload, '$.run_at'), 0) <= ?
                              ORDER BY coalesce(json_extract(payload, '$.priority'), 0) DESC, rowid LIMIT 1""",
                             (time.time(),)).fetchone()
            if row:
                job = json.loads(row[0])
                job.update(status='running', progress=1, error=None)
                return self.save(db, job)

    def update(self, job_id, **changes):
        with self.connect(write=True) as db:
            job = self.load(db, job_id)
            if job is None:
                raise KeyError(job_id)
            if job['status'] == 'cancelling':
                job['status'] = 'cancelled'
            else:
                job.update(changes)
            return self.save(db, job)

    def revise(self, job_id, revision, mode, mutate):
        with self.connect(write=True) as db:
            job = self.load(db, job_id)
            if job is None:
                raise KeyError(job_id)
            current = job.get('revision', 0)
            if job['status'] != 'done' or current != revision:
                raise Conflict('任务尚未完成，或文本已被修改。请重新打开任务后保存。')
            before = {'at': now(), 'mode': mode, 'text': job['text'], 'edited': job.get('edited', False)}
            if mode in ('segment', 'restore'):
                before['segments'] = job['segments']
            if mutate(job):
                if len(job['text']) > 500000:
                    raise ValueError('正文过长。')
                history = job.get('history', []) + [before]
                history = history[-20:]
                while len(history) > 1 and len(json.dumps(history, ensure_ascii=False).encode()) > 4000000:
                    history.pop(0)
                job.update(revision=current + 1, history=history)
                job.pop('notes', None)
                job.pop('translation', None)
                self.save(db, job)
            return job

    def edit(self, job_id, body, revision):
        def apply(job):
            if job['text'] == body:
                return False
            from .worker import transcripts
            job.update(text=body, edited=body != transcripts(job['segments'])['text'])
            return True
        return self.revise(job_id, revision, 'manual', apply)

    def edit_segment(self, job_id, index, body):
        from .worker import transcripts

        def apply(job):
            if job.get('edited'):
                raise Conflict('已保存独立全文，请先恢复分段正文。')
            if not 0 <= index < len(job['segments']):
                raise ValueError('片段序号无效。')
            target = job['segments'][index]
            label = target.get('speaker')
            if body.all_speaker and label in (None, 'UNKNOWN', 'OVERLAP'):
                raise ValueError('未知或重叠发言不能批量改名。')
            segments = [dict(s) for s in job['segments']]
            for i, item in enumerate(segments):
                if i == index and body.text is not None and body.text.strip() != item['text']:
                    item['text'] = body.text.strip()
                    item['manual'] = True
                if body.name is not None and (i == index or body.all_speaker and item.get('speaker') == label):
                    if body.name.strip():
                        item['speaker_name'] = body.name.strip()
                    else:
                        item.pop('speaker_name', None)
                    item.pop('speaker_id', None)
                    item.pop('speaker_score', None)
            if segments == job['segments']:
                return False
            job.update(segments=segments, text=transcripts(segments)['text'])
            return True
        return self.revise(job_id, body.revision, 'segment', apply)

    def restore(self, job_id, revision, index):
        from .worker import transcripts

        def apply(job):
            if index is None:
                job.update(text=transcripts(job['segments'])['text'], edited=False)
                return True
            if not 0 <= index < len(job.get('history', [])):
                raise ValueError('历史版本不存在。')
            snapshot = job['history'][index]
            for entry in job['history'][index:]:
                if 'segments' in entry:
                    job['segments'] = entry['segments']
                    break
            job.update(text=snapshot['text'], edited=snapshot.get('edited', True))
            return True
        return self.revise(job_id, revision, 'restore', apply)

    def save_analysis(self, job_id, revision, kind, result):
        with self.connect(write=True) as db:
            job = self.load(db, job_id)
            if job is None:
                raise KeyError(job_id)
            if job['status'] != 'done' or job.get('revision', 0) != revision:
                raise Conflict('正文已更新，请重新生成。')
            job[kind] = result
            self.save(db, job)
            return result

    def remove(self, job_id):
        with self.connect(write=True) as db:
            job = self.load(db, job_id)
            if job is None:
                raise KeyError(job_id)
            if job['status'] in ('running', 'recording', 'cancelling'):
                raise Conflict('任务正在处理，暂时不能删除。')
            db.execute('INSERT INTO pending_deletions VALUES (?)', (job_id,))
            db.execute('DELETE FROM jobs WHERE id=?', (job_id,))
            db.execute('DELETE FROM submissions WHERE job_id=?', (job_id,))
            db.execute('DELETE FROM live_segments WHERE job_id=?', (job_id,))
