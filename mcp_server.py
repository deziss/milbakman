#!/usr/bin/env python3
"""MCP server (Streamable HTTP, stateless, JSON answers) for milbakman.

Started by `./milvus.sh mcp` (configured with MILBAKMAN_MCP_* in .env). Standard library only.
Everything below the TOOLS table is the same in bucketool, dbtool and milbakman; the table
is the only per-tool part. The server never runs a shell and never passes a value from a
caller on as an argument: every argument is checked (names against the configuration) and
the script is called with a fixed argument list.

    python3 mcp_server.py --name milbakman --version 1.0.0 --script ./milvus.sh \
        --config .env --key-env MILBAKMAN_MCP_TOKEN --listen 127.0.0.1 --port 8767
"""
import argparse
import hmac
import http.server
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

PROTOCOL_VERSIONS = ('2025-11-25', '2025-06-18')
MAX_BODY = 1 << 20              # 1 MiB request limit
OUTPUT_CAP = 64 * 1024          # bytes of script output kept per answer
WAIT_SECONDS = 10               # how long a write call waits before it answers "running"
MIN_KEY_LENGTH = 32
SOCKET_TIMEOUT = 30             # seconds a connection may stay silent
MAX_CONCURRENT = 4              # tools/call answers running at once; more get 429
SLACK = 4096                    # extra bytes read before masking and cutting the output
LOOPBACK = ('127.0.0.1', 'localhost', '::1')
LOG = True                      # one line per request on stderr: method and path only
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')
ANSI_RE = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b[@-Z\\-_]')
# credentials as they can appear in configs, URLs and script output
MASKS = (
    (re.compile(r'([A-Za-z][A-Za-z0-9+.\-]*://)[^\s/@]+@'), r'\1****@'),
    (re.compile(r'(?i)\b((?:password|passwd|pwd|secret|secret_key|token|api[_-]?key|access[_-]?key(?:[_-]?id)?|'
                r'authorization|pgpassword|mysql_pwd)\s*[:=]\s*)("[^"]*"|\'[^\']*\'|[^\s,;]+)'), r'\1****'),
    (re.compile(r'(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+'), r'\1****'),
    (re.compile(r'\b(AKIA|ASIA)[0-9A-Z]{16}\b'), '****'),
)
TOOL_TIMEOUT = 120              # seconds for a read
JOB_TIMEOUT = 6 * 3600          # seconds for a write, then it is killed


class ToolError(Exception):
    """A problem the caller can mend; the message says how."""


class Busy(Exception):
    pass


# ===========================================================================
#  PER-TOOL TABLE (the only part that differs between the three tools)
# ===========================================================================
def t_show_config(ctx, a):
    argv = ['config', a.get('mode', 'source')]
    if a.get('storage', 'default') != 'default':
        argv.append('--' + a['storage'])
    return argv


def t_list_backups(ctx, a):
    return ['list'] + {'all': [], 'local': ['--local-only'], 's3': ['--s3-only']}[a.get('scope', 'all')]


def t_status(ctx, a):
    return ['status']


def t_version(ctx, a):
    return ['version']


def t_backup(ctx, a):
    argv = ['backup', '--cadence', a['cadence']]
    if a.get('storage', 'default') != 'default':
        argv.append('--' + a['storage'])
    return argv


STORAGE = {'type': 'string', 'enum': ['default', 's3', 'local'], 'description': 'where: the configured default, S3 or local disk'}
TOOLS = [
    {'name': 'show_config', 'kind': 'read', 'write': False, 'argv': t_show_config,
     'title': 'Show the generated backup config',
     'description': 'Print the milvus-backup configuration that would be used for the source or the target, with '
                    'secrets masked. Use it to check what a backup would read and write.',
     'schema': {'type': 'object', 'properties': {'mode': {'type': 'string', 'enum': ['source', 'target']},
                                                 'storage': STORAGE},
                'additionalProperties': False},
     'annotations': dict(readOnly=True, destructive=False, idempotent=True, openWorld=False)},
    {'name': 'list_backups', 'kind': 'read', 'write': False, 'argv': t_list_backups,
     'title': 'List backups',
     'description': 'List the backups kept locally and in object storage, with their names and sizes. Use it to see '
                    'what exists before a backup or an operator restore.',
     'schema': {'type': 'object', 'properties': {'scope': {'type': 'string', 'enum': ['all', 'local', 's3']}},
                'additionalProperties': False},
     'annotations': dict(readOnly=True, destructive=False, idempotent=True, openWorld=False)},
    {'name': 'get_status', 'kind': 'read', 'write': False, 'argv': t_status,
     'title': 'Milvus and backup health',
     'description': 'Report whether the source and target Milvus answer, the backup storage and the milvus-backup '
                    'check, and the containers. Use it to answer "is the Milvus backup set-up healthy?".',
     'schema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
     'annotations': dict(readOnly=True, destructive=False, idempotent=True, openWorld=True)},
    {'name': 'get_version', 'kind': 'read', 'write': False, 'argv': t_version,
     'title': 'Tool version',
     'description': 'Return the version of the installed milbakman script. Use it to tell whether an update is needed.',
     'parse': lambda ctx, text, rc, a: {'version': text.strip()},
     'schema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
     'annotations': dict(readOnly=True, destructive=False, idempotent=True, openWorld=False)},
    {'name': 'backup_milvus', 'kind': 'job', 'write': True, 'argv': t_backup, 'arg': 'cadence',
     'title': 'Start a Milvus backup',
     'description': 'Start a backup of the source Milvus for one cadence (hourly, daily, weekly, monthly or manual), in '
                    'the background: the answer says whether it finished or is still running, and get_job_status '
                    'reports the rest. The run also applies that cadence\'s local retention (RETENTION_<CADENCE>), so '
                    'older local backups beyond it are deleted.',
     'schema': {'type': 'object', 'properties': {'cadence': {'type': 'string', 'enum': ['hourly', 'daily', 'weekly', 'monthly', 'manual']},
                                                 'storage': STORAGE},
                'required': ['cadence'], 'additionalProperties': False},
     'annotations': dict(readOnly=False, destructive=True, idempotent=False, openWorld=True)},
]
# ===========================================================================
#  END OF PER-TOOL TABLE
# ===========================================================================


# ---------------------------------------------------------------------------
#  Generic part (identical in every tool that ships this file)
# ---------------------------------------------------------------------------
def mask(text, key):
    for rx, repl in MASKS:
        text = rx.sub(repl, text)
    if key:
        text = text.replace(key, '****')
    return text


def clean(raw, key, keep='head'):
    """Strip colours, decode, MASK, and only then cut to OUTPUT_CAP: a cut can never leave a secret
    half-masked. keep='head' keeps the start of the output (reads), keep='tail' its end (jobs,
    where a failure is at the end)."""
    text = ANSI_RE.sub('', raw.decode('utf-8', 'replace')).replace('\r', '')
    text = mask(text, key)
    data = text.encode('utf-8')
    if len(data) <= OUTPUT_CAP:
        return text, False
    if keep == 'head':
        return data[:OUTPUT_CAP].decode('utf-8', 'ignore') + '\n[output truncated]', True
    return '[output truncated, the start is not shown]\n' + data[-OUTPUT_CAP:].decode('utf-8', 'ignore'), True


class Result(object):
    def __init__(self, rc, text, truncated, timed_out=False):
        self.rc, self.text, self.truncated, self.timed_out = rc, text, truncated, timed_out


def signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        pass


class Ctx(object):
    def __init__(self, args, key):
        self.name, self.version = args.name, args.version
        self.script, self.config = args.script, args.config
        self.key = key
        self.key_env = args.key_env
        self._procs = set()
        self._plock = threading.Lock()

    def execute(self, argv, timeout, keep='head'):
        """Run the script with a fixed argument list: no shell, own process group, output read as it
        comes and capped (memory stays bounded), killed when it outlasts the timeout."""
        env = {k: v for k, v in os.environ.items() if k != self.key_env and not k.endswith('_SCHEDULED')}
        env.update(NO_COLOR='1', TERM='dumb')
        proc = subprocess.Popen([self.script] + list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=env, start_new_session=True, close_fds=True)
        with self._plock:
            self._procs.add(proc)
        expired = []

        def expire():
            expired.append(True)
            signal_group(proc, signal.SIGKILL)

        timer = threading.Timer(timeout, expire)
        timer.daemon = True
        timer.start()
        buf, total, limit = bytearray(), 0, OUTPUT_CAP + SLACK
        try:
            fd = proc.stdout.fileno()
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if keep == 'head':
                    if len(buf) < limit:
                        buf += chunk[:limit - len(buf)]
                else:
                    buf += chunk
                    if len(buf) > limit:
                        del buf[:len(buf) - limit]
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                signal_group(proc, signal.SIGKILL)
                proc.wait()
            with self._plock:
                self._procs.discard(proc)
            proc.stdout.close()
        text, truncated = clean(bytes(buf), self.key, keep)
        return Result(proc.returncode, text, truncated or total > OUTPUT_CAP, bool(expired))

    def stop_all(self, grace=5.0):
        """Server shutdown: running scripts get SIGTERM, then SIGKILL; no child outlives the server."""
        with self._plock:
            procs = list(self._procs)
        for p in procs:
            signal_group(p, signal.SIGTERM)
        end = time.time() + grace
        for p in procs:
            while p.poll() is None and time.time() < end:
                time.sleep(0.05)
            if p.poll() is None:
                signal_group(p, signal.SIGKILL)


class Job(object):
    def __init__(self, jid, tool, label, detail):
        self.id, self.tool, self.source, self.detail = jid, tool, label, detail
        self.state, self.rc, self.text = 'running', None, ''
        self.started, self.finished = time.time(), None
        self.done = threading.Event()

    def describe(self):
        d = {'job_id': self.id, 'tool': self.tool, 'source': self.source, 'state': self.state,
             'started': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(self.started))}
        if self.detail:
            d['detail'] = self.detail
        if self.finished:
            d['finished'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(self.finished))
            d['exit_status'] = self.rc
        d['output_tail'] = self.text[-4000:]
        return d


class Jobs(object):
    """One long action at a time; the last one stays available to get_job_status."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.lock = threading.Lock()
        self.last = None
        self.seq = 0

    def start(self, tool, label, argv, detail=''):
        with self.lock:
            if self.last is not None and self.last.state == 'running':
                raise Busy('Another action is already running (job %d, %s of %s): wait for it to finish, '
                           'check it with get_job_status, then try again.'
                           % (self.last.id, self.last.tool, self.last.source))
            self.seq += 1
            job = Job(self.seq, tool, label, detail)
            self.last = job
        threading.Thread(target=self._run, args=(job, argv), daemon=True).start()
        job.done.wait(WAIT_SECONDS)
        return job

    def _run(self, job, argv):
        res = self.ctx.execute(argv, JOB_TIMEOUT, keep='tail')
        job.rc, job.text = res.rc, res.text
        if res.timed_out:
            job.state = 'timed_out'
        else:
            job.state = 'succeeded' if res.rc in (0, 3) else 'failed'
        job.finished = time.time()
        job.done.set()

    def status(self, job_id=None):
        job = self.last
        if job is None:
            return {'state': 'none', 'message': 'no action has been started since the server began'}
        if job_id is not None and job_id != job.id:
            return {'state': 'unknown', 'message': 'only the latest job (%d) is kept' % job.id}
        return job.describe()


def check_args(schema, args):
    if not isinstance(args, dict):
        raise ToolError('arguments must be a JSON object')
    props = schema.get('properties', {})
    for k in args:
        if k not in props:
            raise ToolError("unknown argument '%s'; allowed: %s" % (k, ', '.join(sorted(props)) or 'none'))
    for k in schema.get('required', []):
        if k not in args:
            raise ToolError("missing argument '%s'" % k)
    for k, v in args.items():
        p = props[k]
        if p['type'] == 'string':
            if not isinstance(v, str) or len(v) > p.get('maxLength', 1 << 20):
                raise ToolError("argument '%s' must be a string" % k)
            if 'enum' in p and v not in p['enum']:
                raise ToolError("argument '%s' must be one of: %s" % (k, ', '.join(p['enum'])))
        elif p['type'] == 'integer':
            if isinstance(v, bool) or not isinstance(v, int) or not (p.get('minimum', -(1 << 60)) <= v <= p.get('maximum', 1 << 60)):
                raise ToolError("argument '%s' must be an integer in range" % k)
        elif p['type'] == 'boolean':
            if not isinstance(v, bool):
                raise ToolError("argument '%s' must be true or false" % k)


def structured(obj, is_error=False):
    return {'content': [{'type': 'text', 'text': json.dumps(obj, indent=2, ensure_ascii=False)}],
            'structuredContent': obj, 'isError': is_error}


class Server(object):
    def __init__(self, args, key):
        self.ctx = Ctx(args, key)
        self.key = key
        self.writes = args.writes
        self.jobs = Jobs(self.ctx)
        self.slots = threading.BoundedSemaphore(MAX_CONCURRENT)
        self.tools = {t['name']: t for t in TOOLS if self.writes or not t['write']}
        self.status_schema = {'type': 'object', 'properties': {'job_id': {'type': 'integer', 'minimum': 1}},
                              'additionalProperties': False}
        self.job_names = ', '.join(t['name'] for t in TOOLS if t['kind'] == 'job')

    def tool_list(self):
        out = []
        for t in self.tools.values():
            a = t['annotations']
            out.append({'name': t['name'], 'title': t['title'], 'description': t['description'],
                        'inputSchema': t['schema'],
                        'annotations': {'readOnlyHint': a['readOnly'], 'destructiveHint': a['destructive'],
                                        'idempotentHint': a['idempotent'], 'openWorldHint': a['openWorld']}})
        out.append({'name': 'get_job_status', 'title': 'Action status',
                    'description': 'Report the latest background action (%s): running, succeeded or failed, with the '
                                   'end of its output. Use it after starting one.' % self.job_names,
                    'inputSchema': self.status_schema,
                    'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True,
                                    'openWorldHint': False}})
        return out

    def call(self, name, args):
        if name == 'get_job_status':
            check_args(self.status_schema, args)
            return structured(self.jobs.status(args.get('job_id')))
        t = self.tools.get(name)
        if t is None:
            raise KeyError(name)
        check_args(t['schema'], args)
        res = t['argv'](self.ctx, args)
        argv, detail = res if isinstance(res, tuple) else (res, '')
        if t['kind'] == 'read':
            r = self.ctx.execute(argv, TOOL_TIMEOUT)
            if r.timed_out:
                return structured({'error': 'the script did not answer within %d seconds' % TOOL_TIMEOUT}, True)
            if r.rc != 0:
                return structured({'error': 'the script failed (status %s); its output ends: %s'
                                   % (r.rc, r.text[-500:].strip())}, True)
            obj = t['parse'](self.ctx, r.text, r.rc, args) if 'parse' in t else {'output': r.text}
            obj['truncated'] = r.truncated
            return structured(obj)
        try:
            job = self.jobs.start(name, args.get(t.get('arg', 'source'), ''), argv, detail)
        except Busy as e:
            return structured({'error': str(e)}, True)
        return structured(job.describe())

    def dispatch(self, msg):
        """One JSON-RPC message. Returns the answer dict, or None for notifications and responses."""
        if not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0' or not isinstance(msg.get('method'), str):
            return err(None, -32600, 'not a JSON-RPC 2.0 request')
        if 'id' not in msg:
            return None
        mid, method, params = msg['id'], msg['method'], msg.get('params') or {}
        if not isinstance(params, dict):
            return err(mid, -32602, 'params must be an object')
        if method == 'initialize':
            v = params.get('protocolVersion')
            return ok(mid, {'protocolVersion': v if v in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                            'capabilities': {'tools': {'listChanged': False}},
                            'serverInfo': {'name': self.ctx.name + '-mcp', 'version': self.ctx.version},
                            'instructions': 'Read tools always; the tools that change something exist only when the '
                                            'operator enabled writes. Use the list and config tools to see the names.'})
        if method == 'ping':
            return ok(mid, {})
        if method == 'tools/list':
            return ok(mid, {'tools': self.tool_list()})
        if method == 'tools/call':
            name = params.get('name')
            if not isinstance(name, str) or (name not in self.tools and name != 'get_job_status'):
                return err(mid, -32602, 'unknown tool: %s' % (name if isinstance(name, str) else '(none)'))
            try:
                return ok(mid, self.call(name, params.get('arguments', {})))
            except ToolError as e:
                return ok(mid, structured({'error': str(e)}, True))
        return err(mid, -32601, 'method not found')


def ok(mid, result):
    return {'jsonrpc': '2.0', 'id': mid, 'result': result}


def err(mid, code, message):
    return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': code, 'message': message}}


def make_handler(server, allowed_origins, key):
    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = 'mcp'
        sys_version = ''
        # a client that connects and stays silent must not hold a thread before it has signed in
        timeout = SOCKET_TIMEOUT

        def log_message(self, fmt, *a):          # the path only: never headers or a key
            if LOG:
                sys.stderr.write('%s %s\n' % (self.command, self.path.split('?', 1)[0]))

        def reply(self, code, obj=None, extra=None):
            body = b'' if obj is None else json.dumps(obj).encode('utf-8')
            self.send_response(code)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            if body:
                self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):
            self.reply(405, err(None, -32000, 'this server offers no SSE stream; use POST'), {'Allow': 'POST'})

        def do_DELETE(self):
            self.reply(405, err(None, -32000, 'sessions are not used; nothing to delete'), {'Allow': 'POST'})

        def do_POST(self):
            if self.path.split('?', 1)[0] != '/mcp':
                return self.reply(404, err(None, -32000, 'not found'))
            origin = self.headers.get('Origin')
            if origin is not None and origin.lower() not in allowed_origins:
                return self.reply(403, err(None, -32000, 'origin not allowed'))
            auth = self.headers.get('Authorization', '')
            given = auth[7:].strip() if auth[:7].lower() == 'bearer ' else ''
            if not given or not hmac.compare_digest(given.encode('utf-8'), key.encode('utf-8')):
                return self.reply(401, err(None, -32000, 'a valid API key is required'),
                                  {'WWW-Authenticate': 'Bearer'})
            pv = self.headers.get('MCP-Protocol-Version')
            if pv is not None and pv not in PROTOCOL_VERSIONS:
                return self.reply(400, err(None, -32000, 'unsupported MCP-Protocol-Version'))
            length = self.headers.get('Content-Length')
            if length is None or not length.isdigit():
                return self.reply(411, err(None, -32600, 'Content-Length is required'))
            if int(length) > MAX_BODY:
                # drain what the client sent (so it reads the answer, not a reset), then refuse
                left = min(int(length), 16 * MAX_BODY)
                while left > 0:
                    chunk = self.rfile.read(min(left, 65536))
                    if not chunk:
                        break
                    left -= len(chunk)
                self.close_connection = True
                return self.reply(413, err(None, -32600, 'request too large (1 MiB limit)'))
            try:
                msg = json.loads(self.rfile.read(int(length)).decode('utf-8'))
            except (ValueError, UnicodeDecodeError):
                return self.reply(400, err(None, -32700, 'parse error'))
            if isinstance(msg, list):
                return self.reply(400, err(None, -32600, 'batches are not part of MCP 2025-06-18; send one message'))
            if isinstance(msg, dict) and 'method' not in msg:
                return self.reply(202)          # a response from the client
            busy = isinstance(msg, dict) and msg.get('method') == 'tools/call'
            if busy and not server.slots.acquire(blocking=False):
                return self.reply(429, err(msg.get('id'), -32000, 'too many calls are running; retry in a moment'),
                                  {'Retry-After': '1'})
            try:
                answer = server.dispatch(msg)
            except Exception:                   # internals are not shown to the caller
                sys.stderr.write('internal error while answering a request\n')
                answer = err(msg.get('id') if isinstance(msg, dict) else None, -32603, 'internal error')
            finally:
                if busy:
                    server.slots.release()
            if answer is None:
                return self.reply(202)
            return self.reply(200, answer)

    return Handler


def load_key(args):
    raw = None
    if args.key_file:
        try:
            st = os.stat(args.key_file)
        except OSError:
            sys.exit('cannot read the key file %s' % args.key_file)
        if st.st_mode & 0o004:
            sys.exit('the key file %s is readable by everybody; chmod 0640 or 0600 it' % args.key_file)
        with open(args.key_file, encoding='utf-8') as fh:
            raw = fh.read()
    else:
        raw = os.environ.get(args.key_env, '')
    key = raw.strip()
    if len(key) < MIN_KEY_LENGTH:
        sys.exit('the MCP key is missing or shorter than %d characters (set %s in env_file; never on the command line)'
                 % (MIN_KEY_LENGTH, args.key_env))
    return key


def refuses_root(allow_root, euid):
    """A server that listens must not run as root unless the operator says so explicitly."""
    return euid == 0 and not allow_root


def parse_args(argv):
    p = argparse.ArgumentParser(prog='mcp_server.py')
    p.add_argument('--name', required=True)
    p.add_argument('--version', required=True)
    p.add_argument('--script', required=True)
    p.add_argument('--config', required=True)
    p.add_argument('--key-env', default='MCP_KEY')
    p.add_argument('--key-file', default='')
    p.add_argument('--listen', default='127.0.0.1')
    p.add_argument('--port', type=int, required=True)
    p.add_argument('--writes', action='store_true')
    p.add_argument('--allow-root', action='store_true')
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if refuses_root(args.allow_root, os.geteuid()):
        sys.exit('refusing to serve as root: run it as the unprivileged service account (see the README), '
                 'or pass --allow-root if you really mean it')
    key = load_key(args)
    os.environ.pop(args.key_env, None)          # the key lives in this process only
    server = Server(args, key)
    allowed = set('http://%s:%d' % (h, args.port) for h in ('localhost', '127.0.0.1', args.listen))
    httpd = http.server.ThreadingHTTPServer((args.listen, args.port), make_handler(server, allowed, key))
    httpd.daemon_threads = True
    if args.listen not in LOOPBACK:
        sys.stderr.write('WARNING: listening on %s without TLS: the API key travels in clear text; keep the port '
                         'on localhost or put a TLS proxy in front\n' % args.listen)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    mode = 'writes on' if args.writes else 'read-only'
    sys.stderr.write('%s MCP on http://%s:%d/mcp (%s)\n' % (args.name, args.listen, args.port, mode))
    sys.stderr.flush()
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        server.ctx.stop_all()                   # a running script does not outlive the server


if __name__ == '__main__':
    main()
