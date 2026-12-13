"""Finding and launching the installed app, for ClientLocalInterface.start_controller()."""

import glob
import os
import plistlib
import subprocess
import sys

# What each product is installed as, as build/products.cjs in
# Script-Engine-Controller names it: its macOS bundle id (kept across the
# Controller's rename, so it finds the old ScriptEngineController.app too),
# and its Squirrel folder under %LOCALAPPDATA% with the executables in it,
# newest name first.
INSTALLS = {
    'ScriptEngineController': {
        'product': 'controller',
        'name': 'ScreenPlan Controller',
        'bundle_id': 'com.screenplan.script-engine-controller',
        'squirrel_folder': 'ScriptEngineController',
        'executables': ('ScreenPlan Controller.exe', 'ScriptEngineController.exe'),
    },
    'ScreenPlan Client': {
        'product': 'client',
        'name': 'ScreenPlan Client',
        'bundle_id': 'com.screenplan.client',
        'squirrel_folder': 'ScreenPlanClient',
        'executables': ('ScreenPlan Client.exe',),
    },
}


# Where macOS apps are installed, looked through for one with the bundle id.
# LaunchServices (`open -b`) also knows apps elsewhere; this is only for
# telling which product is installed before either has run.
MAC_APPLICATION_FOLDERS = ('/Applications', '~/Applications')


class NotLaunchable(Exception):
    """No installed app to launch for this userData folder."""


def install_for(user_data):
    """The install that owns `user_data`, or None: an extra environment's
    folder (ScriptEngineController-env-x) belongs to a dev checkout, not to an
    installed app."""
    return INSTALLS.get(os.path.basename(os.path.normpath(user_data)))


def _mac_bundle_id(app):
    try:
        with open(os.path.join(app, 'Contents', 'Info.plist'), 'rb') as handle:
            return plistlib.load(handle).get('CFBundleIdentifier')
    except Exception:  # noqa: BLE001 - any other app's unreadable or malformed plist (expat errors too)
        return None


def find_installed_app(install, env=None, platform=None, app_folders=MAC_APPLICATION_FOLDERS):
    """The installed app of `install` (an INSTALLS entry): its .app on macOS,
    found by bundle id in the Applications folders, its executable on
    Windows. None when it is not installed, or on another platform."""
    env = os.environ if env is None else env
    platform = platform or sys.platform
    if platform == 'darwin':
        for folder in app_folders:
            for app in sorted(glob.glob(os.path.join(os.path.expanduser(folder), '*.app'))):
                if _mac_bundle_id(app) == install['bundle_id']:
                    return app
        return None
    if platform == 'win32':
        return _windows_executable(install, env)
    return None


def _windows_executable(install, env):
    root = os.path.join(env.get('LOCALAPPDATA') or os.path.expanduser('~\\AppData\\Local'), install['squirrel_folder'])
    return next(
        (path for path in (os.path.join(root, name) for name in install['executables']) if os.path.exists(path)),
        None
    )


def _app_env(env):
    """The caller's environment without the SCREENPLAN_ variables a running
    app sets for its children: the app it starts must find its own files,
    not the ones its caller was pointed at."""
    return {key: value for key, value in env.items() if not key.startswith('SCREENPLAN_')}


def launch_app(user_data, app_path=None, env=None, platform=None, popen=None, run=None):
    """Starts the installed app that owns `user_data`, or `app_path` (a .app
    on macOS, an .exe on Windows), detached from this process. Answers the
    command it ran. Raises NotLaunchable when there is nothing to start."""
    env = os.environ if env is None else env
    platform = platform or sys.platform
    popen = popen or subprocess.Popen
    run = run or subprocess.run
    install = install_for(user_data)
    if platform == 'darwin':
        # Through LaunchServices, so the app is its own process (not this
        # one's child) and macOS attributes its Accessibility use to itself.
        if app_path:
            command = ['open', '-a', app_path]
        elif install:
            command = ['open', '-b', install['bundle_id']]
        else:
            raise NotLaunchable(_not_installed(user_data))
        # `open` answers once LaunchServices has the app started, and fails
        # (exit 1) when no app has that bundle id or path.
        result = run(command, env=_app_env(env), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60)
        if result.returncode != 0:
            detail = (result.stderr or b'').decode('utf-8', 'replace').strip()
            if app_path:
                message = 'macOS could not open {}'.format(app_path)
            else:
                message = '{} is not installed on this machine (macOS knows no app with bundle id {})'.format(
                    install['name'], install['bundle_id'])
            raise NotLaunchable(message + (': ' + detail if detail else ''))
        return command
    if platform == 'win32':
        executable = app_path or (install and _windows_executable(install, env))
        if not executable:
            raise NotLaunchable(_not_installed(user_data))
        flags = getattr(subprocess, 'DETACHED_PROCESS', 0x8) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x200)
        popen([executable], env=_app_env(env), creationflags=flags, close_fds=True,
              cwd=os.path.dirname(executable) or None, stdin=subprocess.DEVNULL,
              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return [executable]
    if app_path:
        popen([app_path], env=_app_env(env), start_new_session=True, stdin=subprocess.DEVNULL,
              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return [app_path]
    raise NotLaunchable('ScreenPlan has no {} build: pass app_path'.format(platform))


def _not_installed(user_data):
    install = install_for(user_data)
    if install:
        return '{} is not installed on this machine'.format(install['name'])
    return ('{} belongs to no installed ScreenPlan app (an extra environment runs a dev checkout, '
            'which `npm run env -- up` starts): pass app_path'.format(user_data))
