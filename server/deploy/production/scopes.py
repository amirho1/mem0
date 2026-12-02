#!/usr/bin/env python3
"""Issue or revoke scoped REST/MCP credentials. Run as root on the server."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

SCOPE_ROOT = Path('/opt/mem0-production/scopes')
KEYS = SCOPE_ROOT / 'scopes.json'
SLUG = re.compile(r'[a-z0-9][a-z0-9_-]{0,47}\Z', re.ASCII)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    create = commands.add_parser('issue')
    create.add_argument('--project-read-only', action='store_true')
    for key in ('project', 'user', 'agent'):
        create.add_argument(key)
    revoke = commands.add_parser('revoke')
    revoke.add_argument('fingerprint')
    commands.add_parser('list')
    args = parser.parse_args()

    os.umask(0o077)
    with (SCOPE_ROOT / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        credentials = json.loads(KEYS.read_text()) if KEYS.exists() else {}
        if args.command == 'list':
            for fingerprint, scope in sorted(credentials.items()):
                fields = [fingerprint, scope['project'], scope['user'], scope['agent']]
                if scope.get('project_read'):
                    fields.append('project_read')
                print(*fields)
            return
        if args.command == 'issue':
            scope = {field: getattr(args, field) for field in ('project', 'user', 'agent')}
            if not all(SLUG.fullmatch(value) for value in scope.values()):
                parser.error('Scope IDs must be 1–48 lowercase alphanumeric, dash, or underscore characters and start alphanumeric.')
            token = 'm0_' + secrets.token_hex(32)
            fingerprint = hashlib.sha256(token.encode()).hexdigest()
            if args.project_read_only:
                scope['project_read'] = True
            credentials[fingerprint] = scope
        else:
            if args.fingerprint not in credentials:
                parser.error('Unknown credential fingerprint.')
            del credentials[args.fingerprint]
        staging = KEYS.with_suffix('.tmp')
        staging.write_text(json.dumps(credentials, indent=2) + '\n')
        staging.chmod(0o640)
        os.chown(staging, 0, 10001)
        staging.replace(KEYS)
        if args.command == 'issue':
            print(token)


if __name__ == '__main__':
    main()
