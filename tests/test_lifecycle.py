"""start_controller(), stop_controller() and is_running() against the fake
app of test_interface, and launch_app()'s command on each platform."""

import os
import socket
import threading

import pytest

from screenplan_client_local_interface import LocalInterfaceError, launch
from screenplan_client_local_interface.interface import CERT_FILES, SERVER_CONFIG_FILE, TOKEN_FILE

from test_interface import FakeApp, app, interface, make_cert, user_data, write_json  # noqa: F401 (fixtures)


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


@pytest.fixture
def stopped(tmp_path, user_data):
    """An installed app that is not running: its files, nothing on its port."""
    key, cert = make_cert(str(tmp_path))
    port = free_port()
    write_json(os.path.join(user_data, TOKEN_FILE), {'server_auth_hash': 'old-token'})
    write_json(os.path.join(user_data, SERVER_CONFIG_FILE), {'port': port})
    os.makedirs(os.path.join(user_data, 'certs'))
    with open(cert) as source, open(os.path.join(user_data, CERT_FILES[0]), 'w') as target:
        target.write(source.read())
    started = []
    yield {'port': port, 'cert': cert, 'key': key, 'started': started}
    for fake in started:
        fake.close()


def test_is_running(app, user_data):
    assert interface(user_data).is_running()


def test_is_not_running_with_nothing_on_the_port(user_data, stopped):
    assert not interface(user_data).is_running()


def test_is_running_is_false_for_a_stale_token(app, user_data):
    write_json(os.path.join(user_data, TOKEN_FILE), {'server_auth_hash': 'stale'})
    assert not interface(user_data).is_running()


def test_start_does_nothing_when_running(app, user_data, monkeypatch):
    monkeypatch.setattr(launch, 'launch_app', lambda *a, **k: pytest.fail('launched a running app'))
    assert interface(user_data).start_controller() is False


def test_start_launches_and_waits_for_the_api(user_data, stopped, monkeypatch):
    calls = []

    def fake_launch(folder, app_path=None):
        calls.append((folder, app_path))

        def come_up():
            # The app mints a new token at start, then serves its API.
            write_json(os.path.join(user_data, TOKEN_FILE), {'server_auth_hash': 'new-token'})
            stopped['started'].append(FakeApp(stopped['cert'], stopped['key'], token='new-token', port=stopped['port']))
        threading.Timer(0.6, come_up).start()

    monkeypatch.setattr(launch, 'launch_app', fake_launch)
    local = interface(user_data)
    assert local.start_controller(timeout=10) is True
    assert calls == [(user_data, None)]
    assert local.is_running()
    assert local.identity()['product'] == 'controller'


def test_start_times_out(user_data, stopped, monkeypatch):
    monkeypatch.setattr(launch, 'launch_app', lambda *a, **k: None)
    with pytest.raises(LocalInterfaceError) as error:
        interface(user_data).start_controller(timeout=1)
    assert error.value.code == 'START_TIMEOUT'


def test_start_without_an_install(user_data, stopped, monkeypatch):
    def not_installed(*a, **k):
        raise launch.NotLaunchable('ScreenPlan is not installed on this machine')
    monkeypatch.setattr(launch, 'launch_app', not_installed)
    with pytest.raises(LocalInterfaceError) as error:
        interface(user_data).start_controller()
    assert error.value.code == 'NOT_LAUNCHABLE'


def test_stop_asks_the_app_to_quit_and_waits_for_the_port(app, user_data):
    def quit(body):
        threading.Timer(0.6, app.close).start()
        return {'quitting': True}
    app.answers['/api/app/quit'] = (202, quit)
    local = interface(user_data)
    assert local.stop_controller(reason='test') is True
    assert ('POST', '/api/app/quit', 'Bearer token-1', {'reason': 'test'}) in app.calls
    assert not local.is_running()


def test_stop_does_nothing_when_not_running(user_data, stopped):
    assert interface(user_data).stop_controller() is False


def test_stop_times_out(app, user_data):
    app.answers['/api/app/quit'] = (202, {'quitting': True})
    with pytest.raises(LocalInterfaceError) as error:
        interface(user_data).stop_controller(timeout=1)
    assert error.value.code == 'STOP_TIMEOUT'


def test_stop_refused(app, user_data):
    app.answers['/api/app/quit'] = (503, {'error': 'NO_QUIT', 'message': 'still starting'})
    with pytest.raises(LocalInterfaceError) as error:
        interface(user_data).stop_controller()
    assert error.value.code == 'NO_QUIT'


# -- launch_app ------------------------------------------------------------

class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        return self

    def wait(self):
        return 0


def test_launch_on_macos_by_bundle_id():
    popen = Recorder()
    env = {'PATH': '/bin', 'SCREENPLAN_DATA_ROOT': '/elsewhere'}
    command = launch.launch_app('/x/ScriptEngineController', env=env, platform='darwin', popen=popen)
    assert command == ['open', '-b', 'com.screenplan.script-engine-controller']
    assert popen.calls[0][1]['env'] == {'PATH': '/bin'}
    assert launch.launch_app('/x/ScreenPlan Client', env={}, platform='darwin', popen=popen) == \
        ['open', '-b', 'com.screenplan.client']
    assert launch.launch_app('/x/ScriptEngineController', app_path='/A/My.app', env={}, platform='darwin',
                             popen=popen) == ['open', '-a', '/A/My.app']


def test_launch_on_windows_finds_the_squirrel_executable(tmp_path):
    folder = tmp_path / 'ScriptEngineController'
    folder.mkdir()
    (folder / 'ScriptEngineController.exe').write_text('')
    popen = Recorder()
    env = {'LOCALAPPDATA': str(tmp_path)}
    assert launch.launch_app('C:/x/ScriptEngineController', env=env, platform='win32', popen=popen) == \
        [str(folder / 'ScriptEngineController.exe')]
    (folder / 'ScreenPlan Controller.exe').write_text('')
    assert launch.launch_app('C:/x/ScriptEngineController', env=env, platform='win32', popen=popen) == \
        [str(folder / 'ScreenPlan Controller.exe')]
    assert popen.calls[-1][1]['creationflags']


def test_launch_refuses_what_it_cannot_start(tmp_path):
    with pytest.raises(launch.NotLaunchable, match='dev checkout'):
        launch.launch_app('/x/ScriptEngineController-env-fmt', env={}, platform='darwin', popen=Recorder())
    with pytest.raises(launch.NotLaunchable, match='not installed'):
        launch.launch_app('C:/x/ScriptEngineController', env={'LOCALAPPDATA': str(tmp_path)}, platform='win32',
                          popen=Recorder())
    with pytest.raises(launch.NotLaunchable):
        launch.launch_app('/x/ScriptEngineController', env={}, platform='linux', popen=Recorder())
