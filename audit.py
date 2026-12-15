"""SQLite audit metadata and persistent repository export policies. No code or prompts."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import uuid

from security import redact, TransmissionPolicy, normalize_path
import re

DATA_DIR = Path(__file__).resolve().parent / 'data'


def now():
    return datetime.now(timezone.utc).isoformat()


def repository_id(kind, target):
    return hashlib.sha256((kind + ':' + str(target)).encode()).hexdigest()


def safe_value(value, secrets=()):
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {k: safe_value(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe_value(v, secrets) for v in value]
    return value


class AuditError(RuntimeError):
    pass


class AuditStore:
    def __init__(self, path=None):
        path = DATA_DIR / 'audit.sqlite3' if path is None else path
        if str(path) != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        try:
            self.db = sqlite3.connect(str(path), timeout=10, check_same_thread=False)
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, started TEXT NOT NULL, ended TEXT, state TEXT NOT NULL,
                    runbook TEXT NOT NULL, detail TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, time TEXT NOT NULL,
                    kind TEXT NOT NULL, detail TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS events_run ON events(run_id,seq);
                CREATE TABLE IF NOT EXISTS policies (repo_id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS write_actions (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                    kind TEXT NOT NULL, state TEXT NOT NULL, repo_hash TEXT NOT NULL, digest TEXT NOT NULL,
                    detail TEXT NOT NULL);
            ''')
            self.db.commit()
        except (OSError, sqlite3.Error):
            raise AuditError('실행 기록 저장소를 열 수 없습니다. 외부 호출을 시작하지 않습니다.') from None

    def execute(self, sql, args=()):
        with self.lock:
            try:
                cursor = self.db.execute(sql, args)
                rows = cursor.fetchall()
                self.db.commit()
                return rows
            except sqlite3.Error:
                try:
                    self.db.rollback()
                except sqlite3.Error:
                    pass
                raise AuditError('실행 기록 저장에 실패하여 처리를 중단했습니다. 저장 공간과 파일 권한을 확인하세요.') from None

    def begin(self, model, sources, policies, demo, secrets=()):
        run_id = str(uuid.uuid4())
        detail = safe_value({'model': model, 'sources': sources, 'policies': policies, 'demo': demo}, secrets)
        self.execute('INSERT INTO runs VALUES (?,?,NULL,?,?,?)', (run_id, now(), '시작', '', json.dumps(detail, ensure_ascii=False)))
        return run_id

    def update(self, run_id, record, secrets=(), final=False):
        # A whitelist prevents prompts, replies, query strings and raw error messages entering the DB.
        detail = self.get(run_id)['detail']
        detail.update({k: record[k] for k in ('runbook', 'name', 'state', 'decision', 'step', 'tool_calls', 'seconds', 'error_code', 'incident_at', 'action_id') if k in record})
        detail['steps'] = [{k: s[k] for k in ('step', 'state') if k in s} for s in record.get('steps', [])]
        detail['trace'] = []
        for item in record.get('trace', []):
            event = {k: item[k] for k in ('step', 'source', 'action', 'state') if k in item}
            args = item.get('args', {})
            event['args'] = {}
            if item.get('state') == '완료':
                if isinstance(args.get('path'), str) and normalize_path(args['path']):
                    event['args']['path'] = args['path'][:500]
                if isinstance(args.get('ref'), str) and re.fullmatch(r'[A-Za-z0-9_./@~^+-]{0,160}', args['ref']):
                    event['args']['ref'] = args['ref']
                if type(args.get('count')) is int:
                    event['args']['count'] = args['count']
            event['has_error'] = 'error' in item
            for key in ('number', 'run_id', 'job_id', 'attempt'):
                if type(args.get(key)) is int and args[key] > 0:
                    event['args'][key] = args[key]
            detail['trace'].append(event)
        detail['has_error'] = 'error' in record
        detail['export_events'] = record.get('export_events', [])
        encoded = json.dumps(safe_value(detail, secrets), ensure_ascii=False)
        self.execute('UPDATE runs SET state=?,runbook=?,detail=?,ended=? WHERE id=?',
                     (record.get('state', '실행 중'), record.get('runbook', ''), encoded, now() if final else None, run_id))

    def event(self, run_id, kind, **data):
        permitted = {k: data[k] for k in ('phase', 'bytes', 'status', 'input_tokens', 'output_tokens') if k in data}
        self.execute('INSERT INTO events(run_id,time,kind,detail) VALUES (?,?,?,?)',
                     (run_id, now(), kind, json.dumps(permitted, ensure_ascii=False)))

    def get(self, run_id):
        rows = self.execute('SELECT id,started,ended,state,runbook,detail FROM runs WHERE id=?', (run_id,))
        if not rows:
            raise ValueError('실행 기록을 찾을 수 없습니다')
        row = rows[0]
        return {'id': row[0], 'started': row[1], 'ended': row[2], 'state': row[3], 'runbook': row[4], 'detail': json.loads(row[5])}

    def list_runs(self, limit=50):
        rows = self.execute('SELECT id,started,ended,state,runbook FROM runs ORDER BY started DESC LIMIT ?', (max(1, min(int(limit), 100)),))
        return [dict(zip(('id', 'started', 'ended', 'state', 'runbook'), row)) for row in rows]

    def read_run(self, run_id):
        result = self.get(run_id)
        result['events'] = [{'time': t, 'kind': k, 'detail': json.loads(d)} for t, k, d in
                            self.execute('SELECT time,kind,detail FROM events WHERE run_id=? ORDER BY seq', (run_id,))]
        action_id = result['detail'].get('action_id')
        if action_id:
            result['action'] = self.action_read(action_id)
        return result

    def action_begin(self, action_id, run_id, kind, repo, digest, detail):
        self.execute('INSERT INTO write_actions VALUES (?,?,?,?,?,?,?,?,?)',
                     (action_id, run_id, now(), now(), kind, 'prepared', repository_id('github',repo), digest,
                      json.dumps(detail, ensure_ascii=False)))

    def action_claim(self, action_id, digest):
        rows = self.execute("UPDATE write_actions SET state='executing',updated=? WHERE id=? AND digest=? AND state='prepared' RETURNING id",
                            (now(), action_id, digest))
        if not rows:
            raise ValueError('이미 처리되었거나 취소된 승인입니다. 같은 처리안을 다시 실행하지 않습니다.')

    def action_update(self, action_id, state, step, remote_id=0):
        # No drafts, labels, logins, response bodies or tokens enter this ledger.
        detail = self.action_read(action_id)['detail']
        detail.setdefault('steps', []).append({'state':state,'step':step,'time':now(),'remote_id':remote_id})
        self.execute('UPDATE write_actions SET state=?,updated=?,detail=? WHERE id=?',
                     (state,now(),json.dumps(detail,ensure_ascii=False),action_id))

    def action_read(self, action_id):
        rows = self.execute('SELECT id,kind,state,created,updated,digest,detail FROM write_actions WHERE id=?',(action_id,))
        if not rows:
            raise ValueError('쓰기 실행 기록을 찾을 수 없습니다')
        row = rows[0]
        return dict(zip(('id','kind','state','created','updated','digest','detail'), (*row[:6],json.loads(row[6]))))

    def policy(self, repo_id):
        rows = self.execute('SELECT data FROM policies WHERE repo_id=?', (repo_id,))
        return TransmissionPolicy(json.loads(rows[0][0]) if rows else None).as_dict()

    def save_policy(self, repo_id, data):
        policy = TransmissionPolicy(data).as_dict()
        self.execute('INSERT INTO policies VALUES (?,?) ON CONFLICT(repo_id) DO UPDATE SET data=excluded.data',
                     (repo_id, json.dumps(policy, ensure_ascii=False)))
        return policy

    def close(self):
        with self.lock:
            self.db.close()

    def __del__(self):
        try:
            self.close()
        except (AttributeError, sqlite3.Error):
            pass
