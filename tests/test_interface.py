"""Runs the interface against a fake ScreenPlan app: an HTTPS server on
127.0.0.1 with a certificate for 'localhost' only, as the Controller's is."""

import json
import os
import shutil
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from screenplan_client_local_interface import (
    ClientLocalInterface,
    LocalInterfaceError,
    find_local_paths,
)
from screenplan_client_local_interface.interface import CERT_FILES, SERVER_CONFIG_FILE, TOKEN_FILE

pytestmark = pytest.mark.skipif(shutil.which('openssl') is None, reason='needs openssl to make a certificate')


def make_cert(folder):
    key, cert = os.path.join(folder, 'key.pem'), os.path.join(folder, 'cert.pem')
    subprocess.run([
        'openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
        '-keyout', key, '-out', cert, '-subj', '/CN=localhost',
        '-addext', 'subjectAltName=DNS:localhost',
    ], check=True, capture_output=True)
    return key, cert


class FakeApp:
    """Answers like the app: a token check, then a canned answer per route."""

    def __init__(self, cert, key, product='controller', token='token-1', port=0):
        self.token = token
        self.product = product
        self.calls = []
        self.presence = []
        self.queries = []
        self.answers = {}
        app = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, method):
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length else b''
                if self.headers.get('Content-Type', '').startswith('multipart/form-data'):
                    body = {'multipart': raw}
                else:
                    body = json.loads(raw) if raw else None
                path = self.path.split('?')[0]
                app.calls.append((method, path, self.headers.get('Authorization'), body))
                app.presence.append(self.headers.get('X-ScreenPlan-Presence'))
                app.queries.append(self.path.partition('?')[2])
                if self.headers.get('Authorization') != 'Bearer ' + app.token:
                    return self._send(403, {'message': 'forbidden'})
                if path == '/api/host-identity':
                    identity = {'product': app.product, 'hostSerial': None if app.product == 'client' else '10'}
                    if app.product == 'client':
                        identity['defaultHost'] = app.answers.get('defaultHost')
                    return self._send(200, identity)
                status, answer = app.answers.get(path, (404, {'message': 'no route'}))
                return self._send(status, answer(body) if callable(answer) else answer)

            def _send(self, status, payload):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._answer('GET')

            def do_POST(self):
                self._answer('POST')

        self.server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def write_json(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as handle:
        json.dump(value, handle)


@pytest.fixture
def user_data(tmp_path):
    return str(tmp_path / 'ScriptEngineController')


@pytest.fixture
def app(tmp_path, user_data):
    key, cert = make_cert(str(tmp_path))
    fake = FakeApp(cert, key)
    write_json(os.path.join(user_data, TOKEN_FILE), {'server_auth_hash': fake.token})
    write_json(os.path.join(user_data, SERVER_CONFIG_FILE), {'port': fake.port})
    os.makedirs(os.path.join(user_data, 'certs'))
    shutil.copy(cert, os.path.join(user_data, CERT_FILES[0]))
    yield fake
    fake.close()


def interface(user_data, **kwargs):
    return ClientLocalInterface(user_data=user_data, env={}, token_wait_seconds=1, **kwargs)


def test_finds_port_cert_and_token_in_user_data(app, user_data):
    paths = find_local_paths(user_data=user_data, env={})
    assert paths.port == app.port
    assert paths.cert_file == os.path.join(user_data, CERT_FILES[0])
    assert paths.data_root == user_data


def test_env_from_the_app_wins(tmp_path):
    token_file = str(tmp_path / 'env-x' / 'assets' / 'server_auth_hash.json')
    config = str(tmp_path / 'env-x' / 'assets' / 'server_config.json')
    write_json(config, {'port': 3859, 'dataRoot': str(tmp_path / 'data')})
    paths = find_local_paths(env={'SCREENPLAN_AUTH_HASH_PATH': token_file, 'SCREENPLAN_SERVER_CONFIG_PATH': config})
    assert paths.user_data == str(tmp_path / 'env-x')
    assert (paths.port, paths.data_root) == (3859, str(tmp_path / 'data'))


def test_falls_back_to_the_client_folder(tmp_path, monkeypatch):
    monkeypatch.setattr('screenplan_client_local_interface.interface.default_app_data_folder', lambda: str(tmp_path))
    write_json(str(tmp_path / 'ScreenPlan Client' / TOKEN_FILE), {'server_auth_hash': 't'})
    assert find_local_paths(env={}).user_data == str(tmp_path / 'ScreenPlan Client')
    write_json(str(tmp_path / 'ScriptEngineController' / TOKEN_FILE), {'server_auth_hash': 't'})
    assert find_local_paths(env={}).user_data == str(tmp_path / 'ScriptEngineController')


def test_run_script_on_a_controller_verifies_the_certificate(app, user_data):
    app.answers['/api/vcs/run'] = (200, lambda body: {'scriptId': 's1', **body})
    local = interface(user_data)
    assert local.session.verify  # checked against the certificate, by 'localhost'
    answer = local.run_script('Folder/Script', inputs={'q': 'x'}, devices={'desktop0': 'host'})
    assert answer['scriptId'] == 's1'
    method, path, auth, body = app.calls[-1]
    assert (method, path, auth) == ('POST', '/api/vcs/run', 'Bearer token-1')
    assert body == {'workspace': 'Default', 'name': 'Folder/Script', 'inputs': {'q': 'x'},
                    'logLevel': 'info', 'duration': '0h30m', 'devices': {'desktop0': 'host'}}
    assert 'approvedSecrets' not in body


def test_a_certificate_that_does_not_match_is_refused(app, user_data, tmp_path):
    (tmp_path / 'other').mkdir()
    _, other_cert = make_cert(str(tmp_path / 'other'))
    shutil.copy(other_cert, os.path.join(user_data, CERT_FILES[0]))
    with pytest.raises(Exception) as error:
        interface(user_data).identity()
    assert 'SSL' in type(error.value).__name__ or 'certificate' in str(error.value).lower()


def test_on_a_client_runs_go_through_remote_request_to_the_default_host(app, user_data):
    app.product = 'client'
    app.answers['defaultHost'] = '01'
    app.answers['/api/remote-request'] = (200, lambda body: {'hostSerial': body['hostSerial'], 'data': {'scriptId': 's2'}})
    assert interface(user_data).run_script('Script') == {'scriptId': 's2'}
    _, path, _, body = app.calls[-1]
    assert path == '/api/remote-request'
    assert (body['hostSerial'], body['path'], body['payload']['name']) == ('01', '/api/vcs/run', 'Script')


def test_a_client_without_a_default_host_needs_one(app, user_data):
    app.product = 'client'
    with pytest.raises(LocalInterfaceError) as error:
        interface(user_data).run_script('Script')
    assert error.value.code == 'NO_DEFAULT_HOST'


def test_host_serial_on_a_controller_relays(app, user_data):
    app.answers['/api/remote-request'] = (200, {'data': {'scriptId': 's3'}})
    assert interface(user_data).run_script('Script', host_serial='03') == {'scriptId': 's3'}
    assert app.calls[-1][3]['hostSerial'] == '03'


def test_a_rotated_token_is_reread_after_a_403(app, user_data):
    app.answers['/api/updateQueue'] = (200, {'updateActionResults': [{'scriptId': 'q1'}]})
    local = interface(user_data)
    app.token = 'token-2'
    timer = threading.Timer(0.2, write_json, (os.path.join(user_data, TOKEN_FILE), {'server_auth_hash': 'token-2'}))
    timer.start()
    assert local.queue_script({'script_name': 'Script'}) == 'q1'
    assert [call[2] for call in app.calls] == ['Bearer token-1', 'Bearer token-2']
    assert app.calls[-1][3] == {'updateActions': [{'updateAction': 'create', 'updateObject': {'script_name': 'Script'}}]}


def test_a_token_that_stays_wrong_raises_a_403_after_one_retry(app, user_data):
    app.answers['/api/updateQueue'] = (200, {'updateActionResults': [{'scriptId': 'q1'}]})
    app.token = 'token-2'  # the file keeps token-1: no new token ever comes
    with pytest.raises(LocalInterfaceError) as error:
        interface(user_data).queue_script({'script_name': 'Script'})
    assert error.value.status == 403
    assert [call[2] for call in app.calls] == ['Bearer token-1', 'Bearer token-1']


def test_an_error_answer_raises_with_its_body(app, user_data):
    app.answers['/api/vcs/run'] = (409, {'error': 'REFUSED', 'reason': 'types-secrets', 'message': 'needs approval'})
    with pytest.raises(LocalInterfaceError) as error:
        interface(user_data).run_script('Script')
    assert (error.value.status, error.value.code) == (409, 'REFUSED')
    assert 'needs approval' in str(error.value)


def test_no_token_file_says_so(tmp_path):
    with pytest.raises(LocalInterfaceError, match='no ScreenPlan token'):
        ClientLocalInterface(user_data=str(tmp_path / 'none'), env={}).token()


def test_files_go_up_as_multipart_with_the_payload_field(app, user_data):
    app.answers['/api/upload'] = (200, {'ok': True})
    answer = interface(user_data).request('POST', '/api/upload', {'kind': 'capture'},
                                          files=[('file', ('a.png', b'PNGDATA', 'image/png'))])
    assert answer == {'ok': True}
    raw = app.calls[-1][3]['multipart']
    assert b'name="payload"' in raw and b'{"kind": "capture"}' in raw and b'PNGDATA' in raw


def test_no_certificate_sends_nothing(app, user_data):
    os.remove(os.path.join(user_data, CERT_FILES[0]))
    local = interface(user_data)
    with pytest.raises(LocalInterfaceError) as error:
        local.run_script('Script')
    assert error.value.code == 'NO_CERTIFICATE'
    assert app.calls == []


def test_a_certificate_written_after_start_is_picked_up(app, user_data, tmp_path):
    cert = os.path.join(user_data, CERT_FILES[0])
    saved = str(tmp_path / 'saved.pem')
    shutil.move(cert, saved)
    local = interface(user_data)
    shutil.move(saved, cert)
    assert local.identity()['product'] == 'controller'


def test_the_clients_loopback_certificate_counts(app, user_data):
    shutil.move(os.path.join(user_data, CERT_FILES[0]), os.path.join(user_data, CERT_FILES[1]))
    local = interface(user_data)
    assert local.paths.cert_file.endswith('ScreenPlan-LoopbackCert.pem')
    assert local.identity()['product'] == 'controller'


def test_an_api_key_goes_with_the_presence_token_and_a_403_is_not_retried(app, user_data):
    write_json(os.path.join(user_data, 'assets', 'local_presence.json'), {'presence': 'here-1'})
    local = interface(user_data, api_key='spk_abcd1234_secret')
    app.token = 'spk_abcd1234_secret'
    app.answers['/api/vcs/run'] = (200, {'scriptId': 's1', 'version': '1.2.0'})
    assert local.run_script('Q', inputs={'month': "'2026-12'"}, version='v1.2.0')['version'] == '1.2.0'
    assert app.presence[-1] == 'here-1'
    assert app.calls[-1][3]['version'] == 'v1.2.0'

    app.answers['/api/vcs/run'] = (403, {'error': 'NEEDS_APPROVAL', 'message': 'not granted'})
    before = len(app.calls)
    with pytest.raises(LocalInterfaceError) as error:
        local.run_script('Q')
    assert error.value.code == 'NEEDS_APPROVAL'
    assert len(app.calls) == before + 1


def test_call_tool_waits_for_the_result(app, user_data, monkeypatch):
    monkeypatch.setattr('screenplan_client_local_interface.interface.RUN_POLL_SECONDS', 0)
    local = interface(user_data)
    app.answers['/api/agent-toolkits/invoices/call'] = (200, {'scriptId': 't1', 'callId': 'c1'})
    states = iter([{'status': 'started', 'done': False}, {'status': 'completed', 'done': True, 'result': {'outputs': {'total': 3}}}])
    app.answers['/api/agent-toolkits/call-state'] = (200, lambda body: next(states))
    answer = local.call_tool('invoices', 'sync_month', inputs={'month': "'2026-12'"})
    assert answer['result']['outputs'] == {'total': 3}
    assert app.calls[1][3] == {'workspace': 'Default', 'tool': 'sync_month', 'inputs': {'month': "'2026-12'"}}
    assert app.queries[-1] == 'scriptId=t1'


def test_a_wait_gives_up_after_its_timeout(app, user_data, monkeypatch):
    monkeypatch.setattr('screenplan_client_local_interface.interface.RUN_POLL_SECONDS', 0)
    local = interface(user_data)
    app.answers['/api/vcs/run'] = (200, {'scriptId': 's2'})
    app.answers['/api/vcs/test-run'] = (200, {'status': 'started', 'done': False})
    with pytest.raises(LocalInterfaceError) as error:
        local.run_script('Q', wait=True, wait_timeout=0)
    assert error.value.code == 'RUN_TIMEOUT'
