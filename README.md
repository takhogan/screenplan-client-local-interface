# screenplan-client-local-interface

Trigger ScreenPlan scripts through the ScreenPlan app on this machine. It finds
the installed app (ScreenPlan Controller, else ScreenPlan Client), reads its
loopback token, port and certificate, and calls its local HTTPS API. It never
talks to the backend or the relay itself: a run on another host goes through
the local app's `/api/remote-request`, which does the relaying.

ScriptScheduler and ScriptEngine send every request to their controller
through it, and ScriptScheduler follows the `running_scripts` feed through it.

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

### As an application, with an API key

The app's own token is for its own helpers. An application of yours calls
with an API key, made in the app's API keys page or by the `create_api_key`
MCP tool (which asks you first). A key reaches only the toolkit tools and
published scripts it names, works only on the machine it was made on (it is
sent with the app's presence token, which the interface reads from the
app's userData folder), and expires unless made not to.

```python
local = ClientLocalInterface(api_key=os.environ['SCREENPLAN_API_KEY'])

# A toolkit tool, at the version the host approved; waits for its outputs.
answer = local.call_tool('invoices', 'sync_month', inputs={'month': "'2026-12'"})
answer['result']['outputs']

# A published script, pinned to the version deployed; with wait=True, its run-result.
run = local.run_script('MonthlyReport', version='v1.4.0', inputs={'month': "'2026-12'"}, wait=True)
run['result']['status'], run['result']['outputs']
```

Typed refusals arrive as `LocalInterfaceError.code`: `NEEDS_APPROVAL` (an
action the account's policy asks for, not granted to the key), `NOT_ALLOWED`,
`KEY_EXPIRED`, `KEY_REVOKED`, `PRESENCE_REQUIRED`, `RATE_LIMITED`,
`INPUTS_UNKNOWN` (an input the script does not have) and `VERSION_NOT_FOUND`.
`$SCREENPLAN_API_KEY` is used when `api_key` is not given.

### Starting and stopping the app

```python
local.start_controller()   # starts it if it is not running yet; False when it already was
local.stop_controller()    # quits it if it is running; False when it was not
local.is_running()         # whether it answers on its port, with its certificate and token
```

`start_controller()` needs nothing from the app: when nothing answers on its
port it launches the installed app that owns the userData folder it found
(the Controller's, else the Client's) through the OS (`open -b` with the
bundle id on macOS, so it is its own process; the Squirrel executable under
`%LOCALAPPDATA%` on Windows), or `app_path`. It then waits, up to `timeout`
(120 s), until the app's API takes requests (`START_TIMEOUT` past that).

It raises `NOT_LAUNCHABLE` at once when there is nothing to start: the app is
not installed (`ScreenPlan Controller is not installed on this machine`, from
macOS's `open` or a missing executable on Windows), or the folder is an extra
environment's, which belongs to a dev checkout that `npm run env -- up`
starts (pass `app_path` there).

The names: the Controller's userData folder, bundle id and Squirrel folder
kept its old name, ScriptEngineController, so an install of either name
(`ScriptEngineController.app` or `ScreenPlan Controller.app`, and either
`.exe`) is found. Before any app has run there is no token to choose a folder
by, so the one whose app is installed is used (`/Applications` and
`~/Applications` by bundle id on macOS, the Squirrel folder on Windows), the
Controller's when both or neither are.

`stop_controller()` asks the app to quit the way its window's Quit does
(`POST /api/app/quit`) and waits, up to `timeout` (30 s), for it to let go of
its port (`STOP_TIMEOUT`). Only a process on this machine can quit it: the app
refuses a quit relayed from another host (`LOCAL_ONLY`), since nothing could
start it again from there. A Controller from before this route answers 404.

### Live feeds

The app's `running_scripts` and `running_events` feeds come over its loopback
websocket. They need the `subscribe` extra
(`pip install "screenplan-client-local-interface[subscribe]"`, which brings
`websockets`).

```python
async def follow():
    def on_update(data):           # the feed's first state, then every change
        if not data['list']:
            return 'idle'          # a truthy answer ends the subscription

    handle = await local.subscribe('running_scripts', on_update)
    try:
        return await handle.wait()  # 'idle'
    finally:
        await handle.close()
```

It reconnects with backoff until `on_update` ends it or `handle.close()`,
resuming the app's session, and reads the token afresh at every connection.
Like a request, it never connects without the app's certificate.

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
- **Feeds**: a refused handshake (a wrong or rotated token) only reconnects,
  with the token read again; a feed never raises for a refused connection.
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
