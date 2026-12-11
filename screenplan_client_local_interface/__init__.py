"""Trigger ScreenPlan scripts through the ScreenPlan app on this machine.

Finds the installed app (ScreenPlan Controller, else ScreenPlan Client),
reads its loopback token, port and certificate, and calls its local HTTPS API.
It never talks to the backend or the relay itself: a run on another host goes
through the local app's /api/remote-request, which does the relaying.

    from screenplan_client_local_interface import ClientLocalInterface

    local = ClientLocalInterface()
    local.run_script('Folder/MyScript', workspace='Default', inputs={'query': 'x'})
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

__all__ = [
    'CLIENT',
    'CONTROLLER',
    'ClientLocalInterface',
    'LocalInterfaceError',
    'LocalPaths',
    'find_cert_file',
    'find_local_paths',
]
