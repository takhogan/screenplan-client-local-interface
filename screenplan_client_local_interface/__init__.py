"""Trigger ScreenPlan scripts through the ScreenPlan app on this machine.

Finds the installed app (ScreenPlan Controller, else ScreenPlan Client),
reads its loopback token, port and certificate, and calls its local HTTPS API.
It never talks to the backend or the relay itself: a run on another host goes
through the local app's /api/remote-request, which does the relaying.

    from screenplan_client_local_interface import ClientLocalInterface

    local = ClientLocalInterface()
    local.run_script('Folder/MyScript', workspace='Default', inputs={'query': 'x'})

An application of the user's calls with an API key (made in the app's API
keys page, or by the create_api_key MCP tool), which reaches only what it names:

    local = ClientLocalInterface(api_key=os.environ['SCREENPLAN_API_KEY'])
    result = local.call_tool('invoices', 'sync_month', inputs={'month': "'2026-12'"})
    result['result']['outputs']

start_controller() starts the app if it is not running yet, and
stop_controller() quits it.

Live feeds (running_scripts, running_events) need the `subscribe` extra:
await local.subscribe('running_scripts', on_update) answers a
SubscriptionHandle.
"""

from .interface import (
    CLIENT,
    CONTROLLER,
    ClientLocalInterface,
    LocalInterfaceError,
    LocalPaths,
    find_cert_file,
    find_local_paths,
)
from .subscription import SubscriptionHandle

__all__ = [
    'CLIENT',
    'CONTROLLER',
    'ClientLocalInterface',
    'LocalInterfaceError',
    'LocalPaths',
    'SubscriptionHandle',
    'find_cert_file',
    'find_local_paths',
]
