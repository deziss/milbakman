#!/usr/bin/env python3
"""Tests for mcp_server.py and the `mcp` command of milvus.sh: the HTTP contract, fixed argument lists,
enumerated values only, masking, one action at a time, and writes off by default.

    python3 tests/test_mcp.py

A fake milvus.sh stands in for the script; it logs every argument list it is called with.
"""
import http.server
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, 'milvus.sh')
KEY = 'k' * 40                       # a 40-character test key, never a real one

FAKE = r'''#!/usr/bin/env python3
import json, os, sys, time
a = sys.argv[1:]
with open(os.environ['FAKE_LOG'], 'a') as fh:
    fh.write(json.dumps(a) + '\n')
if a[:1] == ['version']:
    print('1.0.0')
elif a[:1] == ['config']:
    print('endpoint: s3://AK:SECRETVALUE@minio.example:9000/bucket')
    print('access_key = "AKIAABCDEFGHIJKLMNOP"  password=hunter2')
elif a[:1] == ['list']:
    print('local: daily_1 (12M)')
elif a[:1] == ['status']:
    print('Source localhost:19530  [HEALTHY]')
elif a[:1] == ['backup']:
    if '--cadence' in a and a[a.index('--cadence') + 1] == 'hourly':
        time.sleep(3)
    print('backed up ' + ' '.join(a))
sys.exit(0)
'''


def load_server():
    spec = importlib.util.spec_from_file_location('mcp_server', os.path.join(ROOT, 'mcp_server.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = load_server()
M.LOG = False


class Harness(object):
    def __init__(self, writes=False):
        self.dir = tempfile.mkdtemp(prefix='mcp-test-')
        self.log = os.path.join(self.dir, 'calls.log')
        self.script = os.path.join(self.dir, 'milvus.sh')
        with open(self.script, 'w') as fh:
            fh.write(FAKE)
        os.chmod(self.script, 0o755)
        os.environ['FAKE_LOG'] = self.log
        args = M.parse_args(['--name', 'milbakman', '--version', '1.0.0', '--script', self.script,
                             '--config', os.path.join(self.dir, '.env'), '--key-env', 'MILBAKMAN_MCP_TOKEN_TEST',
                             '--port', '0'] + (['--writes'] if writes else []))
        self.server = M.Server(args, KEY)
        self.httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), http.server.BaseHTTPRequestHandler)
        self.port = self.httpd.server_address[1]
        allowed = set(['http://localhost:%d' % self.port, 'http://127.0.0.1:%d' % self.port])
        self.httpd.RequestHandlerClass = M.make_handler(self.server, allowed, KEY)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def request(self, method='POST', body=None, key=KEY, path='/mcp', headers=None, raw=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode('utf-8'))
        req = urllib.request.Request('http://127.0.0.1:%d%s' % (self.port, path), data=data, method=method)
        req.add_header('Content-Type', 'application/json')
        if key is not None:
            req.add_header('Authorization', 'Bearer ' + key)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                text = r.read().decode('utf-8')
                return r.status, dict(r.headers), (json.loads(text) if text else None)
        except urllib.error.HTTPError as e:
            with e:
                text = e.read().decode('utf-8')
                return e.code, dict(e.headers), (json.loads(text) if text else None)

    def call(self, name, arguments=None, rid=1):
        return self.request(body={'jsonrpc': '2.0', 'id': rid, 'method': 'tools/call',
                                  'params': {'name': name, 'arguments': arguments or {}}})

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return [json.loads(line) for line in fh]


def structured(resp):
    return resp[2]['result']['structuredContent']


READ_TOOLS = {'show_config', 'list_backups', 'get_status', 'get_version', 'get_job_status'}
WRITE_TOOLS = {'backup_milvus'}


class HttpContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = Harness(writes=True)

    @classmethod
    def tearDownClass(cls):
        cls.h.close()

    def test_no_key_and_wrong_key_are_401_with_challenge(self):
        st, hd, _ = self.h.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, key=None)
        self.assertEqual((st, hd.get('WWW-Authenticate')), (401, 'Bearer'))
        self.assertEqual(self.h.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, key='x' * 40)[0], 401)

    def test_key_in_query_string_is_not_accepted(self):
        st, _, _ = self.h.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, key=None,
                                  path='/mcp?api_key=' + KEY)
        self.assertEqual(st, 401)

    def test_foreign_origin_is_403_and_own_origin_passes(self):
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}
        self.assertEqual(self.h.request(body=body, headers={'Origin': 'https://evil.example'})[0], 403)
        self.assertEqual(self.h.request(body=body, headers={'Origin': 'http://localhost:%d' % self.h.port})[0], 200)

    def test_get_delete_unknown_path_and_bad_bodies(self):
        self.assertEqual(self.h.request(method='GET', body=None)[0], 405)
        self.assertEqual(self.h.request(method='DELETE', body=None)[0], 405)
        self.assertEqual(self.h.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}, path='/x')[0], 404)
        self.assertEqual(self.h.request(raw=b'{not json')[0], 400)
        self.assertEqual(self.h.request(body=[{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}])[0], 400)
        self.assertEqual(self.h.request(raw=b'{"x":"' + b'a' * (M.MAX_BODY + 10) + b'"}')[0], 413)
        self.assertEqual(self.h.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
                                        headers={'MCP-Protocol-Version': '1999-01-01'})[0], 400)

    def test_initialize_notification_and_listing(self):
        st, _, body = self.h.request(body={'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                                           'params': {'protocolVersion': '2025-11-25'}})
        self.assertEqual(body['result']['protocolVersion'], '2025-11-25')
        self.assertEqual(body['result']['serverInfo']['name'], 'milbakman-mcp')
        self.assertEqual(self.h.request(body={'jsonrpc': '2.0', 'method': 'notifications/initialized'})[0], 202)
        _, _, body = self.h.request(body={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        self.assertEqual(set(t['name'] for t in body['result']['tools']), READ_TOOLS | WRITE_TOOLS)
        for t in body['result']['tools']:
            self.assertFalse(t['inputSchema']['additionalProperties'])
            self.assertIn('openWorldHint', t['annotations'])


class ReadOnlyByDefault(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = Harness(writes=False)

    @classmethod
    def tearDownClass(cls):
        cls.h.close()

    def test_write_is_not_listed_and_cannot_be_called(self):
        _, _, body = self.h.request(body={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        self.assertEqual(set(t['name'] for t in body['result']['tools']), READ_TOOLS)
        st, _, body = self.h.call('backup_milvus', {'cadence': 'daily'})
        self.assertEqual(body['error']['code'], -32602)
        self.assertEqual([c for c in self.h.calls() if c[:1] == ['backup']], [])

    def test_read_tools_answer_and_mask(self):
        out = structured(self.h.call('show_config', {'mode': 'target', 'storage': 's3'}))
        self.assertIn('minio.example', out['output'])
        for secret in ['SECRETVALUE', 'hunter2', 'AKIAABCDEFGHIJKLMNOP']:
            self.assertNotIn(secret, out['output'])
        self.assertIn(['config', 'target', '--s3'], self.h.calls())
        self.assertIn('daily_1', structured(self.h.call('list_backups', {'scope': 'local'}))['output'])
        self.assertIn(['list', '--local-only'], self.h.calls())
        self.assertIn('HEALTHY', structured(self.h.call('get_status'))['output'])
        self.assertEqual(structured(self.h.call('get_version'))['version'], '1.0.0')


class Arguments(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = Harness(writes=True)

    @classmethod
    def tearDownClass(cls):
        cls.h.close()

    def assertMended(self, resp):
        self.assertEqual(resp[0], 200)
        self.assertTrue(resp[2]['result']['isError'])
        self.assertTrue(structured(resp).get('error'))

    def test_only_listed_values_are_accepted(self):
        self.assertMended(self.h.call('backup_milvus', {'cadence': 'yearly'}))
        self.assertMended(self.h.call('backup_milvus', {'cadence': '--all'}))
        self.assertMended(self.h.call('backup_milvus', {'cadence': 'daily', 'storage': 'azure'}))
        self.assertMended(self.h.call('backup_milvus', {}))
        self.assertMended(self.h.call('backup_milvus', {'cadence': 'daily', 'dest': '/tmp/x'}))
        self.assertMended(self.h.call('show_config', {'mode': 'both'}))
        self.assertMended(self.h.call('list_backups', {'scope': 'everything'}))
        self.assertMended(self.h.call('get_job_status', {'job_id': 'one'}))
        self.assertEqual([c for c in self.h.calls() if c[:1] == ['backup']], [])


class WritesAndOneAtATime(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = Harness(writes=True)
        cls._old = M.WAIT_SECONDS
        M.WAIT_SECONDS = 0.5

    @classmethod
    def tearDownClass(cls):
        M.WAIT_SECONDS = cls._old
        cls.h.close()

    def wait_done(self):
        for _ in range(100):
            st = structured(self.h.call('get_job_status'))
            if st.get('state') != 'running':
                return st
            threading.Event().wait(0.1)
        self.fail('job did not finish')

    def test_backup_runs_in_background_and_second_is_refused(self):
        st = structured(self.h.call('backup_milvus', {'cadence': 'hourly'}))
        self.assertEqual(st['state'], 'running')
        resp = self.h.call('backup_milvus', {'cadence': 'daily', 'storage': 'local'}, rid=5)
        self.assertIn('already running', structured(resp)['error'])
        done = self.wait_done()
        self.assertEqual(done['state'], 'succeeded')
        self.assertIn(['backup', '--cadence', 'hourly'], self.h.calls())

    def test_storage_choice_becomes_a_fixed_flag(self):
        structured(self.h.call('backup_milvus', {'cadence': 'daily', 'storage': 's3'}))
        self.wait_done()
        self.assertIn(['backup', '--cadence', 'daily', '--s3'], self.h.calls())


class StartupRules(unittest.TestCase):
    def test_short_key_is_refused(self):
        args = M.parse_args(['--name', 'm', '--version', '1', '--script', '/x', '--config', '/y', '--port', '1'])
        os.environ[args.key_env] = 'short'
        with self.assertRaises(SystemExit):
            M.load_key(args)
        os.environ.pop(args.key_env, None)

    def test_masking_and_output_cap(self):
        out = M.mask('s3://AK:SEC@h password="p w" token=abc AKIAABCDEFGHIJKLMNOP ' + KEY, KEY)
        for secret in ['SEC', 'p w', 'abc', 'AKIAABCDEFGHIJKLMNOP', KEY]:
            self.assertNotIn(secret, out)
        text, truncated = M.clean(b'\x1b[31mred\x1b[0m\r\n' + b'x' * (M.OUTPUT_CAP + 10), '')
        self.assertTrue(truncated)
        self.assertNotIn('\x1b', text)


class McpCommand(unittest.TestCase):
    def run_sh(self, env_extra):
        env = dict(os.environ)
        for k in list(env):
            if k.startswith('MILBAKMAN_MCP_'):
                env.pop(k)
        env.update(env_extra)
        return subprocess.run(['bash', SCRIPT, 'mcp'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=60, env=env, cwd=ROOT)

    def test_off_by_default(self):
        r = self.run_sh({})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('mcp is off', r.stderr)

    def test_short_key_stops_the_start(self):
        r = self.run_sh({'MILBAKMAN_MCP_ENABLED': 'true', 'MILBAKMAN_MCP_TOKEN': 'change_me',
                         'MILBAKMAN_MCP_PORT': '18797'})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('shorter than 32', r.stderr)


JOB_NAME = 'backup_milvus'
JOB_ARGS = {'cadence': 'daily'}
JOB_READ_TOOL = 'get_version'


# ---------------------------------------------------------------------------
#  Hardening tests: socket timeout, bounded output, masking before the cut, concurrency limit,
#  root refusal, non-loopback warning, and no script left running after SIGTERM or a timeout.
# ---------------------------------------------------------------------------
BIG = r'''#!/usr/bin/env python3
import sys
sys.stdout.write('x' * 300000 + 'HEAD-OR-TAIL-MARKER-END\n')
'''

SLOW = r'''#!/usr/bin/env python3
import os, subprocess, sys, time
if sys.argv[1:2] == ['_py']:
    print('media')
    print('app')
    sys.exit(0)
child = subprocess.Popen(['sleep', '60'])
with open(os.path.join(os.environ['FAKE_DIR'], 'child.pid'), 'w') as fh:
    fh.write(str(child.pid))
print('started', flush=True)
time.sleep(60)
'''


def write_script(d, name, text):
    path = os.path.join(d, name)
    with open(path, 'w') as fh:
        fh.write(text)
    os.chmod(path, 0o755)
    return path


def alive(pid):
    try:
        with open('/proc/%d/stat' % pid) as fh:
            state = fh.read().rsplit(')', 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != 'Z'


def wait_until(fn, seconds=10.0):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.1)
    return False


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Hardening(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='mcp-hard-')
        os.environ['FAKE_DIR'] = self.dir
        self.slow = write_script(self.dir, 'slow.sh', SLOW)
        self.big = write_script(self.dir, 'big.sh', BIG)

    def server_for(self, script, extra=()):
        args = M.parse_args(['--name', 'x', '--version', '1', '--script', script, '--config', '/unused',
                             '--key-env', 'HARD_KEY_TEST', '--port', '1'] + list(extra))
        return M.Server(args, KEY)

    def job(self, server, arguments):
        return server.dispatch({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                'params': {'name': JOB_NAME, 'arguments': arguments}})['result']['structuredContent']

    def test_silent_client_is_dropped_after_the_socket_timeout(self):
        old = M.SOCKET_TIMEOUT
        M.SOCKET_TIMEOUT = 1
        try:
            h = Harness(writes=False)
        finally:
            M.SOCKET_TIMEOUT = old
        try:
            s = socket.create_connection(('127.0.0.1', h.port), timeout=10)
            self.assertEqual(s.recv(1), b'')          # closed by the server, not held open
            s.close()
        finally:
            h.close()

    def test_output_is_capped_while_reading_and_keeps_the_right_end(self):
        ctx = self.server_for(self.big).ctx
        head = ctx.execute(['x'], 30, keep='head')
        tail = ctx.execute(['x'], 30, keep='tail')
        self.assertTrue(head.truncated and tail.truncated)
        self.assertLessEqual(len(head.text.encode('utf-8')), M.OUTPUT_CAP + 100)
        self.assertNotIn('HEAD-OR-TAIL-MARKER-END', head.text)
        self.assertIn('HEAD-OR-TAIL-MARKER-END', tail.text)

    def test_secret_across_the_cut_is_masked_before_the_cut(self):
        raw = b'x' * (M.OUTPUT_CAP - 10) + b'password=hunter2hunter2' + b'y' * 100
        text, truncated = M.clean(raw, KEY, 'head')
        self.assertTrue(truncated)
        self.assertNotIn('hunter', text)
        self.assertNotIn('2hunter', text)

    def test_too_many_calls_at_once_get_429(self):
        h = Harness(writes=False)
        try:
            held = [h.server.slots.acquire(blocking=False) for _ in range(M.MAX_CONCURRENT)]
            self.assertEqual(held, [True] * M.MAX_CONCURRENT)
            st, hd, body = h.call(JOB_READ_TOOL)
            self.assertEqual(st, 429)
            self.assertEqual(hd.get('Retry-After'), '1')
            for _ in held:
                h.server.slots.release()
            self.assertEqual(h.call(JOB_READ_TOOL)[0], 200)
        finally:
            h.close()

    def test_root_is_refused_unless_allowed(self):
        self.assertTrue(M.refuses_root(False, 0))
        self.assertFalse(M.refuses_root(True, 0))
        self.assertFalse(M.refuses_root(False, 1000))

    def test_non_loopback_listen_warns_on_stderr(self):
        port = free_port()
        env = dict(os.environ, HARD_KEY_TEST=KEY)
        p = subprocess.Popen(['python3', os.path.join(ROOT, 'mcp_server.py'), '--name', 'x', '--version', '1',
                              '--script', self.slow, '--config', '/unused', '--key-env', 'HARD_KEY_TEST',
                              '--listen', '0.0.0.0', '--port', str(port)], stderr=subprocess.PIPE, env=env,
                             universal_newlines=True)
        try:
            line = p.stderr.readline()
            self.assertIn('WARNING', line)
            self.assertIn('without TLS', line)
        finally:
            p.terminate()
            p.wait(timeout=10)

    def test_timeout_kills_the_job_and_its_child(self):
        server = self.server_for(self.slow, ['--writes'])
        old = M.JOB_TIMEOUT
        M.JOB_TIMEOUT = 1
        try:
            st = self.job(server, JOB_ARGS)
            self.assertIn(st['state'], ('running', 'timed_out'))
            self.assertTrue(wait_until(lambda: os.path.exists(os.path.join(self.dir, 'child.pid'))))
            child = int(open(os.path.join(self.dir, 'child.pid')).read())
            self.assertTrue(wait_until(lambda: server.jobs.last.state == 'timed_out', 15))
            self.assertTrue(wait_until(lambda: not alive(child), 5), 'the job child survived its timeout')
        finally:
            M.JOB_TIMEOUT = old
            server.ctx.stop_all()

    def test_sigterm_stops_the_server_and_the_running_job(self):
        port = free_port()
        env = dict(os.environ, HARD_KEY_TEST=KEY, FAKE_DIR=self.dir)
        p = subprocess.Popen(['python3', os.path.join(ROOT, 'mcp_server.py'), '--name', 'x', '--version', '1',
                              '--script', self.slow, '--config', '/unused', '--key-env', 'HARD_KEY_TEST',
                              '--writes', '--port', str(port)], stderr=subprocess.PIPE, env=env,
                             universal_newlines=True)
        try:
            self.assertIn('MCP on', p.stderr.readline())
            body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                               'params': {'name': JOB_NAME, 'arguments': JOB_ARGS}}).encode('utf-8')
            req = urllib.request.Request('http://127.0.0.1:%d/mcp' % port, data=body, method='POST',
                                         headers={'Authorization': 'Bearer ' + KEY,
                                                  'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=20) as r:
                self.assertEqual(r.status, 200)
            self.assertTrue(wait_until(lambda: os.path.exists(os.path.join(self.dir, 'child.pid'))))
            child = int(open(os.path.join(self.dir, 'child.pid')).read())
            p.send_signal(signal.SIGTERM)
            p.wait(timeout=15)
            self.assertTrue(wait_until(lambda: not alive(child), 5), 'the job child survived SIGTERM')
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()


if __name__ == '__main__':
    unittest.main(verbosity=1)
