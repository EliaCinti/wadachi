"""Verifiche di contratto e di durabilità su directory sintetiche nuove."""
import concurrent.futures as cf
import os, subprocess, sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / 'tests')]
from starlette.testclient import TestClient
from server_test_helpers import ServerHarness
from wadachi.server_store import ServerStore

def create(h, title, i):
    with TestClient(h.op_app) as c:
        return c.post('/v1/memories', headers={'Authorization':'Bearer '+h.make_lease(sub=f'agent:review{i}'),
                      'Idempotency-Key':f'create-{i}'},
                      json={'namespace':'project/alpha','title':title,'content':f'nota sintetica {i}'})

def child(p, phase):
    h = ServerHarness(p)
    if phase == 'after-db':
        # Adattamento: dopo Block A la proiezione è finalizzata da _finalize_or_close_gate
        # subito dopo il COMMIT; il crash è lì (stesso punto: DB scritto, file non ancora).
        with patch.object(h.store, '_finalize_or_close_gate', side_effect=lambda *a: os._exit(73)):
            create(h,'Checkpoint',0)
    if phase == 'before-db':
        orig = h.store._append_audit_in_tx
        def at_audit(*a, **k):
            if k.get('operation') == 'POST /v1/memories':
                os._exit(73)
            return orig(*a, **k)
        with patch.object(h.store,'_append_audit_in_tx', side_effect=at_audit):
            create(h,'Checkpoint',0)
    if phase == 'delete-postcommit':
        uid = create(h, 'Rimozione di prova', 0).json()['data']['uid']
        # Adattamento: il tombstone esterno è ora accodato PRIMA del commit; il crash
        # è subito dopo il COMMIT della cancellazione, prima della pulizia su disco.
        with patch.object(h.store, '_finalize_or_close_gate', side_effect=lambda *a: os._exit(73)):
            with TestClient(h.op_app) as c:
                c.delete('/v1/memories/'+uid, headers={'Authorization':'Bearer '+h.make_lease()})
    raise RuntimeError('checkpoint non raggiunto')

def main():
    for n in (1,4,8):
        with TemporaryDirectory() as d:
            h=ServerHarness(Path(d))
            sync=Barrier(n)
            def run(i):
                sync.wait()
                return create(h,f'Nota {i}',i).status_code
            with cf.ThreadPoolExecutor(n) as pool:
                codes=list(pool.map(run,range(n)))
            with h.store.store._conn() as db:
                rows=db.execute('SELECT uid, filepath FROM memories').fetchall()
            assert codes==[201]*n and len(rows)==len({r['uid'] for r in rows})==n
            assert all((h.brain_dir/r['filepath']).is_file() for r in rows)
            assert h.store.verify_audit_chain()[0]
            print(f'workers={n} created={len(rows)} files={n} audit=OK')
    for phase in ('before-db','after-db','delete-postcommit'):
        with TemporaryDirectory() as d:
            rc=subprocess.run([sys.executable,__file__,d,phase]).returncode
            assert rc==73
            store=ServerStore(Path(d)/'brain',tombstone_log_path=Path(d)/'service'/'tombstones.jsonl')
            with store.store._conn() as db:
                n=db.execute('SELECT count(*) FROM memories').fetchone()[0]
                states=[r[0] for r in db.execute('SELECT state FROM write_journal')]
                if phase=='delete-postcommit':
                    internal=db.execute('SELECT count(*) FROM tombstones').fetchone()[0]
                    print('tombstones after restart: db',internal,'external log exists',store.tombstone_log_path.is_file())
            proj=Path(d)/'brain'/'projects'/'alpha'
            # Adattamento: i temporanei vivono nello staging privato; si contano in tutto il brain
            tmp=len(list((Path(d)/'brain').rglob('*.tmp')))
            print(f'{phase} child={rc} rows={n} md={len(list(proj.glob("*.md")))} tmp={tmp} journal={states}')
    with TemporaryDirectory() as d:
        h=ServerHarness(Path(d))
        a,b=create(h,'Riunione',0),create(h,'Riunione',1)
        with h.store.store._conn() as db:
            rows=db.execute('SELECT count(*), count(distinct filepath) FROM memories').fetchone()
        print('same-title', a.status_code,b.status_code,'records',rows[0],'paths',rows[1])
        token=h.make_lease()
        with TestClient(h.op_app) as c:
            headers={'Authorization':'Bearer '+token,'Accept':'application/json, text/event-stream'}
            resp=c.post('/mcp',headers=headers,json={'jsonrpc':'2.0','id':1,'method':'initialize','params':{
                        'protocolVersion':'2025-03-26','capabilities':{},'clientInfo':{'name':'review','version':'1'}}})
            print('MCP initialize',resp.status_code)
            uid=a.json()['data']['uid']
            for i in range(2):
                response=c.patch('/v1/memories/'+uid, headers={'Authorization':'Bearer '+token},
                                 json={'expected_revision':1,'content':'normale aggiornamento'})
                print('OCC',i+1,response.status_code)
        events=h.store.pull_audit_events(limit=100)
        print('OCC conflict audit entries',sum(e['status_code']==409 for e in events))
        for i in range(2):
            out=h.store.trigger_emergency_stop({'stop_id':'drill-1'},actor='owner',peer_uid_role='paios-supervisor')
            print('same STOP',i+1,'epoch',out['min_valid_epoch'])
if __name__=='__main__':
    if len(sys.argv)==3: child(Path(sys.argv[1]),sys.argv[2])
    else: main()
