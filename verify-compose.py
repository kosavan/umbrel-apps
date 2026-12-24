"""Service-only verification on ephemeral GitHub-hosted runners. Not an umbrelOS test."""
import http.client
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
import uuid
import yaml

if os.getenv('RUNNER_ENVIRONMENT') != 'github-hosted' or os.getenv('GITHUB_REPOSITORY') != 'kosavan/umbrel-apps':
    raise SystemExit('Use a disposable CI runner')

def run(*args, **kwargs):
    p = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    if p.returncode:
        # Never dump the generated environment or compose interpolation.
        raise RuntimeError(f'{args[0]} {args[1]} exited {p.returncode}')
    return p.stdout.strip()

root = Path(tempfile.mkdtemp(dir=os.environ['RUNNER_TEMP']))
data = root / 'data/garage'
data.mkdir(parents=True)
run('sudo', 'chown', '1000:1000', str(data))
spec = yaml.safe_load(Path('mashina/docker-compose.yml').read_text())
services = spec['services']
assert services.pop('app_proxy')['environment'] == {'APP_HOST':'mashina_server_1', 'APP_PORT':8000}
assert services['server']['image'] == services['init']['image']
assert not services['server'].get('ports')
assert not services['server'].get('privileged')
services['server']['ports'] = ['127.0.0.1::8000']
# The loopback port simulates the connection from the Umbrel reverse proxy.
spec['networks'] = {'default': {'ipam':{'config':[{'subnet':'172.29.244.0/24', 'gateway':'172.29.244.1'}]}}}
compose_file = root / 'compose.yml'
compose_file.write_text(yaml.safe_dump(spec))
initial = secrets.token_hex(32)
updated = secrets.token_urlsafe(27)
def compose(*args):
    return run('docker','compose','-p','mashina','-f',str(compose_file),*args,
               env=dict(os.environ, APP_DATA_DIR=str(root), APP_PASSWORD=initial, GATEWAY_IP='172.29.244.1'))

mutation = dict(entity='vehicle',action='create',id=str(uuid.uuid4()),operation_id=str(uuid.uuid4()),data={'name':'CI vehicle'})
host = 'umbrel.local:8836'
origin = 'https://' + host
def test(first):
    compose('up','-d')
    addr = compose('port','server','8000')
    conn = http.client.HTTPConnection(addr, timeout=12)
    headers = {'Host':host, 'Origin':origin, 'X-Forwarded-Proto':'https', 'Content-Type':'application/json'}
    def api(endpoint, body=None, expected=200, **extra):
        conn.request('POST' if body else 'GET','/api/v1/'+endpoint,json.dumps(body) if body else None,headers|extra)
        res=conn.getresponse()
        raw=res.read()
        assert res.status==expected,(endpoint,res.status)
        if expected != 200: return
        if cookie:=res.getheader('Set-Cookie'):
            assert all(x in cookie.lower() for x in ('httponly','samesite=strict','secure'))
            headers['Cookie']=cookie.split(';')[0]
        return json.loads(raw)
    for _ in range(60):
        try:
            health = api('health')
            break
        except (OSError, http.client.HTTPException):
            conn.close()
            time.sleep(1)
    else: raise RuntimeError('No healthy server')
    assert health == {'version':'1.23.0','status':'ok','schema':'007'}
    assert api('setup') == {'required':False}
    assert compose('exec','-T','server','id','-u')=='1000'
    assert compose('exec','-T','server','id','-g')=='1000'
    assert compose('exec','-T','server','/app/.venv/bin/python','-c','import os;print("APP_PASSWORD" in os.environ)')=='False'
    cred = {'username':'admin', 'password':initial}
    api('setup',cred,409)
    api('login',cred,403,Origin='https://invalid.example')
    if not first:
        api('login',cred,401)
        cred['password']=updated
    login=api('login',cred)
    assert login['is_admin']
    headers['X-CSRF-Token']=login['csrf']
    if not first:
        assert api('state')['vehicles'][0]['id']==mutation['id']
    api('mutate',mutation)
    cars=api('state')['vehicles']
    assert [(v['id'],v['name']) for v in cars]==[(mutation['id'],'CI vehicle')]
    if first:
        api('password',{'current_password':initial,'password':updated})
    conn.close()
    logs=compose('logs','--no-color')
    assert all(x not in logs for x in (initial, updated, login['csrf'], headers['Cookie']))
    print('Fresh login, secure session, CSRF, vehicle creation and password rotation passed.' if first else
          'Recreated both services. Old password rejected, new one accepted, saved vehicle and idempotent replay verified.',flush=True)

for fresh in (True,False):
    try:
        test(fresh)
    finally:
        compose('down')
