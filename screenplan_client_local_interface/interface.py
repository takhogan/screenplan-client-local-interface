"""The local interface: find the app, read its token, call its loopback API."""

import json
import os
import socket
import sys
import time
from dataclasses import dataclass
from typing import Optional

import requests
from requests.adapters import HTTPAdapter

CONTROLLER = 'controller'
CLIENT = 'client'

# The userData folder of each product, as build/products.cjs in
# Script-Engine-Controller names it. The Controller kept its old folder name.
USER_DATA_FOLDERS = (
    (CONTROLLER, 'ScriptEngineController'),
    (CLIENT, 'ScreenPlan Client'),
)
DEFAULT_PORT = 3849
TOKEN_FILE = os.path.join('assets', 'server_auth_hash.json')
# The presence token (local-access-policy.md): an API key works only with it,
# so a key copied off this machine is no use. The app rewrites it at every
# start, beside the token file.
PRESENCE_FILE = os.path.join('assets', 'local_presence.json')
PRESENCE_HEADER = 'X-ScreenPlan-Presence'
# How often run_script(wait=True) and call_tool(wait=True) read a run's state.
RUN_POLL_SECONDS = 2
SERVER_CONFIG_FILE = os.path.join('assets', 'server_config.json')
# The Controller's CA signs its loopback certificate; a Client has a
# self-signed loopback certificate instead (src/loopbackCert.mjs).
CERT_FILES = (
    os.path.join('certs', 'ScriptController-CACert.pem'),
    os.path.join('certs', 'ScreenPlan-LoopbackCert.pem'),
)
# The app binds 127.0.0.1 only. Its certificate names 'localhost', not
# 127.0.0.1, so the request goes to 127.0.0.1 and the certificate is checked
# against 'localhost'. Asking for 'localhost' directly costs a 2 s connect
# timeout on Windows, which tries ::1 first.
LOOPBACK_ADDRESS = '127.0.0.1'
CERT_HOSTNAME = 'localhost'
# How long a 403 waits for the app to publish a new token before giving up:
# the app rotates its token at every start.
TOKEN_WAIT_SECONDS = 30
DEFAULT_TIMEOUT_SECONDS = 60
# How long start_controller() waits for a launched app's API, and
# stop_controller() for the app to let go of its port. A cold start signs in,
# makes its certificate and starts its servers; a quit is over in 2-3 s.
START_WAIT_SECONDS = 120
STOP_WAIT_SECONDS = 30
POLL_SECONDS = 0.5


class LocalInterfaceError(Exception):
    """The local app refused a request, or could not be found.

    `status` is the HTTP status (None when no request was made), `body` the
    app's answer, and `code` the typed error it named, when it named one.
    """

    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body
        self.code = body.get('error') if isinstance(body, dict) else None


def default_app_data_folder():
    """Electron's appData folder on this platform."""
    if sys.platform == 'darwin':
        return os.path.expanduser('~/Library/Application Support')
    if sys.platform == 'win32':
        return os.environ.get('APPDATA') or os.path.expanduser('~')
    return os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')


@dataclass
class LocalPaths:
    """Where the local app keeps what a caller needs."""
    user_data: str
    token_file: str
    server_config_file: str
    data_root: str
    port: int
    cert_file: Optional[str]


def _read_json(path):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _valid_port(value):
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value < 65536


def find_local_paths(user_data=None, token_file=None, server_config_file=None, data_root=None, port=None, env=None):
    """Finds the local app's files. Arguments win, then the variables the app
    sets for the processes it starts (SCREENPLAN_AUTH_HASH_PATH,
    SCREENPLAN_SERVER_CONFIG_PATH, SCREENPLAN_DATA_ROOT, SCREENPLAN_USER_DATA_PATH),
    then the Controller's userData folder, then the Client's. A folder counts
    when it holds a token file; with neither (no app has run yet), the folder
    of the one that is installed, the Controller's when both or neither are."""
    env = os.environ if env is None else env
    token_file = token_file or env.get('SCREENPLAN_AUTH_HASH_PATH')
    server_config_file = server_config_file or env.get('SCREENPLAN_SERVER_CONFIG_PATH')
    user_data = user_data or env.get('SCREENPLAN_USER_DATA_PATH')
    if not user_data and token_file:
        user_data = os.path.dirname(os.path.dirname(os.path.abspath(token_file)))
    if not user_data:
        candidates = [os.path.join(default_app_data_folder(), folder) for _, folder in USER_DATA_FOLDERS]
        user_data = next(
            (folder for folder in candidates if os.path.exists(os.path.join(folder, TOKEN_FILE))),
            None
        ) or _installed_folder(candidates, env)
    token_file = token_file or os.path.join(user_data, TOKEN_FILE)
    server_config_file = server_config_file or os.path.join(user_data, SERVER_CONFIG_FILE)
    server_config = _read_json(server_config_file)
    data_root = os.path.expanduser(
        data_root or env.get('SCREENPLAN_DATA_ROOT') or server_config.get('dataRoot') or user_data
    )
    if port is None:
        port = server_config.get('port') if _valid_port(server_config.get('port')) else DEFAULT_PORT
    return LocalPaths(user_data, token_file, server_config_file, data_root, int(port), find_cert_file(data_root))


def _installed_folder(candidates, env):
    """The first userData folder whose app is installed, else the first."""
    from . import launch
    for folder in candidates:
        install = launch.install_for(folder)
        if install and launch.find_installed_app(install, env=env):
            return folder
    return candidates[0]


def find_cert_file(data_root):
    """The certificate the app's loopback API is checked against, or None."""
    return next(
        (path for path in (os.path.join(data_root, name) for name in CERT_FILES) if os.path.exists(path)),
        None
    )


def read_presence(presence_file):
    """The app's presence token, or None when it has not written one yet."""
    value = _read_json(presence_file).get('presence')
    return value if isinstance(value, str) and value else None


def read_token(token_file):
    """The app's loopback token. `auth_hash` is the key older Controllers wrote."""
    auth = _read_json(token_file)
    token = auth.get('server_auth_hash') or auth.get('auth_hash')
    if not token:
        raise LocalInterfaceError(
            'no ScreenPlan token in {}: is ScreenPlan Controller or Client installed and started?'.format(token_file)
        )
    return token


class _LoopbackAdapter(HTTPAdapter):
    """Checks the certificate against 'localhost' while connecting to 127.0.0.1."""

    def init_poolmanager(self, *args, **kwargs):
        kwargs['assert_hostname'] = CERT_HOSTNAME
        kwargs['server_hostname'] = CERT_HOSTNAME
        super().init_poolmanager(*args, **kwargs)


class ClientLocalInterface:
    """The ScreenPlan app on this machine, Controller or Client.

    The token is read from disk on each request, since the app mints a new one
    at every start; a 403 waits for the new one and retries once. Connection
    errors are requests' own exceptions (requests.exceptions.RequestException).

    No request is sent without the app's certificate: any account on the
    machine can listen on 127.0.0.1, and one that took the app's port while the
    app was down would otherwise be handed the token.

    `api_key` (or $SCREENPLAN_API_KEY) calls as an API key made in the app's
    API keys page or by create_api_key, rather than with the app's own token:
    the key reaches only the tools and scripts it names, and is sent with
    the app's presence token, read afresh each request. Without a key the
    interface uses the app's token, which only the app's own helpers should.
    """

    def __init__(self, paths=None, token_wait_seconds=TOKEN_WAIT_SECONDS, timeout=DEFAULT_TIMEOUT_SECONDS, api_key=None, **find_args):
        self.paths = paths or find_local_paths(**find_args)
        self.api_key = api_key or os.environ.get('SCREENPLAN_API_KEY') or None
        self.token_wait_seconds = token_wait_seconds
        self.timeout = timeout
        self.base_url = 'https://{}:{}'.format(LOOPBACK_ADDRESS, self.paths.port)
        self.session = requests.Session()
        self.session.mount(self.base_url, _LoopbackAdapter())
        self.session.verify = self.paths.cert_file
        self._identity = None

    def _require_cert(self):
        """Fails closed: the app writes its certificate at its first start, so a
        missing one is looked for again before giving up."""
        if not self.paths.cert_file:
            self.paths.cert_file = find_cert_file(self.paths.data_root)
            self.session.verify = self.paths.cert_file
        if not self.paths.cert_file:
            raise LocalInterfaceError(
                'no ScreenPlan certificate in {}: not sending the token to an app that cannot prove '
                'it is ScreenPlan (start ScreenPlan Controller or Client once)'.format(
                    os.path.join(self.paths.data_root, 'certs')),
                body={'error': 'NO_CERTIFICATE'},
            )

    # -- the token ---------------------------------------------------------

    def token(self):
        if self.api_key:
            return self.api_key
        return read_token(self.paths.token_file)

    def presence(self):
        presence_file = os.path.join(os.path.dirname(self.paths.token_file), os.path.basename(PRESENCE_FILE))
        return read_presence(presence_file)

    def _wait_for_new_token(self, stale):
        deadline = time.monotonic() + self.token_wait_seconds
        while time.monotonic() < deadline:
            try:
                token = self.token()
            except LocalInterfaceError:
                token = None
            if token and token != stale:
                return token
            time.sleep(0.25)
        return stale

    # -- requests ----------------------------------------------------------

    def _send(self, method, path, token, body, query, files, timeout):
        if files:
            # The app's upload routes read the JSON from a `payload` form field.
            content = {'data': {'payload': json.dumps(body if body is not None else {})}, 'files': files}
        else:
            content = {'json': body}
        headers = {'Authorization': 'Bearer {}'.format(token)}
        if self.api_key:
            presence = self.presence()
            if presence:
                headers[PRESENCE_HEADER] = presence
        # verify per request: requests lets $REQUESTS_CA_BUNDLE replace a
        # session's verify, which would check the app against the wrong CA.
        return self.session.request(
            method, self.base_url + path,
            headers=headers, verify=self.paths.cert_file,
            params=query, timeout=timeout, **content,
        )

    def request(self, method, path, body=None, query=None, files=None, timeout=Ellipsis):
        """Calls `path` (such as '/api/vcs/run') on the local app and answers
        its JSON (or its text, when the answer is not JSON). `files`, as
        requests takes them, makes it a multipart upload with `body` in its
        `payload` field. A status other than 2xx raises LocalInterfaceError
        with the app's answer."""
        timeout = self.timeout if timeout is Ellipsis else timeout
        self._require_cert()
        token = self.token()
        response = self._send(method, path, token, body, query, files, timeout)
        # A key does not rotate: a 403 is the policy's answer, not a stale token.
        if response.status_code == 403 and not self.api_key:
            response = self._send(method, path, self._wait_for_new_token(token), body, query, files, timeout)
        try:
            answer = response.json()
        except ValueError:
            answer = response.text
        if not 200 <= response.status_code < 300:
            message = answer.get('message') if isinstance(answer, dict) else None
            raise LocalInterfaceError(
                '{} {} answered {}: {}'.format(method, path, response.status_code, message or answer),
                status=response.status_code, body=answer,
            )
        return answer

    # -- what the app is ---------------------------------------------------

    def identity(self):
        """The app's /api/host-identity: `product`, `hostSerial`, and on a
        Client its `defaultHost`."""
        if self._identity is None:
            self._identity = self.request('GET', '/api/host-identity')
        return self._identity

    @property
    def product(self):
        """'controller' or 'client'."""
        return self.identity().get('product') or CONTROLLER

    # -- starting and stopping the app ------------------------------------

    def _port_open(self):
        try:
            with socket.create_connection((LOOPBACK_ADDRESS, self.paths.port), timeout=1):
                return True
        except OSError:
            return False

    def is_running(self):
        """Whether the app answers on its port with its certificate and its
        current token. Never waits for a new token, and never raises for a
        missing app."""
        if not self._port_open():
            return False
        try:
            self._require_cert()
            response = self._send('GET', '/api/host-identity', self.token(), None, None, None, 5)
        except (LocalInterfaceError, requests.exceptions.RequestException):
            return False
        return 200 <= response.status_code < 300

    def start_controller(self, wait=True, timeout=START_WAIT_SECONDS, app_path=None):
        """Starts the app if it is not running yet: answers False, doing
        nothing, when it already answers; else launches it and answers True.

        It launches the installed app that owns this interface's userData
        folder (the Controller's, or the Client's), or `app_path`. With `wait`
        it answers once the app's API takes requests, or raises
        START_TIMEOUT after `timeout` seconds. An app that is starting but not
        yet listening is launched again, which only brings its window forward
        (the app runs one instance per userData folder). NOT_LAUNCHABLE: no
        install to start, as for an extra environment's dev checkout."""
        if self.is_running():
            return False
        from .launch import NotLaunchable, launch_app
        try:
            launch_app(self.paths.user_data, app_path=app_path)
        except NotLaunchable as error:
            raise LocalInterfaceError(str(error), body={'error': 'NOT_LAUNCHABLE'}) from error
        self._identity = None
        if wait:
            self._wait_until(self.is_running, timeout, 'START_TIMEOUT',
                             'ScreenPlan did not answer on port {} within {} s of starting'.format(self.paths.port, timeout))
        return True

    def stop_controller(self, wait=True, timeout=STOP_WAIT_SECONDS, reason=None):
        """Quits the app the way its window's Quit does (POST /api/app/quit),
        if it is running: answers False, doing nothing, when it is not, else
        True. With `wait` it answers once the app has let go of its port, or
        raises STOP_TIMEOUT. `reason` goes in the app's log. Only a process on
        this machine can quit it: the app refuses a quit relayed from another
        host (LOCAL_ONLY)."""
        if not self.is_running():
            return False
        body = {'reason': reason} if reason else {}
        self.request('POST', '/api/app/quit', body)
        self._identity = None
        if wait:
            self._wait_until(lambda: not self._port_open(), timeout, 'STOP_TIMEOUT',
                             'ScreenPlan still holds port {} {} s after it was asked to quit'.format(self.paths.port, timeout))
        return True

    @staticmethod
    def _wait_until(condition, timeout, code, message):
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() >= deadline:
                raise LocalInterfaceError(message, body={'error': code})
            time.sleep(POLL_SECONDS)

    # -- triggering scripts ------------------------------------------------

    def run_script(self, name, workspace='Default', inputs=None, devices=None, device=None,
                   log_level='info', duration='0h30m', host_serial=None, version=None, wait=False, wait_timeout=None):
        """Runs the published `workspace`/`name` and answers what the app
        queued: `{scriptId, workspace, name, commit, version, devices, logLevel}`.

        `version` (`'v1.2.3'` or a commit) must be the one the host has
        deployed: VERSION_NOT_FOUND for one it never had. With an API key an
        input the script does not declare is refused (INPUTS_UNKNOWN). With
        `wait` it answers the run's result instead, once the run ends
        (run_result(), its `result` the engine's run-result.json shape), or
        raises RUN_TIMEOUT after `wait_timeout` seconds.

        On a Controller with no `host_serial` it runs here. With
        `host_serial`, or on a Client (which cannot run scripts itself), the
        local app relays it to that host, or to the Client's default host.
        A script that types a secret is refused (`types-secrets`): only the
        MCP tools, which ask the user, can approve one.
        """
        body = {
            'workspace': workspace,
            'name': name,
            'inputs': inputs or {},
            'logLevel': log_level,
            'duration': duration,
        }
        if devices:
            body['devices'] = devices
        if device:
            body['device'] = device
        if version:
            body['version'] = version
        queued = self._on_host('POST', '/api/vcs/run', body, host_serial)
        if not wait:
            return queued
        return self._wait_for_run('/api/vcs/test-run', {'scriptId': queued.get('scriptId')}, host_serial, wait_timeout)

    def run_result(self, script_id, host_serial=None):
        """A published run's state: `status`, `done`, and once it is done
        `result`, the run contract
        (run-result.json: status, returnCode, outputs, startedBy…)."""
        return self._on_host('GET', '/api/vcs/test-run', None, host_serial, query={'scriptId': script_id})

    def call_tool(self, toolkit, tool, inputs=None, workspace='Default', devices=None, device=None,
                  host_serial=None, wait=True, wait_timeout=None):
        """Calls `toolkit`'s `tool` at the version the host has approved,
        as the toolkit's MCP server does, and with `wait` (the default)
        answers once it ends: `{status, done, result…}` with the tool's outputs in
        result['outputs']. Without `wait` it answers what was queued
        (`{scriptId, callId…}`); tool_result() follows it. A tool that types
        a secret runs only for a key granted that secret."""
        body = {'workspace': workspace, 'tool': tool, 'inputs': inputs or {}}
        if devices:
            body['devices'] = devices
        if device:
            body['device'] = device
        queued = self._on_host('POST', '/api/agent-toolkits/{}/call'.format(toolkit), body, host_serial)
        if not wait:
            return queued
        return self._wait_for_run('/api/agent-toolkits/call-state', {'scriptId': queued.get('scriptId')}, host_serial, wait_timeout)

    def tool_result(self, script_id, host_serial=None):
        """A tool call's state, as call_tool(wait=True) answers it."""
        return self._on_host('GET', '/api/agent-toolkits/call-state', None, host_serial, query={'scriptId': script_id})

    def cancel_run(self, script_id, host_serial=None):
        """Cancels a run or tool call this caller started (an API key may
        cancel only its own)."""
        return self._on_host('POST', '/api/vcs/cancel-run', {'scriptId': script_id}, host_serial)

    # -- helpers -----------------------------------------------------------

    def _on_host(self, method, path, body, host_serial, query=None):
        """Calls `path` here on a Controller with no `host_serial`, else
        relays it through /api/remote-request to that host (a Client's
        default host when none is named)."""
        if host_serial is None and self.product == CONTROLLER:
            return self.request(method, path, body, query=query)
        target = host_serial or self.identity().get('defaultHost')
        if not target:
            raise LocalInterfaceError(
                'this ScreenPlan Client has no default host: pass host_serial', body={'error': 'NO_DEFAULT_HOST'}
            )
        if query:
            from urllib.parse import urlencode
            path = '{}?{}'.format(path, urlencode(query))
        relayed = {'hostSerial': target, 'method': method, 'path': path, 'requestType': 'json'}
        if body is not None:
            relayed['payload'] = body
        answer = self.request('POST', '/api/remote-request', relayed)
        return answer.get('data') if isinstance(answer, dict) else answer

    def _wait_for_run(self, path, query, host_serial, wait_timeout):
        if not query.get('scriptId'):
            raise LocalInterfaceError('the app named no run to wait for', body={'error': 'NO_RUN'})
        deadline = None if wait_timeout is None else time.monotonic() + wait_timeout
        while True:
            state = self._on_host('GET', path, None, host_serial, query=query)
            if isinstance(state, dict) and state.get('done'):
                return state
            if deadline is not None and time.monotonic() >= deadline:
                raise LocalInterfaceError(
                    'run {} had not ended after {} s'.format(query['scriptId'], wait_timeout),
                    body={'error': 'RUN_TIMEOUT', 'state': state},
                )
            time.sleep(RUN_POLL_SECONDS)

    def queue_script(self, entry):
        """Puts one queue entry (the shape ScriptScheduler builds: script_name,
        device_bindings, args, parallel…) on this Controller's run queue, as
        Script Scheduler does. Answers its script id, or None when the
        Controller named none."""
        answer = self.request('POST', '/api/updateQueue', {
            'updateActions': [{'updateAction': 'create', 'updateObject': entry}]
        })
        results = answer.get('updateActionResults') if isinstance(answer, dict) else None
        if results and isinstance(results[0], dict):
            return results[0].get('scriptId')
        return None

    # -- live feeds ----------------------------------------------------------

    async def subscribe(self, feed, on_update, on_connection_established=None, **reconnect):
        """Subscribes to the app's live `feed` ('running_scripts' or
        'running_events') over its loopback websocket, and answers a
        SubscriptionHandle at once. `on_update(data)` (a function or a
        coroutine) gets the feed's first state, then every change; a truthy
        answer ends the subscription, and handle.wait() answers it.
        `on_connection_established()` is called once, at the first session.

        It reconnects with backoff (`reconnect_initial_delay`,
        `reconnect_max_delay`) until on_update ends it or handle.close(),
        reading the token afresh each time, and like a request it never
        connects without the app's certificate. Needs the `websockets`
        package (the `subscribe` extra)."""
        from .subscription import subscribe
        return await subscribe(self, feed, on_update, on_connection_established, **reconnect)
