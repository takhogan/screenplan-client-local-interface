"""start_controller(), stop_controller() and is_running() against the fake
app of test_interface, and launch_app()'s command on each platform."""

import os
import plistlib
import socket
import subprocess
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
        raise launch.NotLaunchable('ScreenPlan Controller is not installed on this machine')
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


class Runner:
    """subprocess.run for `open`: answers `returncode`, with `stderr`."""

    def __init__(self, returncode=0, stderr=b''):
        self.calls = []
        self.returncode = returncode
        self.stderr = stderr

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, self.returncode, stderr=self.stderr)


def test_launch_on_macos_by_bundle_id():
    run = Runner()
    env = {'PATH': '/bin', 'SCREENPLAN_DATA_ROOT': '/elsewhere'}
    command = launch.launch_app('/x/ScriptEngineController', env=env, platform='darwin', run=run)
    assert command == ['open', '-b', 'com.screenplan.script-engine-controller']
    assert run.calls[0][1]['env'] == {'PATH': '/bin'}
    assert launch.launch_app('/x/ScreenPlan Client', env={}, platform='darwin', run=run) == \
        ['open', '-b', 'com.screenplan.client']
    assert launch.launch_app('/x/ScriptEngineController', app_path='/A/My.app', env={}, platform='darwin',
                             run=run) == ['open', '-a', '/A/My.app']


def test_launch_on_macos_says_when_the_app_is_not_installed():
    run = Runner(1, b'LSCopyApplicationURLsForBundleIdentifier() failed')
    with pytest.raises(launch.NotLaunchable) as error:
        launch.launch_app('/x/ScriptEngineController', env={}, platform='darwin', run=run)
    assert 'ScreenPlan Controller is not installed' in str(error.value)
    assert 'com.screenplan.script-engine-controller' in str(error.value)
    with pytest.raises(launch.NotLaunchable, match='ScreenPlan Client is not installed'):
        launch.launch_app('/x/ScreenPlan Client', env={}, platform='darwin', run=run)
    with pytest.raises(launch.NotLaunchable, match='could not open /A/Gone.app'):
        launch.launch_app('/x/ScriptEngineController', app_path='/A/Gone.app', env={}, platform='darwin', run=run)


def test_start_says_at_once_when_the_app_is_not_installed(user_data, stopped, monkeypatch):
    monkeypatch.setattr(launch.sys, 'platform', 'darwin')
    monkeypatch.setattr(launch.subprocess, 'run', Runner(1, b'no such app'))
    with pytest.raises(LocalInterfaceError) as error:
        interface(user_data).start_controller(timeout=30)
    assert error.value.code == 'NOT_LAUNCHABLE'
    assert 'ScreenPlan Controller is not installed' in str(error.value)


def make_mac_app(folder, name, bundle_id):
    contents = os.path.join(folder, name + '.app', 'Contents')
    os.makedirs(contents)
    with open(os.path.join(contents, 'Info.plist'), 'wb') as handle:
        plistlib.dump({'CFBundleIdentifier': bundle_id}, handle)
    return os.path.join(folder, name + '.app')


def test_find_installed_app_on_macos_by_bundle_id(tmp_path):
    folders = (str(tmp_path / 'Applications'), str(tmp_path / 'home'))
    controller = launch.INSTALLS['ScriptEngineController']
    client = launch.INSTALLS['ScreenPlan Client']
    make_mac_app(folders[0], 'Other', 'com.example.other')
    broken = os.path.join(folders[0], 'Broken.app', 'Contents')
    os.makedirs(broken)
    with open(os.path.join(broken, 'Info.plist'), 'w') as handle:
        handle.write('<?xml version="1.0"?><plist><dict>\x01</dict></plist>')  # another app's malformed plist
    assert launch.find_installed_app(controller, platform='darwin', app_folders=folders) is None
    old = make_mac_app(folders[0], 'ScriptEngineController', controller['bundle_id'])  # the old name
    assert launch.find_installed_app(controller, platform='darwin', app_folders=folders) == old
    new = make_mac_app(folders[1], 'ScreenPlan Client', client['bundle_id'])
    assert launch.find_installed_app(client, platform='darwin', app_folders=folders) == new


def test_without_tokens_it_picks_the_installed_product(tmp_path, monkeypatch):
    from screenplan_client_local_interface import find_local_paths
    monkeypatch.setattr('screenplan_client_local_interface.interface.default_app_data_folder', lambda: str(tmp_path))
    installed = set()
    monkeypatch.setattr(launch, 'find_installed_app', lambda install, env=None: install['product'] in installed)
    assert find_local_paths(env={}).user_data == str(tmp_path / 'ScriptEngineController')  # neither
    installed.add('client')
    assert find_local_paths(env={}).user_data == str(tmp_path / 'ScreenPlan Client')
    installed.add('controller')
    assert find_local_paths(env={}).user_data == str(tmp_path / 'ScriptEngineController')  # both
    write_json(str(tmp_path / 'ScreenPlan Client' / TOKEN_FILE), {'server_auth_hash': 't'})
    assert find_local_paths(env={}).user_data == str(tmp_path / 'ScreenPlan Client')  # a token wins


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
    with pytest.raises(launch.NotLaunchable, match='ScreenPlan Controller is not installed'):
        launch.launch_app('C:/x/ScriptEngineController', env={'LOCALAPPDATA': str(tmp_path)}, platform='win32',
                          popen=Recorder())
    with pytest.raises(launch.NotLaunchable):
        launch.launch_app('/x/ScriptEngineController', env={}, platform='linux', popen=Recorder())
