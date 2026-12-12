"""Runs subscribe() against a fake app websocket: TLS on 127.0.0.1 with a
certificate for 'localhost' only, a token check at the handshake, and the
app's session / update / ack protocol."""

import asyncio
import json
import os
import shutil
import ssl
from http import HTTPStatus

import pytest

websockets_server = pytest.importorskip('websockets.asyncio.server')

from screenplan_client_local_interface import ClientLocalInterface
from screenplan_client_local_interface.interface import CERT_FILES, SERVER_CONFIG_FILE, TOKEN_FILE

from test_interface import make_cert, write_json

pytestmark = pytest.mark.skipif(shutil.which('openssl') is None, reason='needs openssl to make a certificate')


class FakeFeed:
    """The app's /subscribe/<feed>: refuses a wrong token at the handshake,
    then sends a session with the first state and the updates it is given."""

    def __init__(self, cert, key, token='token-1', updates=()):
        self.token = token
        self.updates = list(updates)
        self.handshakes = []  # (path, Authorization) of every attempt
        self.acks = []
        self.cert, self.key = cert, key

    def _check_token(self, connection, request):
        self.handshakes.append((request.path, request.headers.get('Authorization')))
        if request.headers.get('Authorization') != 'Bearer ' + self.token:
            return connection.respond(HTTPStatus.FORBIDDEN, 'Invalid token\n')
        return None

    async def _handle(self, ws):
        await ws.send(json.dumps({'type': 'session', 'sessionId': 's1', 'initialData': {'list': []}}))
        for update in self.updates:
            await ws.send(json.dumps({'type': 'update', 'sessionId': 's1', 'data': update}))
        try:
            async for raw in ws:
                self.acks.append(json.loads(raw))
        except Exception:
            pass

    async def __aenter__(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, self.key)
        self.server = await websockets_server.serve(
            self._handle, '127.0.0.1', 0, ssl=context, process_request=self._check_token)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


@pytest.fixture
def certs(tmp_path):
    return make_cert(str(tmp_path))


def install(user_data, port, cert, token='token-1'):
    write_json(os.path.join(user_data, TOKEN_FILE), {'server_auth_hash': token})
    write_json(os.path.join(user_data, SERVER_CONFIG_FILE), {'port': port})
    if cert:
        os.makedirs(os.path.join(user_data, 'certs'), exist_ok=True)
        shutil.copy(cert, os.path.join(user_data, CERT_FILES[0]))
    return ClientLocalInterface(user_data=user_data, env={}, token_wait_seconds=1)


def run(coroutine, timeout=10):
    return asyncio.run(asyncio.wait_for(coroutine, timeout))


def test_follows_a_feed_over_the_certificate_until_on_update_ends_it(tmp_path, certs):
    key, cert = certs

    async def scenario():
        async with FakeFeed(cert, key, updates=[{'list': [{'script_id': 'a'}]}]) as feed:
            local = install(str(tmp_path / 'ud'), feed.port, cert)
            seen, connected = [], []

            def on_update(data):
                seen.append(data)
                return {'done': True} if data['list'] else None

            handle = await local.subscribe('running_scripts', on_update,
                                           on_connection_established=lambda: connected.append(True))
            result = await handle.wait()
            await handle.close()
            return feed, seen, connected, result

    feed, seen, connected, result = run(scenario())
    assert result == {'done': True}
    assert seen == [{'list': []}, {'list': [{'script_id': 'a'}]}]
    assert connected == [True]
    assert feed.handshakes == [('/subscribe/running_scripts', 'Bearer token-1')]
    assert {'type': 'ack', 'sessionId': 's1'} in feed.acks


def test_a_wrong_token_is_refused_and_a_rotated_one_is_read_on_reconnect(tmp_path, certs):
    key, cert = certs

    async def scenario():
        async with FakeFeed(cert, key, token='token-2', updates=[{'list': ['x']}]) as feed:
            user_data = str(tmp_path / 'ud')
            local = install(user_data, feed.port, cert, token='token-1')
            handle = await local.subscribe('running_scripts', lambda data: data['list'] or None,
                                           reconnect_initial_delay=0.1)
            await asyncio.sleep(0.3)
            refused = list(feed.handshakes)
            write_json(os.path.join(user_data, TOKEN_FILE), {'server_auth_hash': 'token-2'})
            result = await handle.wait()
            await handle.close()
            return feed, refused, result

    feed, refused, result = run(scenario())
    assert refused and all(auth == 'Bearer token-1' for _, auth in refused)
    assert feed.handshakes[-1][1] == 'Bearer token-2'
    assert result == ['x']


def test_a_token_that_stays_wrong_never_gets_the_feed(tmp_path, certs):
    key, cert = certs

    async def scenario():
        async with FakeFeed(cert, key, token='token-2') as feed:
            local = install(str(tmp_path / 'ud'), feed.port, cert, token='wrong')
            seen = []
            handle = await local.subscribe('running_scripts', seen.append, reconnect_initial_delay=0.05)
            await asyncio.sleep(0.4)
            await handle.close()
            return feed, seen

    feed, seen = run(scenario())
    assert len(feed.handshakes) >= 2  # it keeps retrying, with backoff
    assert all(auth == 'Bearer wrong' for _, auth in feed.handshakes)
    assert seen == [] and feed.acks == []


def test_no_certificate_sends_no_token(tmp_path, certs):
    key, cert = certs

    async def scenario():
        async with FakeFeed(cert, key) as feed:
            local = install(str(tmp_path / 'ud'), feed.port, cert=None)
            handle = await local.subscribe('running_scripts', lambda data: True, reconnect_initial_delay=0.05)
            await asyncio.sleep(0.3)
            await handle.close()
            return feed

    assert run(scenario()).handshakes == []


def test_a_certificate_that_does_not_match_gets_no_token(tmp_path, certs):
    key, cert = certs
    other = tmp_path / 'other'
    other.mkdir()
    _, other_cert = make_cert(str(other))

    async def scenario():
        async with FakeFeed(cert, key) as feed:
            local = install(str(tmp_path / 'ud'), feed.port, other_cert)
            handle = await local.subscribe('running_scripts', lambda data: True, reconnect_initial_delay=0.05)
            await asyncio.sleep(0.3)
            await handle.close()
            return feed

    assert run(scenario()).handshakes == []
