#!/usr/bin/env python3
"""Create the initial root-only deployment environments and login details."""

import json
import os
import secrets
import subprocess
from pathlib import Path

ROOT = Path('/opt/mem0-production')
os.umask(0o077)
secret_dir = ROOT / 'secrets'
secret_dir.mkdir(mode=0o700, exist_ok=True)
env_dir = Path('/etc/dokploy/mem0-production-private')
env_dir.mkdir(mode=0o700, exist_ok=True)
scope_dir = ROOT / 'scopes'
scope_dir.mkdir(mode=0o750, exist_ok=True)
scope_dir.chmod(0o750)
os.chown(scope_dir, 0, 10001)


def write(path, data):
    with path.open('x') as stream:
        stream.write(data)


if not (env_dir / 'api.env').exists():
    pg_root, pg_app, jwt, internal, embedding, llm = (secrets.token_hex(32) for _ in range(6))
    environments = {
        'postgres': {'POSTGRES_PASSWORD': pg_root, 'MEM0_PG_APP_PASSWORD': pg_app},
        'gateway': {'MEM0_INTERNAL_API_KEY': internal},
        'embeddings': {'MEM0_EMBEDDING_API_KEY': embedding},
        'inference': {'LLAMA_API_KEY': llm},
        'api': {'POSTGRES_PASSWORD': pg_app, 'JWT_SECRET': jwt, 'ADMIN_API_KEY': internal,
                'MEM0_EMBEDDING_API_KEY': embedding, 'OPENAI_API_KEY': llm,
                'OPENAI_BASE_URL': 'http://inference:8080/v1', 'MEM0_DEFAULT_LLM_MODEL': 'qwen3-0.6b'},
    }
    for service, environment in environments.items():
        write(env_dir / f'{service}.env', ''.join(f'{key}={value}\n' for key, value in environment.items()))

admin = secret_dir / 'dashboard-admin.json'
if not admin.exists():
    write(admin, json.dumps({'name': 'Mem0 Operator', 'email': 'admin@mem.moftkhar.ir',
                             'password': secrets.token_urlsafe(27)}) + '\n')

starter = secret_dir / 'starter.token'
if not starter.exists():
    token = subprocess.check_output(['python3', str(ROOT / 'deploy/scopes.py'), 'issue', 'default', 'owner', 'assistant'], text=True)
    write(starter, token)

key = secret_dir / 'backup.passphrase'
if not key.exists():
    write(key, secrets.token_urlsafe(48) + '\n')
