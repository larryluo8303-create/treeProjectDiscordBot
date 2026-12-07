"""Push local commits to GitHub via REST Git Data API.

Rebuilds the new objects (blobs -> trees -> commits) on the remote,
then fast-forwards refs/heads/<branch>. Resumable: 422 "already exists"
responses are treated as success.
"""
import base64
import json
import subprocess
import sys
import urllib.request
import urllib.error

sys.path.insert(0, '/opt/muse/skills/custom-connector-setup/bin')
from dynamic_credentials import dynamic_credential_entry

REPO = '/home/hatch/workspace/treeProjectDiscordBot'
OWNER = 'larryluo8303-create'
REPONAME = 'treeProjectDiscordBot'
BRANCH = 'fix/major-batch1'
API = f'https://api.github.com/repos/{OWNER}/{REPONAME}'

surr = dynamic_credential_entry('custom.github')['surrogate']


def api(method, path, payload=None):
    url = API + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={'Authorization': 'Bearer ' + surr,
                 'Accept': 'application/vnd.github+json',
                 'Content-Type': 'application/json',
                 'User-Agent': 'muse-push'})
    try:
        r = urllib.request.urlopen(req, timeout=60)
        return r.status, json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors='replace')
        return e.code, json.loads(body or '{}')


def git(*args):
    return subprocess.run(['git'] + list(args), cwd=REPO,
                          capture_output=True, text=True, check=True).stdout


# 1. current remote ref
st, ref = api('GET', f'/git/refs/heads/{BRANCH}')
assert st == 200, f'get ref failed: {st} {ref}'
base_sha = ref['object']['sha']
tip = git('rev-parse', 'HEAD').strip()
print(f'base={base_sha[:8]} tip={tip[:8]}')

# 2. new objects
objs = [ln.split()[0] for ln in git('rev-list', '--objects', f'{base_sha}..{tip}').strip().split('\n') if ln]
blobs, trees, commits = [], [], []
for sha in objs:
    t = git('cat-file', '-t', sha).strip()
    (blobs if t == 'blob' else trees if t == 'tree' else commits).append(sha)
print(f'new objects: {len(blobs)} blobs, {len(trees)} trees, {len(commits)} commits')

# 3. blobs
for sha in blobs:
    raw = subprocess.run(['git', 'cat-file', 'blob', sha], cwd=REPO,
                         capture_output=True, check=True).stdout
    st, r = api('POST', '/git/blobs',
                {'content': base64.b64encode(raw).decode(), 'encoding': 'base64'})
    if st == 422:
        print(f'blob {sha[:8]} exists, skip')
        continue
    assert st == 201, f'blob {sha[:8]} failed: {st} {r}'
    assert r['sha'] == sha, f'blob sha mismatch {sha} vs {r["sha"]}'
print('blobs ok')

# 4. trees in topological order (children first)
def tree_entries(sha):
    out = []
    for ln in git('cat-file', '-p', sha).split('\n'):
        if not ln.strip():
            continue
        meta, path = ln.split('\t')
        mode, typ, h = meta.split(' ')
        out.append({'path': path, 'mode': mode, 'type': typ, 'sha': h})
    return out

children = {}
for sha in trees:
    children[sha] = [e['sha'] for e in tree_entries(sha) if e['type'] == 'tree']

ordered, seen = [], set()
def visit(s):
    if s in seen:
        return
    seen.add(s)
    for c in children.get(s, []):
        if c in children:
            visit(c)
    ordered.append(s)
for s in trees:
    visit(s)

for sha in ordered:
    entries = [{'path': e['path'], 'mode': e['mode'], 'type': e['type'], 'sha': e['sha']}
               for e in tree_entries(sha)]
    st, r = api('POST', '/git/trees', {'tree': entries})
    if st == 422:
        print(f'tree {sha[:8]} exists, skip')
        continue
    assert st == 201, f'tree {sha[:8]} failed: {st} {r}'
    assert r['sha'] == sha, f'tree sha mismatch {sha} vs {r["sha"]}'
print('trees ok')

# 5. commits in topo order (oldest first)
commit_list = [ln for ln in git('rev-list', '--topo-order', '--reverse',
                                f'{base_sha}..{tip}').strip().split('\n') if ln]
sha_map = {base_sha: base_sha}
for sha in commit_list:
    raw = git('cat-file', '-p', sha)
    header, _, message = raw.partition('\n\n')
    tree = parents = None
    author = committer = None
    parents = []
    for ln in header.split('\n'):
        if ln.startswith('tree '):
            tree = ln[5:].strip()
        elif ln.startswith('parent '):
            parents.append(ln[7:].strip())
        elif ln.startswith('author '):
            author = ln[7:]
        elif ln.startswith('committer '):
            committer = ln[10:]
    def ident(s):
        # parse "Name <email> EPOCH TZ"
        import re
        m = re.match(r'^(.*) <(.*)> (\d+) ([+-]\d{4})$', s)
        name, email, epoch, tz = m.group(1), m.group(2), int(m.group(3)), m.group(4)
        from datetime import datetime, timezone, timedelta
        sign = 1 if tz[0] == '+' else -1
        off = timedelta(hours=sign * int(tz[1:3]), minutes=sign * int(tz[3:5]))
        dt = datetime.fromtimestamp(epoch, timezone(off)).isoformat()
        return {'name': name, 'email': email, 'date': dt}
    payload = {
        'message': message,
        'tree': tree,
        'parents': [sha_map[p] for p in parents],
    }
    if author:
        payload['author'] = ident(author)
    if committer:
        payload['committer'] = ident(committer)
    st, r = api('POST', '/git/commits', payload)
    if st == 422 and 'already exists' in json.dumps(r):
        print(f'commit {sha[:8]} exists, skip')
        sha_map[sha] = sha
        continue
    assert st == 201, f'commit {sha[:8]} failed: {st} {r}'
    new_sha = r['sha']
    sha_map[sha] = new_sha
    print(f'commit {sha[:8]} -> {new_sha[:8]}' + ('' if new_sha == sha else ' (REWRITTEN)'))

new_tip = sha_map[tip]
print(f'new tip: {new_tip}')

# 6. fast-forward the ref
st, r = api('PATCH', f'/git/refs/heads/{BRANCH}', {'sha': new_tip, 'force': False})
assert st == 200, f'ref update failed: {st} {r}'
print(f"ref updated: {r['ref']} -> {r['object']['sha']}")
assert r['object']['sha'] == new_tip
print('PUSH OK')
