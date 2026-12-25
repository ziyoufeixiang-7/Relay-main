"""No serial, GPIO, FPGA or real network services are imported by these tests."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from comms.mobile_control.integrated import IntegratedGateway, _EngineEndpoint
from comms.mobile_control.service import Client
from test_gateway import Socket
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedError


class IntegratedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.gateway = IntegratedGateway(require_enrollment=False,
                                         host='127.0.0.1', port=0)
        self.gateway.dispatcher = type('Engine', (), {})()
        self.gateway.dispatcher.HandleCommand = AsyncMock()
        self.gateway.upstream = _EngineEndpoint(self.gateway)
        self.gateway.phase = 'local'
        self.gateway.active = False
        self.gateway.last_load = time.monotonic()
        self.local = Client(Socket(), 'local')
        self.phone = Client(Socket(), 'remote')
        self.gateway.clients = {c.id: c for c in (self.local, self.phone)}

    async def action(self, client, action, **fields):
        await self.gateway.handle(client, {'gateway': True, 'action': action, **fields})

    async def test_transformer_shared_without_dispatch(self):
        with TemporaryDirectory() as tmp, patch.dict('os.environ', RELAY_TRANSFORMER_FILE=str(Path(tmp) / 'ratio.json')):
            self.setUp()
            g = self.gateway
            settings = dict(ct1=600, ct2=5, pt1=110000, pt2=100, primary=True, revision=0)
            async def save(client, **changes):
                await self.action(client, 'transformer_set', transformer=dict(settings, **changes),
                                  lease=client.lease)
            await save(self.phone)
            await save(self.local, ct2=0)
            g.active = True
            await save(self.local)
            g.active = False
            self.assertEqual(g.transformer['revision'], 0)
            await save(self.local)
            await save(self.local, ct1=123)
            self.assertEqual(g.state(self.phone)['transformer'], dict(settings, revision=1))
            await self.action(self.local, 'remote_enable')
            await self.action(self.phone, 'claim')
            await save(self.phone, primary=False, revision=1)
            restored = IntegratedGateway(require_enrollment=False, host='127.0.0.1', port=0)
            self.assertEqual(restored.transformer, dict(settings, primary=False, revision=2))
            self.assertEqual(g.state(self.local)['transformer'], restored.transformer)
            self.assertTrue(g.state(self.phone)['transformerChannels'])
            channels = dict(pt=[[110000, 100]] * 6, ct=[[600, 5], [1200, 5]] * 3)
            await save(self.phone, channels=channels, revision=2)
            self.assertEqual(g.state(self.local)['transformer']['channels'], channels)
            await save(self.phone, revision=3)
            self.assertEqual(g.transformer['revision'], 3)
            reloaded = IntegratedGateway(require_enrollment=False, host='127.0.0.1', port=0)
            self.assertEqual(reloaded.transformer, g.transformer)
            g.dispatcher.HandleCommand.assert_not_awaited()

    async def test_claim_deduplicate_reclaim_and_hardware_confirmation(self):
        await self.action(self.local, 'remote_enable')
        await self.action(self.phone, 'claim')
        lease = self.phone.lease
        command = {'cmd': 'start', 'module': 'ac_test'}
        await self.action(self.phone, 'command', requestId='one', lease=lease, command=command)
        await self.action(self.phone, 'command', requestId='one', lease=lease, command=command)
        self.gateway.dispatcher.HandleCommand.assert_awaited_once_with(command)
        await self.gateway.receive_upstream({'type': 'load', 'active': True})
        await self.action(self.local, 'reclaim')
        await self.gateway.receive_upstream({'type': 'load', 'active': False})
        self.assertFalse(self.gateway.state(self.local)['canStart'])
        await self.gateway.receive_upstream({'type': 'stop'})
        self.assertTrue(self.gateway.state(self.local)['canStart'])
        self.assertIsNone(self.phone.lease)

    async def test_admin_auth_and_maintenance_cannot_be_forwarded_by_phone(self):
        await self.action(self.local, 'remote_enable')
        await self.action(self.phone, 'claim')
        for command in ({'cmd': 'adminAuth'}, {'cmd': 'autoCal'}, {'cmd': 'sysConfig'}):
            await self.action(self.phone, 'command', requestId=command['cmd'],
                              lease=self.phone.lease, command=command)
        self.gateway.dispatcher.HandleCommand.assert_not_awaited()

    async def test_start_waits_for_actual_terminal_ack(self):
        terminal = asyncio.Event()
        self.gateway.dispatcher._stopEvent = terminal
        with self.assertRaisesRegex(RuntimeError, 'terminal'):
            await self.gateway.send_upstream({'cmd': 'start'})
        self.gateway.dispatcher.HandleCommand.assert_not_awaited()

    async def test_stale_feed_stops_without_manufacturing_idle(self):
        self.gateway.active = True
        await self.gateway.upstream.close()
        self.assertIsNone(self.gateway.upstream)
        self.assertFalse(self.gateway.fresh())
        self.gateway.dispatcher.HandleCommand.assert_awaited_once_with({'cmd': 'stop'})

    async def test_engine_events_keep_report_before_stop(self):
        worker = asyncio.create_task(self.gateway._events())
        try:
            await self.gateway.SendToClient({'type': 'report', 'data': {'value': 1}})
            await self.gateway.SendToClient({'type': 'stop'})
            await asyncio.wait_for(self.gateway.events.join(), 1)
            kinds = [m.get('type') for m in self.local.ws.messages]
            self.assertLess(kinds.index('report'), kinds.index('stop'))
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_actual_socket_serves_state_without_upstream_connection(self):
        async def monitor():
            await asyncio.Future()
        self.gateway.clients.clear()
        with patch.object(self.gateway, 'address_loop', monitor), \
             patch.object(self.gateway, 'hardware_loop', monitor):
            async with self.gateway.StartServer() as server:
                await self.gateway.SendToClient({'type': 'load', 'active': False})
                await self.gateway.events.join()
                port = server.sockets[0].getsockname()[1]
                async with connect(f'ws://127.0.0.1:{port}', origin='null') as ws:
                    state = json.loads(await ws.recv())
                    self.assertTrue(state['integratedBackend'])
                    self.assertFalse(state['simulation'])
                    self.assertEqual(state['role'], 'local')
                    packet = {'cmd': 'sysConfig', 'action': 'wifiStatus'}
                    await ws.send(json.dumps(packet))
                    async with asyncio.timeout(2):
                        while True:
                            reply = json.loads(await ws.recv())
                            if reply.get('event') in ('rejected', 'accepted'):
                                self.assertEqual(reply['event'], 'accepted')
                                break
                self.gateway.dispatcher.HandleCommand.assert_awaited_once_with(packet)

    async def test_local_locale_survives_gateway_restart_and_is_isolated(self):
        async def monitor():
            await asyncio.Future()

        async def request(endpoint, action, locale=None):
            async with connect(url + endpoint, origin='null') as ws:
                await ws.send(json.dumps({'action': action, 'locale': locale}))
                return json.loads(await ws.recv())

        with TemporaryDirectory() as directory:
            for restarting in (False, True):
                gateway = IntegratedGateway(require_enrollment=False, host='127.0.0.1', port=0)
                gateway.locale_directory = Path(directory)
                self.gateway.dispatcher.HandleCommand.reset_mock()
                gateway.dispatcher = self.gateway.dispatcher
                gateway.address_loop = gateway.hardware_loop = gateway.watchdog = monitor
                async with gateway.StartServer() as server:
                    url = f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}'
                    if not restarting:
                        self.assertEqual(await request('/local-locale', 'read', 'fr-FR'), {'locale': 'fr-FR'})
                        self.assertEqual(await request('/local-locale', 'save', 'en-US'), {'locale': 'en-US'})
                        self.assertEqual(await request('/local-locale', 'save', 'invalid'), {'error': 'locale_unavailable'})
                        self.assertEqual(await request('/local-locale/test', 'save', 'zh-CN'), {'locale': 'zh-CN'})
                    else:
                        self.assertEqual(await request('/local-locale', 'read', 'fr-FR'), {'locale': 'en-US'})
                        self.assertEqual(await request('/local-locale/test', 'read'), {'locale': 'zh-CN'})
                        async with connect(url + '/local-locale', origin='http://192.168.1.50:8080') as ws:
                            with self.assertRaisesRegex(ConnectionClosedError, 'Local service only'):
                                await ws.recv()
                    self.assertEqual(gateway.clients, {})
                    self.gateway.dispatcher.HandleCommand.assert_not_awaited()

    async def test_system_preferences_restart_and_isolation(self):
        async def monitor():
            await asyncio.Future()
        async def request(endpoint, action, system=None):
            async with connect(url + endpoint, origin='null') as ws:
                await ws.send(json.dumps(dict(action=action, system=system)))
                return json.loads(await ws.recv())
        with TemporaryDirectory() as directory:
            for restarting in (False, True):
                gateway = IntegratedGateway(require_enrollment=False, host='127.0.0.1', port=0)
                gateway.locale_directory = Path(directory)
                gateway.dispatcher = self.gateway.dispatcher
                gateway.address_loop = gateway.hardware_loop = gateway.watchdog = monitor
                async with gateway.StartServer() as server:
                    url = f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}'
                    if not restarting:
                        self.assertEqual(await request('/local-system', 'save', {'ratedIe': 1}), {'system': {'ratedIe': 1}})
                    self.assertEqual(await request('/local-system', 'read'), {'system': {'ratedIe': 1}})
                    self.assertEqual(await request('/local-system/test', 'read'), {'system': None})

    async def test_legacy_local_cannot_bypass_lease_and_remote_never_sends_raw(self):
        await self.action(self.local, 'remote_enable')
        await self.action(self.phone, 'claim')
        for client, code in ((self.local, 'not_controller'), (self.phone, 'gateway_protocol_required')):
            await self.gateway.handle(client, {'cmd':'start', 'module':'ac_test'})
            self.assertTrue(any(m.get('code') == code for m in client.ws.messages))
        self.gateway.dispatcher.HandleCommand.assert_not_awaited()

    async def test_test_device_enrollment_is_required(self):
        with patch('comms.mobile_control.integrated.load', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'enrolled'):
                IntegratedGateway(require_enrollment=True)
    async def test_remote_system_configuration_actions_allowed_but_updates_blocked(self):
        await self.action(self.local, 'remote_enable')
        await self.action(self.phone, 'claim')
        for action in ['wifiScan', 'wifiStatus', 'wifiSavedList', 'wifiConnect', 'wifiConnectSaved', 'wifiForget']:
            await self.action(self.phone, 'command', requestId=action, lease=self.phone.lease,
                              command={'cmd': 'sysConfig', 'action': action})
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        calls=[c.args[0]['action'] for c in self.gateway.dispatcher.HandleCommand.await_args_list]
        self.assertEqual(calls, ['wifiScan', 'wifiStatus', 'wifiSavedList', 'wifiConnect', 'wifiConnectSaved', 'wifiForget'])
        self.gateway.dispatcher.HandleCommand.reset_mock()
        for action in ['checkUpdate', 'startUpdate', 'rollback', 'usbScan']:
            await self.action(self.phone, 'command', requestId=action, lease=self.phone.lease,
                              command={'cmd': 'sysConfig', 'action': action})
        await self.action(self.phone, 'command', requestId='cal', lease=self.phone.lease,
                          command={'cmd': 'autoCal', 'action': 'auth'})
        self.gateway.dispatcher.HandleCommand.assert_not_awaited()

    async def test_network_write_blocks_start_and_idle_disconnect_does_not_need_new_stop(self):
        terminal=asyncio.Event();terminal.set()
        self.gateway.dispatcher._stopEvent=terminal
        pending=asyncio.get_running_loop().create_future()
        self.gateway.dispatcher.HandleCommand.return_value=pending
        await self.action(self.local, 'remote_enable')
        await self.action(self.phone, 'claim')
        await self.action(self.phone, 'command', requestId='wifi', lease=self.phone.lease,
                          command={'cmd': 'sysConfig', 'action': 'wifiConnect'})
        self.assertTrue(self.gateway.network_busy)
        self.assertFalse(self.gateway.state(self.phone)['canStart'])
        await self.action(self.local, 'reclaim')
        self.assertIsNone(self.phone.lease)
        self.assertEqual(self.gateway.phase, 'local')
        self.gateway.dispatcher.HandleCommand.assert_awaited_once()
        pending.set_result(None)
        await self.gateway.network_task
        self.assertFalse(self.gateway.network_busy)
        self.assertTrue(self.gateway.state(self.local)['canStart'])

    async def test_local_calibration_stop_even_before_output_and_during_network_busy(self):
        self.gateway.dispatcher.autoCal = Mock()
        self.gateway.dispatcher.autoCal.is_running.return_value = True
        self.gateway.network_busy = True
        self.gateway.upstream = None
        packet = {'cmd': 'autoCal', 'action': 'stop'}
        await self.gateway.handle(self.local, packet)
        self.gateway.dispatcher.HandleCommand.assert_awaited_once_with(packet)
        await self.gateway.handle(self.phone, packet)
        self.assertEqual(self.gateway.dispatcher.HandleCommand.await_count, 1)

    async def test_last_local_disconnect_stops_calibration_before_amp_enable(self):
        from types import SimpleNamespace
        self.gateway.clients.clear()
        self.gateway.dispatcher.autoCal = Mock()
        self.gateway.dispatcher.autoCal.is_running.return_value = True
        ws = SimpleNamespace(remote_address=('127.0.0.1', 1000), request=SimpleNamespace(path='/'))
        with patch('comms.mobile_control.service.Gateway.handler', new=AsyncMock()):
            await self.gateway.handler(ws)
        self.gateway.dispatcher.HandleCommand.assert_awaited_once_with({'cmd': 'stop'})
        self.assertNotEqual(self.gateway.phase, 'stopping')

    async def test_production_entry_does_not_require_a_test_enrollment_file(self):
        import os
        with patch.dict(os.environ, {}, clear=True):
            gateway=IntegratedGateway()
        self.assertIsNone(gateway.config)
        self.assertEqual(gateway.port, 8080)

    async def test_device_html_has_runtime_marker_but_artifact_is_unchanged(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from websockets.datastructures import Headers
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / 'index.html'
            original = b'<!doctype html><html><head><title>Relay</title></head><body></body></html>'
            page.write_bytes(original)
            self.gateway.frontend_path = str(page)
            for path in ['/', '/index.html?tester=203.0.113.9&port=9999']:
                response = await self.gateway.http_request(None, SimpleNamespace(path=path, headers=Headers()))
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'<meta name="relay-entry-mode" content="device">', response.body)
                self.assertEqual(response.headers['Content-Length'], str(len(response.body)))
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(page.read_bytes(), original)

    async def test_physical_keyboard_requires_the_actual_direct_wired_socket(self):
        self.gateway.network = {'wired': {'available': True, 'configured': True, 'mode': 'direct',
            'linkUp': True, 'directAddress': '192.168.60.1/24'}}
        self.phone.ws.local_address = ('192.168.60.1', 8080)
        self.assertTrue(self.gateway.state(self.phone)['physicalKeyboardAllowed'])
        self.phone.ws.local_address = ('192.168.1.50', 8080)
        self.assertFalse(self.gateway.state(self.phone)['physicalKeyboardAllowed'])
        self.phone.ws.local_address = ('192.168.60.1', 8080)
        self.gateway.network['wired']['linkUp'] = False
        self.assertFalse(self.gateway.state(self.phone)['physicalKeyboardAllowed'])
