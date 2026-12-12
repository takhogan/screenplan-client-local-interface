"""Subscriptions to the local app's live feeds, over its loopback websocket.

The app serves /subscribe/<feed> (running_scripts, running_events) on the same
port as its HTTP API. It answers a { type: 'session', sessionId, initialData }
message, then { type: 'update', sessionId, data } on every change; every
message with a sessionId is acked, and a new connection names the old session
({ type: 'reconnect', sessionId }) to pick up where it left off.

Needs the `websockets` package: pip install screenplan-client-local-interface[subscribe].
"""

import asyncio
import json
import logging
import ssl
from typing import Any, Awaitable, Callable, Optional, Union

from .interface import CERT_HOSTNAME, LOOPBACK_ADDRESS, LocalInterfaceError

logger = logging.getLogger(__name__)

OnUpdate = Callable[[Any], Union[Any, Awaitable[Any]]]

RECONNECT_INITIAL_DELAY_SECONDS = 1.0
RECONNECT_MAX_DELAY_SECONDS = 30.0


def _websockets():
    try:
        import websockets
        from websockets.exceptions import ConnectionClosed
    except ImportError as e:
        raise LocalInterfaceError(
            'subscriptions need the websockets package: '
            'pip install "screenplan-client-local-interface[subscribe]"'
        ) from e
    return websockets, ConnectionClosed


class SubscriptionHandle:
    """A running subscription: wait() for its result, close() to stop it."""

    def __init__(self, stop_event: asyncio.Event, task: asyncio.Task, result_future: asyncio.Future):
        self._stop_event = stop_event
        self._task = task
        self._result_future = result_future

    async def wait(self) -> Any:
        """Waits until on_update ends the subscription, and answers what it returned."""
        return await self._result_future

    async def close(self):
        """Stops reconnecting, closes the websocket and waits for it to end."""
        if not self._stop_event.is_set():
            self._stop_event.set()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        if not self._result_future.done():
            self._result_future.set_result(None)


async def subscribe(local, feed: str, on_update: OnUpdate,
                    on_connection_established: Optional[Callable[[], None]] = None,
                    reconnect_initial_delay: float = RECONNECT_INITIAL_DELAY_SECONDS,
                    reconnect_max_delay: float = RECONNECT_MAX_DELAY_SECONDS) -> SubscriptionHandle:
    """See ClientLocalInterface.subscribe."""
    websockets, connection_closed = _websockets()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    result_future = loop.create_future()
    task = loop.create_task(_run(
        local, websockets, connection_closed, feed, on_update, stop_event, result_future,
        on_connection_established, reconnect_initial_delay, reconnect_max_delay,
    ))
    return SubscriptionHandle(stop_event, task, result_future)


async def _run(local, websockets, connection_closed, feed, on_update, stop_event, result_future,
               on_connection_established, delay, max_delay):
    url = 'wss://{}:{}/subscribe/{}'.format(LOOPBACK_ADDRESS, local.paths.port, feed)
    session_id = None
    connected = {'called': False}
    initial_delay = delay

    while not stop_event.is_set() and not result_future.done():
        ws = None
        try:
            # Checked at every attempt, as a request is: no certificate, no
            # token sent (any account can listen on 127.0.0.1), and the token
            # read afresh, so a rotation is picked up on reconnect.
            local._require_cert()
            token = local.token()
            ssl_context = ssl.create_default_context(cafile=local.paths.cert_file)
            logger.info('subscription: connecting to %s', url)
            ws = await websockets.connect(
                url,
                additional_headers=[('Authorization', 'Bearer {}'.format(token))],
                ssl=ssl_context,
                server_hostname=CERT_HOSTNAME,
            )
            if session_id is not None:
                await ws.send(json.dumps({'type': 'reconnect', 'sessionId': session_id}))
                logger.info('subscription: sent reconnect for session %s', session_id)
            delay = initial_delay

            while not stop_event.is_set() and not result_future.done():
                should_break, session_id = await _on_message(
                    ws, connection_closed, stop_event, result_future, on_update, session_id,
                    on_connection_established, connected,
                )
                if should_break:
                    break
        except Exception as e:
            if not stop_event.is_set() and not result_future.done():
                logger.warning('subscription: connection error: %s', e)
        finally:
            if ws is not None:
                try:
                    await ws.close()
                except Exception:
                    pass

        if stop_event.is_set() or result_future.done():
            break
        logger.info('subscription: reconnecting in %.1f seconds', delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, max_delay)

    if not result_future.done():
        result_future.set_result(None)


async def _on_message(ws, connection_closed, stop_event, result_future, on_update, session_id,
                      on_connection_established, connected):
    """Handles one message. Answers (whether to reconnect or stop, the session id)."""
    try:
        raw = await ws.recv()
    except connection_closed as e:
        code = getattr(getattr(e, 'rcvd', None), 'code', None) or getattr(e, 'code', None)
        logger.warning('subscription: connection closed (%s)', e)
        # 1008: the app refused the session id (expired); start a new session.
        if code == 1008:
            session_id = None
        return True, session_id

    if raw is None:
        return True, session_id
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning('subscription: not JSON: %r', raw)
        return False, session_id

    msg_type = msg.get('type')
    msg_session_id = msg.get('sessionId')
    should_stop, result_value = False, None

    if msg_type == 'session':
        if on_connection_established is not None and not connected['called']:
            connected['called'] = True
            on_connection_established()
        if msg_session_id:
            session_id = msg_session_id
        if 'initialData' in msg:
            should_stop, result_value = await _call_on_update(on_update, msg['initialData'])
    elif msg_type == 'update':
        should_stop, result_value = await _call_on_update(on_update, msg.get('data'))
    else:
        logger.debug('subscription: unknown message type %r', msg_type)

    if msg_session_id:
        try:
            await ws.send(json.dumps({'type': 'ack', 'sessionId': msg_session_id}))
        except Exception as e:
            # The next recv fails too, and that reconnects.
            logger.warning('subscription: could not ack: %s', e)

    if should_stop and not result_future.done():
        result_future.set_result(result_value)
        stop_event.set()
        return True, session_id
    return False, session_id


async def _call_on_update(on_update, data):
    try:
        answer = on_update(data)
        if asyncio.iscoroutine(answer) or isinstance(answer, Awaitable):
            answer = await answer
    except Exception as e:
        logger.exception('subscription: on_update failed: %s', e)
        return False, None
    return (True, answer) if answer else (False, None)
