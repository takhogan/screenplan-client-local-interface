# screenplan-client-local-interface

Trigger ScreenPlan scripts through the ScreenPlan app on this machine. It finds
the installed app (ScreenPlan Controller, else ScreenPlan Client), reads its
loopback token, port and certificate, and calls its local HTTPS API. It never
talks to the backend or the relay itself: a run on another host goes through
the local app's `/api/remote-request`, which does the relaying.

ScriptScheduler and ScriptEngine send every request to their controller
through it.

```python
from screenplan_client_local_interface import ClientLocalInterface

local = ClientLocalInterface()

# Run a published script: here on a Controller, or on the Client's default host.
local.run_script('Folder/MyScript', workspace='Default', inputs={'query': 'x'},
                 devices={'desktop0': 'host'})

# The same on another of the user's hosts, relayed by the local app.
local.run_script('Folder/MyScript', host_serial='01')

# Put a queue entry on this Controller's run queue, as Script Scheduler does.
script_id = local.queue_script({'script_name': 'MyScript', 'args': [], 'parallel': False})

# Any other route of the local API.
local.request('GET', '/api/get_running_events')
```

## How it finds the app

1. Arguments: `ClientLocalInterface(user_data=..., token_file=..., server_config_file=..., data_root=..., port=...)`.
2. The variables the app sets for the processes it starts:
   `SCREENPLAN_AUTH_HASH_PATH`, `SCREENPLAN_SERVER_CONFIG_PATH`,
   `SCREENPLAN_DATA_ROOT`, `SCREENPLAN_USER_DATA_PATH`. A scheduler or engine
   started by an extra environment's controller so finds that controller.
3. The Controller's userData folder (`ScriptEngineController`), then the
   Client's (`ScreenPlan Client`), whichever holds a token
   (`assets/server_auth_hash.json`).

The port is `port` in `assets/server_config.json`, else 3849. The data root is
`dataRoot` there, else userData; its `certs/` holds the certificate the
connection is checked against (the Controller's CA, or the Client's
self-signed loopback certificate). Without one it sends nothing
(`NO_CERTIFICATE`): every account on the machine can listen on 127.0.0.1, and
one that took the app's port while the app was down would otherwise be handed
the token.

## Behaviour

- **Token**: read from disk on every request, since the app mints a new one at
  every start. A 403 waits up to 30 s for a new token and retries once.
- **Address**: requests go to 127.0.0.1, with the certificate checked against
  `localhost`. Asking for `localhost` costs a 2 s connect timeout on Windows,
  which tries `::1` first while the app listens on IPv4 only.
- **Errors**: a status other than 2xx raises `LocalInterfaceError` with
  `status`, `body` and the typed `code` the app named. Connection errors are
  requests' own exceptions.
- **Secrets**: `run_script` cannot approve a script that types a secret from the
  user's secret store. The app refuses such a run (`types-secrets`); only the
  MCP tools, which ask the user, approve one.

## Tests

```bash
pip install -e '.[test]'
pytest tests
```

The tests run against a fake app on 127.0.0.1 with a certificate for
`localhost` only (they need `openssl`).
