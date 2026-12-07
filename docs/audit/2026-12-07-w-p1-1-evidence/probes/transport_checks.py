import os, socket, sys, tempfile
from pathlib import Path
import httpx
from unittest.mock import patch
# Adattamento: forward_jsonrpc_line è stato sostituito da RemoteAdapter.forward (W11-13)
from wadachi.remote_adapter import RemoteAdapter
with tempfile.TemporaryDirectory() as d:
    os.environ['BRAIN_DIR']=str(Path(d)/'unused')
    def receive(req):
        assert req.url.path=='/mcp' and 'authorization' not in req.headers
        return httpx.Response(200,json={'jsonrpc':'2.0','id':1,'result':{}})
    ad=RemoteAdapter('unix:///tmp/broker-probe/memory.sock', env={})
    ad.client=httpx.Client(transport=httpx.MockTransport(receive),base_url='http://broker.invalid')
    ad.forward({"jsonrpc":"2.0","id":1,"method":"tools/list"})
    assert not Path(os.environ['BRAIN_DIR']).exists() and 'wadachi.server_store' not in sys.modules
    print('adapter: forwarded without Authorization; local brain absent')
for url,env in [('unix:///var/run/paios/wadachi-op.sock',{}),('unix:///tmp/b/memory.sock',{'WADACHI_ENV':'production'}),('http://127.0.0.1:9',{})]:
    try: RemoteAdapter(url,env=env); ok=True
    except ValueError: ok=False
    print('adapter endpoint',url,env.get('WADACHI_ENV','development'),'accepted' if ok else 'refused')
from wadachi.http_server import get_peer_uid,validate_dev_tcp_allowed
a,b=socket.socketpair()
with a,b: assert get_peer_uid(a)==os.geteuid()
print('Darwin socketpair: peer EUID verified')
with tempfile.TemporaryDirectory() as d:
    for marker,env,want in [(False,'development',False),(True,'production',False),(True,'development',True)]:
        if marker:(Path(d)/'.synthetic-brain').touch()
        with patch.dict(os.environ,{'WADACHI_ENV':env}):
            try: validate_dev_tcp_allowed(d);ok=True
            except PermissionError:ok=False
        assert ok==want
        print('dev_tcp guard',marker,env,ok)
