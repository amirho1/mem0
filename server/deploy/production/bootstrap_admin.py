import json
import subprocess
from pathlib import Path

root = Path('/opt/mem0-production')
private = (root / 'secrets/dashboard-admin.json').read_bytes()
args = ['docker','compose','--project-name',json.loads((root / 'dokploy.json').read_text())['appName'],
        '--file',str(root / 'deploy/compose.yaml'),'exec','-T','api','python','-c']
code = '''import json,sys,urllib.request
base='http://127.0.0.1:8000/auth/'
with urllib.request.urlopen(base+'setup-status',timeout=6) as result:
    fresh=json.load(result)['needsSetup']
if fresh:
    req=urllib.request.Request(base+'register',data=sys.stdin.buffer.read(),headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(req,timeout=10) as result:
        assert json.load(result).get('access_token')
with urllib.request.urlopen(base+'setup-status',timeout=6) as result:
    assert json.load(result)['needsSetup'] is False
print('Private dashboard administrator is ready. Native first-user registration is closed.')
'''
subprocess.run(args+[code],input=private,check=True)
