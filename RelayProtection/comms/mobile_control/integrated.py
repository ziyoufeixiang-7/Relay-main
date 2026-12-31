"""Mobile control in SysEngine's main loop; no upstream socket or port routing."""
import asyncio
import contextlib
import ipaddress
import json
import logging
import math
import os
import tempfile
import uuid
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from .service import Gateway, TEST_CLIENT_PING_INTERVAL, TEST_CLIENT_PING_TIMEOUT
from .test_device_config import load, device_serial, public_config

LOG = logging.getLogger(__name__)
LOCAL_LOCALES = ('zh-CN', 'en-US', 'fr-FR')
LOCALE_ENDPOINTS = {'/local-locale': 'locale.json', '/local-locale/test': 'test-locale.json'}


def valid_transformer(data):
    if isinstance(data, dict) and 'channels' in data:
        data = data.copy()
        channels = data.pop('channels')
        if not isinstance(channels, dict) or set(channels) != {'pt', 'ct'}:
            return False
        pt, ct = channels['pt'], channels['ct']
        if not isinstance(pt, list) or not isinstance(ct, list) or (len(pt), len(ct)) not in ((4, 3), (6, 6)):
            return False
        if pt[0] != [data.get('pt1'), data.get('pt2')] or ct[0] != [data.get('ct1'), data.get('ct2')]:
            return False
        if not all(isinstance(pair, list) and len(pair) == 2 and
                   all(type(n) in (int, float) and 1e-6 <= n <= 1e9 for n in pair) for pair in pt + ct):
            return False
    return (isinstance(data, dict) and set(data) == {'primary', 'revision', 'ct1', 'ct2', 'pt1', 'pt2'}
            and type(data['primary']) is bool and type(data['revision']) is int
            and 0 <= data['revision'] < 2**53 - 1
            and all(type(data[k]) in (int, float) and 1e-6 <= data[k] <= 1e9 and math.isfinite(data[k])
                    for k in ('ct1', 'ct2', 'pt1', 'pt2')))


def load_transformer(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if valid_transformer(data):
            return data
    except FileNotFoundError:
        return dict(primary=False, revision=0, ct1=1, ct2=1, pt1=1, pt2=1)
    except (ValueError, OSError):
        pass
    LOG.error('Invalid transformer configuration: %s', path)
    return None


def save_local_locale(path, locale):
    save_preference(path, locale)


def save_preference(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if os.name != 'nt':
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def read_local_locale(path):
    try:
        locale = json.loads(path.read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError):
        return None
    return locale if locale in LOCAL_LOCALES else None


class _EngineEndpoint:
    def __init__(self, gateway):
        self.gateway = gateway

    async def close(self):
        # A stale engine feed is a real fault, never manufacture an idle state.
        self.gateway.upstream = None
        if self.gateway.dispatcher:
            await self.gateway.dispatcher.HandleCommand({'cmd': 'stop'})


class IntegratedGateway(Gateway):
    PORT = 8080

    def __init__(self, *, require_enrollment=None, host='0.0.0.0', port=PORT):
        super().__init__(upstream=None, ui_mirror=True, independent_remote=True,
                         origins=[])
        self.host, self.port = host, port
        self.dispatcher = None
        self.events = asyncio.Queue(maxsize=4096)
        enrolled_test = bool(os.environ.get('RELAY_TEST_DEVICE_CONFIG'))
        if require_enrollment is None:
            require_enrollment = enrolled_test
        self.config = load() if require_enrollment else None
        if require_enrollment and (not self.config or
                self.config['device_serial'].lower() != device_serial()):
            raise RuntimeError('Integrated mobile backend requires an enrolled test device')
        self.frontend_path = os.environ.get('RELAY_FRONTEND_PATH',
                                            str(Path.cwd() / 'index.html'))
        self.locale_directory = Path(os.environ.get('RELAY_LOCALE_DIRECTORY', '/var/lib/relay/preferences'))
        self.locale_lock = asyncio.Lock()
        self.transformer_path = Path(os.environ.get(
            'RELAY_TRANSFORMER_FILE', self.locale_directory / 'transformer.json'))
        self.transformer = load_transformer(self.transformer_path)

    def engine_idle(self):
        terminal = getattr(self.dispatcher, '_stopEvent', None)
        calibration = getattr(self.dispatcher, 'autoCal', None)
        return (terminal is None or terminal.is_set()) and not getattr(self.dispatcher, 'running', False) and not (calibration and calibration.is_running())

    def idle(self):
        return self.engine_idle() and super().idle()

    async def handle(self, client, data):
        if (isinstance(data, dict) and data.get('gateway') is True
                and data.get('action') == 'transformer_set'):
            async with self.lock:
                settings = data.get('transformer')
                if (client.blocked or client.closing or not self.state(client)['canStart']
                        or not self.transformer or not valid_transformer(settings)
                        or ('channels' in self.transformer and 'channels' not in settings)
                        or settings['revision'] != self.transformer['revision']
                        or (client.role == 'remote' and (not client.lease or data.get('lease') != client.lease))):
                    await self.reject(client, 'transformer_conflict')
                    return
                updated = dict(settings, revision=settings['revision'] + 1)
                try:
                    await asyncio.to_thread(save_preference, self.transformer_path, updated)
                except OSError:
                    LOG.exception('Cannot persist CT/PT settings')
                    await self.reject(client, 'transformer_write_failed')
                    return
                self.transformer = updated
                await self.states(force=True)
            return
        # Existing on-device pages send raw commands. Use the SAME lease, stop
        # and idle checks as new clients. Never unwrap remote raw commands.
        if (client.role == 'local' and isinstance(data, dict) and 'gateway' not in data
                and data.get('cmd') in ('start', 'stop', 'update_static', 'next_node', 'autoCal', 'sysConfig', 'gpio20_ack')):
            data = {'gateway': True, 'action': 'command', 'requestId': uuid.uuid4().hex, 'command': data}
        await super().handle(client, data)

    async def begin_stop(self, reason, *, release=True):
        calibration = getattr(self.dispatcher, 'autoCal', None)
        if calibration and calibration.is_running() and not getattr(self.dispatcher, 'running', False):
            # Calibration does not emit a trial's terminal event. In particular
            # the amplifier is OFF while connecting to the meter and between points.
            await self.dispatcher.HandleCommand({'cmd': 'stop'})
            if release:
                await self.revoke()
            await self.states(force=True)
            return
        # A Wi-Fi change may disconnect an already idle owner. Existing terminal
        # acknowledgement is sufficient; never manufacture a hardware stop event.
        busy = self.network_busy
        confirmed_idle = busy and self.engine_idle() and self.active is False and self.fresh() and not self.pending_start
        if confirmed_idle:
            self.network_busy = False
        try:
            await super().begin_stop(reason, release=release)
        finally:
            if confirmed_idle:
                self.network_busy = busy
                await self.states(force=True)

    def state(self, client):
        return {**super().state(client), 'simulation': False,
                'integratedBackend': True, 'transformer': self.transformer,
                'transformerChannels': True,
                **({'deviceConfig': public_config(self.config)} if self.config else {})}

    async def send_upstream(self, data):
        if self.dispatcher and data.get('cmd') == 'autoCal' and data.get('action') == 'stop':
            # Local stop must still disable output if the telemetry feed failed.
            return await self.dispatcher.HandleCommand(data)
        if not self.upstream or not self.dispatcher:
            raise ConnectionError('engine unavailable')
        if data.get('cmd') == 'start':
            terminal = getattr(self.dispatcher, '_stopEvent', None)
            if terminal is not None and not terminal.is_set():
                raise RuntimeError('Previous hardware terminal acknowledgement pending')
        # This stays on the main event loop. Hardware timing stays in EngineBridge.
        writes_network = data.get('cmd') == 'sysConfig' and data.get('action') in {'wifiConnect', 'wifiConnectSaved', 'wifiForget'}
        if writes_network:
            self.network_busy = True
        try:
            result = await asyncio.wait_for(self.dispatcher.HandleCommand(data), self.send_timeout)
        except BaseException:
            if writes_network:
                self.network_busy = False
            raise
        if writes_network:
            async def finished():
                try:
                    if isinstance(result, asyncio.Future):
                        await result
                except Exception:
                    await self.SendToClient({'type': 'error', 'code': 'system_config_failed', 'msg': 'System configuration failed'})
                finally:
                    self.network_busy = False
                    await self.states(force=True)
            self.network_task = asyncio.create_task(finished())
            await self.states(force=True)

    async def SendToClient(self, data):
        # EngineCtrl emits callbacks as tasks. Queue them before taking the control
        # lock so callbacks cannot deadlock the command that produced them.
        try:
            self.events.put_nowait(data)
        except asyncio.QueueFull:
            self.upstream = None
            self.phase, self.reason = 'fault', 'engine_event_overflow'
            if self.dispatcher:
                await self.dispatcher.HandleCommand({'cmd': 'stop'})
            raise RuntimeError('Engine event queue overflow; control disabled')

    async def _events(self):
        while True:
            data = await self.events.get()
            try:
                await self.receive_upstream(data)
            finally:
                self.events.task_done()

    async def _commands(self, ws):
        if ws.request.path in {'/local-system', '/local-system/test'}:
            await self._local_system(ws)
            return
        if ws.request.path in LOCALE_ENDPOINTS:
            await self._local_locale(ws)
            return
        if ws.request.path not in {'/', '/remote'}:
            await ws.close(code=1008, reason='Unknown endpoint')
            return
        await self.handler(ws)

    async def _local_system(self, ws):
        port = ws.local_address[1]
        if not ipaddress.ip_address(ws.remote_address[0]).is_loopback or ws.request.headers.get('Origin') not in {
                None, 'null', 'file://', f'http://127.0.0.1:{port}', f'http://localhost:{port}', f'http://[::1]:{port}'}:
            await ws.close(code=1008, reason='Local service only')
            return
        try:
            async with asyncio.timeout(3):
                raw = await ws.recv()
            request = json.loads(raw) if len(raw) <= 16384 else None
            if not isinstance(request, dict) or request.get('action') not in ('read', 'save'):
                raise ValueError('Invalid system preference request')
            path = self.locale_directory / ('test-system.json' if ws.request.path.endswith('/test') else 'system.json')
            async with self.locale_lock:
                if request['action'] == 'save':
                    value = request.get('system')
                    if not isinstance(value, dict):
                        raise ValueError('Invalid system preferences')
                    json.dumps(value, allow_nan=False)
                    await asyncio.to_thread(save_local_locale, path, value)
                else:
                    try:
                        value = json.loads(await asyncio.to_thread(path.read_text, encoding='utf-8'))
                    except FileNotFoundError:
                        value = None
            await ws.send(json.dumps({'system': value}))
        except (OSError, ValueError, TimeoutError):
            with contextlib.suppress(ConnectionClosed):
                await ws.send('{"error":"system_unavailable"}')

    async def _local_locale(self, ws):
        origin = ws.request.headers.get('Origin')
        port = ws.local_address[1]
        allowed_origins = {None, 'null', 'file://', f'http://127.0.0.1:{port}',
                           f'http://localhost:{port}', f'http://[::1]:{port}'}
        if not ipaddress.ip_address(ws.remote_address[0]).is_loopback or origin not in allowed_origins:
            await ws.close(code=1008, reason='Local service only')
            return
        try:
            async with asyncio.timeout(3):
                raw = await ws.recv()
            request = json.loads(raw) if len(raw) <= 256 else None
            if not isinstance(request, dict):
                raise ValueError('Invalid locale request')
            action = request.get('action')
            choice = request.get('locale')
            if not ((action == 'read' and choice is None) or
                    (action in ('read', 'save') and choice in LOCAL_LOCALES)):
                raise ValueError('Invalid locale request')
            path = self.locale_directory / LOCALE_ENDPOINTS[ws.request.path]
            async with self.locale_lock:
                locale = await asyncio.to_thread(read_local_locale, path) if action == 'read' else None
                if locale is None and choice is not None:
                    await asyncio.to_thread(save_local_locale, path, choice)
                    locale = choice
            await ws.send(json.dumps({'locale': locale}))
        except (TimeoutError, ConnectionClosed):
            return
        except (OSError, ValueError) as exc:
            if isinstance(exc, OSError):
                LOG.warning('Local language preference storage failed: %s', exc)
            with contextlib.suppress(ConnectionClosed):
                await ws.send('{"error":"locale_unavailable"}')

    async def handler(self, ws):
        local = (ipaddress.ip_address(ws.remote_address[0]).is_loopback and
                 ws.request.path != '/remote')
        try:
            await super().handler(ws)
        finally:
            # The original single-client backend stopped on local disconnection.
            # Preserve that protection, while observer phones never stop a trial.
            if local:
                async with self.lock:
                    if (not self.owner and not self.closing and
                            not any(c.role == 'local' for c in self.clients.values()) and
                            (not self.engine_idle() or self.active is True or self.pending_start)):
                        await self.begin_stop('local_disconnected')

    @contextlib.asynccontextmanager
    async def StartServer(self):
        if not self.dispatcher:
            raise RuntimeError('Engine dispatcher is required')
        self.upstream = _EngineEndpoint(self)
        self.tasks = [asyncio.create_task(self._events()),
                      asyncio.create_task(self.watchdog()),
                      asyncio.create_task(self.address_loop()),
                      asyncio.create_task(self.hardware_loop())]
        if os.environ.get('RELAY_MIRROR_NETWORK') == '1':
            self.tasks.append(asyncio.create_task(self.network_loop()))
        try:
            async with serve(self._commands, self.host, self.port,
                             process_request=self.http_request,
                             compression=None, max_size=8 * 1024 * 1024,
                             ping_interval=TEST_CLIENT_PING_INTERVAL,
                             ping_timeout=TEST_CLIENT_PING_TIMEOUT) as server:
                yield server
        finally:
            await self.shutdown()
