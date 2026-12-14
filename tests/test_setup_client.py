import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner
from ruamel.yaml import YAML

from wechat_assistant.cli import main
from wechat_assistant.setup_client import register_workbuddy, register_antigravity, register_dsh, write_config, server_spec, check_connection, workbuddy_activation


class ClientSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='微信 安装 ')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.spec = {'command': str(self.root / 'wechat-assistant.exe'), 'args': ['--data-dir', str(self.root / '资料'), 'mcp'],
                     'env': {'PYTHONIOENCODING': 'utf-8'}}

    def test_workbuddy_preserves_other_servers_and_exact_backup_and_is_idempotent(self):
        path = self.root / 'mcp.json'
        original = b'\xef\xbb\xbf' + json.dumps({'other': True, 'mcpServers': {'other': {'command': 'other'},
            'wechat-project-assistant': {'command': 'old/wechat-assistant.exe', 'env': {'KEEP': 'yes'}}}}).encode()
        path.write_bytes(original)
        result = register_workbuddy(path, self.spec)
        self.assertEqual(Path(result['backup']).read_bytes(), original)
        data = json.loads(path.read_text('utf-8'))
        self.assertTrue(data['other'])
        self.assertEqual(data['mcpServers']['other'], {'command': 'other'})
        self.assertEqual(data['mcpServers']['wechat-project-assistant']['env']['KEEP'], 'yes')
        self.assertEqual(data['mcpServers']['wechat-project-assistant']['args'], self.spec['args'])
        self.assertNotIn('wechat-chat', data['mcpServers'])
        self.assertIsNone(register_workbuddy(path, self.spec)['backup'])

    def test_invalid_and_conflicting_workbuddy_files_are_unchanged(self):
        for contents in ('{bad', '[]', '{"mcpServers": []}', '{"mcpServers":{"wechat-chat":{"command":"unrelated"}}}'):
            path = self.root / 'mcp.json'
            path.write_text(contents, 'utf-8')
            with self.assertRaises(ValueError):
                register_workbuddy(path, self.spec)
            self.assertEqual(path.read_text('utf-8'), contents)

    def test_workbuddy_registration_never_creates_or_claims_client_approval(self):
        path = self.root / 'mcp.json'
        approval = self.root / 'mcp-approvals.json'
        result = register_workbuddy(path, self.spec)
        self.assertFalse(approval.exists())
        self.assertEqual(result['trust_record_file'], 'not_found')
        self.assertEqual(result['native_activation'], 'requires_client_verification')
        self.assertEqual(result['configuration_status'], 'saved')
        self.assertEqual(result['client_trust'], 'verify_in_client')
        self.assertEqual(result['native_call'], 'not_verified_by_installer')
        approval.write_bytes(b'{"unrelated-service":123}')
        original = approval.read_bytes()
        register_workbuddy(path, self.spec)
        self.assertEqual(approval.read_bytes(), original)
        self.assertEqual(workbuddy_activation(path)['trust_record_file'], 'present_not_verified')
        self.assertEqual(workbuddy_activation(path)['native_activation'], 'requires_client_verification')

    def profile(self):
        (self.root / 'package.json').write_text(json.dumps({'dsh': {'profile': {'bundles': ['@deepseek-ai/dsh-web-app']}}}), 'utf-8')
        return self.root / 'cordis.patch.yml'

    def test_dsh_preserves_comments_expressions_and_other_manager_servers(self):
        path = self.profile()
        original = '# keep me\n- id: mcp-manager\n  config:\n    servers:\n      other:\n        transport: stdio\n        command: !!js process.env.MY_COMMAND\n'
        path.write_text(original, 'utf-8')
        original_bytes = path.read_bytes()
        result = register_dsh(self.root, self.spec)
        text = path.read_text('utf-8')
        self.assertIn('# keep me', text)
        self.assertIn('!!js process.env.MY_COMMAND', text)
        self.assertEqual(Path(result['backup']).read_bytes(), original_bytes)
        doc = YAML().load(text)
        self.assertEqual(doc[0]['config']['servers']['other']['transport'], 'stdio')
        config = doc[1]['insert'][0]['config']
        self.assertEqual(config['command'], self.spec['command'])
        self.assertEqual(config['toolCallTimeoutMs'], 900000)
        self.assertIsNone(register_dsh(self.root, self.spec)['backup'])

    def test_dsh_requires_initialized_profile_and_refuses_collision(self):
        with self.assertRaises(ValueError):
            register_dsh(self.root, self.spec)
        path = self.profile()
        original = '- id: mcp\n  config:\n    servers:\n      wechat-chat: {transport: stdio, command: other}\n'
        path.write_text(original, 'utf-8')
        with self.assertRaises(ValueError):
            register_dsh(self.root, self.spec)
        self.assertEqual(path.read_text('utf-8'), original)

    def test_empty_dsh_patch_and_relocation(self):
        path = self.profile()
        path.write_text('[]\n', 'utf-8')
        register_dsh(self.root, self.spec)
        moved = {**self.spec, 'command': str(self.root / '新版' / 'wechat-assistant.exe')}
        register_dsh(self.root, moved)
        doc = YAML().load(path.read_text('utf-8'))
        self.assertEqual(len(doc), 1)
        self.assertEqual(doc[0]['insert'][0]['config']['command'], moved['command'])

    def test_concurrent_change_is_not_overwritten(self):
        path = self.root / 'mcp.json'
        path.write_bytes(b'newer')
        with self.assertRaises(ValueError):
            write_config(path, b'older', 'ours')
        self.assertEqual(path.read_bytes(), b'newer')
        self.assertFalse(list(self.root.glob('*.bak-*')))

    def test_probe_failure_does_not_register(self):
        path = self.root / 'mcp.json'
        with patch('wechat_assistant.setup_client.check_connection', side_effect=RuntimeError('probe failed')):
            result = CliRunner().invoke(main, ['register-client', 'workbuddy', '--config-path', str(path)])
        self.assertNotEqual(result.exit_code, 0)
        self.assertFalse(path.exists())

    def test_real_stdio_probe_uses_isolated_data_and_no_chat_reads(self):
        result = check_connection(server_spec(self.root / '资料'))
        self.assertEqual(result['project_status'], 'ok')
        self.assertGreater(result['tool_count'], 10)
        self.assertIn('待', result['client_session'])

    def test_antigravity_handles_empty_file_preserves_other_servers_and_writes_plugin_bundle(self):
        config_dir = self.root / 'config'
        config_dir.mkdir()
        mcp_path = config_dir / 'mcp_config.json'
        mcp_path.write_bytes(b'')
        result = register_antigravity(mcp_path, self.spec)
        self.assertEqual(result['client'], 'antigravity')
        self.assertEqual(result['plugin_link'], 'customization://wechat-chat')
        plugin_dir = Path(result['plugin_dir'])
        plugin_mcp = plugin_dir / 'mcp_config.json'
        self.assertTrue((plugin_dir / 'plugin.json').is_file())
        self.assertTrue(plugin_mcp.is_file())
        self.assertTrue((plugin_dir / 'rules' / 'AGENTS.md').is_file())
        self.assertTrue((plugin_dir / 'skills' / 'wechat-chat' / 'SKILL.md').is_file())
        self.assertTrue((plugin_dir / 'assets' / 'logo.svg').is_file())
        manifest = json.loads((plugin_dir / 'plugin.json').read_text('utf-8'))
        self.assertEqual(manifest['name'], 'wechat-chat')
        self.assertEqual(len(manifest['suggestedPrompts']), 3)
        bundle_mcp = json.loads(plugin_mcp.read_text('utf-8'))
        self.assertEqual(bundle_mcp['mcpServers']['wechat-chat']['command'], self.spec['command'])
        self.assertEqual(bundle_mcp['mcpServers']['wechat-chat']['args'], self.spec['args'])
        # Idempotent rerun produces no new backup
        self.assertIsNone(register_antigravity(mcp_path, self.spec)['backup'])
        # Preserves other servers and existing legacy name inside plugin mcp_config.json
        existing = json.dumps({'mcpServers': {'other': {'command': 'other'},
            'wechat-project-assistant': {'command': 'old/wechat-assistant.exe', 'env': {'KEEP': 'yes'}, 'disabled': False}}}).encode('utf-8')
        plugin_mcp.write_bytes(existing)
        res2 = register_antigravity(mcp_path, self.spec)
        self.assertEqual(Path(res2['backup']).read_bytes(), existing)
        merged = json.loads(plugin_mcp.read_text('utf-8'))
        self.assertEqual(merged['mcpServers']['other'], {'command': 'other'})
        self.assertEqual(merged['mcpServers']['wechat-project-assistant']['env']['KEEP'], 'yes')
        self.assertNotIn('wechat-chat', merged['mcpServers'])

    def test_invalid_and_conflicting_antigravity_files_are_unchanged(self):
        for contents in ('{bad', '[]', '{"mcpServers": []}', '{"mcpServers":{"wechat-chat":{"command":"unrelated"}}}'):
            path = self.root / 'mcp_config.json'
            path.write_text(contents, 'utf-8')
            with self.assertRaises(ValueError):
                register_antigravity(path, self.spec)
            self.assertEqual(path.read_text('utf-8'), contents)

    def test_project_status_auto_syncs_when_stale_and_sync_messages_tool_works(self):
        import asyncio
        import time
        from wechat_assistant.mcp import create_server
        from wechat_assistant.store import Store

        data_dir = self.root / 'sync_test'
        data_dir.mkdir()
        store = Store(data_dir)
        server = create_server(data_dir)

        async def call_json(name, args=None):
            res = await server.call_tool(name, args or {})
            blocks = res[0] if isinstance(res, tuple) else res
            return json.loads(blocks[0].text)

        calls = []
        class FakeSource:
            def __init__(self, root, config):
                pass
            def sync(self, s, days=30):
                calls.append(days)
                now = int(time.time())
                out = {'ok': True, 'at': now, 'new_or_changed': 3, 'conversations': 2,
                       'directory': {'at': now, 'roster_available': True, 'self_username': 'me'}}
                s.set('sync', out)
                return out

        async def check():
            # 1. Never-synced isolated DB must NOT auto-sync
            with patch('wechat_assistant.source.WeChatSource', FakeSource):
                st0 = await call_json('project_status')
            self.assertEqual(0, len(calls))
            self.assertNotIn('sync_refresh', st0)

            # 2. Seed a real sync record -> every default project_status() syncs on demand immediately
            store.set('sync', {'ok': True, 'at': int(time.time()), 'directory': {'self_username': 'me'}})
            with patch('wechat_assistant.source.WeChatSource', FakeSource):
                st1 = await call_json('project_status')
                st2 = await call_json('project_status')
                # Explicit max_sync_age skips redundant sync within the window
                st_cool = await call_json('project_status', {'max_sync_age': 60})
                # sync_if_stale=False skips sync completely
                st_static = await call_json('project_status', {'new_query': False, 'sync_if_stale': False})
                # Calling sync_messages forces an immediate sync
                forced = await call_json('sync_messages')
            self.assertEqual(3, len(calls))
            self.assertTrue(st1['sync_refresh']['ok'])
            self.assertEqual(3, st1['sync_refresh']['new_or_changed'])
            self.assertTrue(st2['sync_refresh']['ok'])
            self.assertNotIn('sync_refresh', st_cool)
            self.assertNotIn('sync_refresh', st_static)
            self.assertTrue(forced['ok'])

            # 3. Sync failure never breaks project_status; error is reported cleanly
            store.set('sync', {'ok': True, 'at': int(time.time()) - 300, 'directory': {'self_username': 'me'}})
            with patch('wechat_assistant.source.WeChatSource', side_effect=RuntimeError('微信未登录')):
                st_err = await call_json('project_status')
                sync_err = await call_json('sync_messages')
            self.assertFalse(st_err['sync_refresh']['ok'])
            self.assertIn('微信未登录', st_err['sync_refresh']['error'])
            self.assertIsNotNone(st_err['query_id'])
            self.assertFalse(sync_err['ok'])

        asyncio.run(check())


if __name__ == '__main__':
    unittest.main()
