import base64
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import serialization
from errbot.backends.base import Message, Identifier
from errForward import ErrForward


class DummyBackendConfig:
    BOT_PREFIX = '!'
    BOT_ADMINS = ('@admin:test.org',)
    BACKEND = 'TestBackend'


class DummyBot:
    def __init__(self):
        self.bot_config = DummyBackendConfig()
        self.all_commands = {}
        self.repo_manager = MagicMock()
        self.repo_manager.plugin_dir = '/tmp'

    def build_identifier(self, id_str):
        mock_id = MagicMock(spec=Identifier)
        mock_id.__str__.return_value = id_str
        return mock_id

    def _process_command_filters(self, message, command, args, dry_run=False):
        return message, command, args


class TestErrForward(unittest.TestCase):
    def setUp(self):
        self.bot = DummyBot()
        self.data_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.data_dir.cleanup)
        self.bot.bot_config.BOT_DATA_DIR = self.data_dir.name
        self.plugin = ErrForward(self.bot)
        self.plugin.user_name = 'testuser'
        self.plugin.user_host = 'testhost'
        self.plugin.channel = 'test-channel'
        self.plugin.sc = MagicMock()
        self.plugin.sc.getChannel.return_value = 'test-channel'
        self.plugin.config = {'channel': 'test-channel', 'bot_id': 'bot1'}

    def test_get_my_ip(self):
        ip = self.plugin.getMyIP()
        self.assertIsInstance(ip, str)
        self.assertTrue(len(ip) > 0)

    def test_social_client_calls_are_serialized(self):
        state = {'active': 0, 'maximum': 0}
        state_lock = threading.Lock()

        def publish(*args):
            with state_lock:
                state['active'] += 1
                state['maximum'] = max(state['maximum'], state['active'])
            time.sleep(0.01)
            with state_lock:
                state['active'] -= 1

        self.plugin.sc.publishPost.side_effect = publish
        threads = [
            threading.Thread(
                target=self.plugin._call_social_method,
                args=('publishPost', 'message', '', 'test-channel'),
            )
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(state['maximum'], 1)

    def test_startup_announcement_is_sanitized(self):
        self.plugin.config.update({'bot_id': 'ef-test-id', 'announce_ip': False})
        self.plugin.user_name = 'alice'
        self.plugin.user_host = 'server-01'
        self.plugin.sc = MagicMock()

        with tempfile.TemporaryDirectory() as directory:
            self.plugin.config['priv_key_path'] = os.path.join(directory, 'key.pem')
            self.plugin._publish_startup_posts('test-channel')

        hello = json.loads(self.plugin.sc.publishPost.call_args_list[0].args[0])
        self.assertEqual(
            hello['args'],
            "Bot 'ef-test-id' online. Commands [!].",
        )
        self.assertNotIn('alice', hello['args'])
        self.assertNotIn('server-01', hello['args'])
        self.assertNotIn('TestBackend', hello['args'])
        self.assertNotIn('IP:', hello['args'])

    def test_startup_announcement_can_opt_in_to_ip(self):
        self.plugin.config.update({'bot_id': 'ef-test-id', 'announce_ip': True})
        self.plugin.get_my_ip = MagicMock(return_value='203.0.113.42')

        with tempfile.TemporaryDirectory() as directory:
            self.plugin.config['priv_key_path'] = os.path.join(directory, 'key.pem')
            self.plugin._publish_startup_posts('test-channel')

        hello = json.loads(self.plugin.sc.publishPost.call_args_list[0].args[0])
        self.assertIn("Bot 'ef-test-id' online. IP: 203.0.113.42. Commands [!].", hello['args'])

    def test_ip_commands_are_admin_only(self):
        self.assertTrue(ErrForward.myip._err_command_admin_only)
        self.assertTrue(ErrForward.myIP._err_command_admin_only)

    def test_prepare_message(self):
        msg_json = self.plugin.prepareMessage(
            typ='Cmd',
            cmd='!status',
            args='arg1 arg2'
        )
        data = json.loads(msg_json)
        self.assertEqual(data['userName'], 'testuser')
        self.assertEqual(data['userHost'], 'testhost')
        self.assertEqual(data['typ'], 'Cmd')
        self.assertEqual(data['cmd'], '!status')
        self.assertEqual(data['args'], 'arg1%20arg2')

    def test_signed_message_keeps_command_fields_top_level(self):
        with tempfile.TemporaryDirectory() as directory:
            key_path = os.path.join(directory, 'bot1_key.pem')
            self.plugin.config.update({'bot_id': 'bot1', 'priv_key_path': key_path})
            private_key = self.plugin._load_private_key()
            public_key = private_key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )

            signed = json.loads(self.plugin._sign_envelope({
                'typ': 'Cmd',
                'cmd': ',list',
                'args': 'c0',
                'frm': '@alice:test.org',
            }))

            self.assertEqual(signed['typ'], 'Cmd')
            self.assertEqual(signed['cmd'], ',list')
            self.assertNotIn('payload', signed)
            self.assertIn('sig', signed)
            self.plugin._load_peer_keys = MagicMock(return_value={
                'bot1': base64.b64encode(public_key).decode('ascii'),
            })

            payload, verified, is_signed = self.plugin._try_verify_envelope(
                json.dumps(signed)
            )

            self.assertTrue(is_signed)
            self.assertTrue(verified)
            self.assertEqual(payload['args'], 'c0')
            self.assertEqual(self.plugin.extractArgs({'text': json.dumps(signed)})['cmd'], ',list')

    def test_slack_mangled_sender_in_bot_id_still_verifies(self):
        """Slack may auto-link the host in sender e.g. ftricas::<http://host|host>.
        Verification must still succeed after normalizing sender back to ftricas::host.
        """
        with tempfile.TemporaryDirectory() as directory:
            key_path = os.path.join(directory, 'alice_key.pem')
            self.plugin.config.update({'bot_id': 'alice::example.org', 'priv_key_path': key_path})
            private_key = self.plugin._load_private_key()
            public_key = private_key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
            self.plugin._load_peer_keys = MagicMock(return_value={
                'alice::example.org': base64.b64encode(public_key).decode('ascii'),
            })

            # Sign a message normally (sender = 'alice::example.org')
            signed = json.loads(self.plugin._sign_envelope({
                'typ': 'Cmd',
                'cmd': ',list',
                'args': '',
                'frm': 'user',
            }))
            self.assertEqual(signed['sender'], 'alice::example.org')

            # Simulate Slack mangling the host portion of sender
            signed['sender'] = 'alice::<http://example.org|example.org>'
            mangled_str = json.dumps(signed)

            payload, verified, is_signed = self.plugin._try_verify_envelope(mangled_str)

            self.assertTrue(is_signed)
            self.assertTrue(verified)

    def test_key_announce_verifies_with_announced_key_even_if_stale_key_in_peer_keys(self):
        self.plugin.config['security_level'] = 'permissive'
        # Stale key in peer_keys for peer sender 'bot2'
        stale_priv = serialization.load_pem_private_key(
            self.plugin._load_private_key().private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            ),
            password=None,
        )
        stale_pub = base64.b64encode(stale_priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )).decode('ascii')
        self.plugin._load_peer_keys = MagicMock(return_value={'bot2': stale_pub})

        # Sender bot2 rotated its key and sends a KeyAnnounce signed with its new key
        new_priv = serialization.load_pem_private_key(
            serialization.load_pem_private_key(
                stale_priv.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                ),
                password=None,
            ).private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            ),
            password=None,
        )
        from cryptography.hazmat.primitives.asymmetric import ed25519
        rotated_priv = ed25519.Ed25519PrivateKey.generate()
        rotated_pub = base64.b64encode(rotated_priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )).decode('ascii')

        key_announce_payload = {
            'typ': 'KeyAnnounce',
            'sender': 'bot2',
            'pubkey': rotated_pub,
            'ver': 1,
            'ts': 1234,
        }
        msg_bytes = json.dumps(key_announce_payload, sort_keys=True).encode('utf-8')
        sig = base64.b64encode(rotated_priv.sign(msg_bytes)).decode('ascii')
        signed_announce = dict(key_announce_payload)
        signed_announce['sig'] = sig

        payload, verified, is_signed = self.plugin._try_verify_envelope(
            json.dumps(signed_announce)
        )
        self.assertTrue(is_signed)
        self.assertTrue(verified)
        self.assertEqual(payload['pubkey'], rotated_pub)

    def test_top_level_message_with_payload_field_not_confused_with_nested_envelope(self):
        with tempfile.TemporaryDirectory() as directory:
            key_path = os.path.join(directory, 'bot1_key.pem')
            self.plugin.config.update({'bot_id': 'bot1', 'priv_key_path': key_path})
            private_key = self.plugin._load_private_key()
            public_key = private_key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
            self.plugin._load_peer_keys = MagicMock(return_value={
                'bot1': base64.b64encode(public_key).decode('ascii'),
            })

            # Top-level message with an argument/key named 'payload' that is a string
            signed = json.loads(self.plugin._sign_envelope({
                'typ': 'Cmd',
                'cmd': '!custom',
                'payload': 'some_argument_data',
                'args': 'extra',
            }))

            payload, verified, is_signed = self.plugin._try_verify_envelope(
                json.dumps(signed)
            )
            self.assertTrue(is_signed)
            self.assertTrue(verified)
            self.assertEqual(payload['payload'], 'some_argument_data')

    def test_extract_args_valid_and_unquotes(self):
        raw_payload = json.dumps({
            'typ': 'Cmd',
            'cmd': '!status',
            'args': 'arg1%20arg2'
        })
        msg = {'text': raw_payload}
        extracted = self.plugin.extractArgs(msg)
        self.assertIsInstance(extracted, dict)
        self.assertEqual(extracted['args'], 'arg1 arg2')

    def test_extract_args_invalid_json(self):
        msg = {'text': 'not a json string'}
        self.assertIsNone(self.plugin.extractArgs(msg))

        msg_no_text = {'other': 123}
        self.assertIsNone(self.plugin.extractArgs(msg_no_text))

    def test_manage_command_with_args_passes_message_object(self):
        """
        Critical test: verify that when forwarded command has args,
        method receives a Message instance (fixing the double-forward crash).
        """
        received_msg = []
        received_args = []

        def dummy_cmd(mess, args):
            received_msg.append(mess)
            received_args.append(args)
            # Verify accessing mess.frm works without AttributeError
            return f"Hello from {mess.frm}: {args}"

        self.bot.all_commands['testcmd'] = dummy_cmd
        self.plugin.config['forward_permissions'] = {'bot1': ['testcmd']}
        self.plugin.log.info = MagicMock()
        audit_order = []
        self.plugin.log.info.side_effect = lambda text: audit_order.append(
            'audit' if text.startswith('AUDIT:') else 'other'
        )
        self.plugin.sc.deletePostId.side_effect = lambda post_id: audit_order.append(
            'delete'
        )

        msg_e = {
            'typ': 'Cmd',
            'cmd': '!testcmd',
            'args': 'hello%20world',
            'frm': '@sender:test.org',
            'sender': 'bot1',
            'userName': 'otheruser',
            'userHost': 'otherhost'
        }
        raw_msg = {'ts': '1234.5678'}

        self.plugin.manageCommand('test-channel', msg_e, raw_msg)

        # Ensure deletePostId was called
        self.plugin.sc.deletePostId.assert_called_with('1234.5678')

        # Ensure dummy_cmd was invoked with the neutral proxy identity (not raw frm)
        self.assertEqual(len(received_msg), 1)
        self.assertIsInstance(received_msg[0], Message)
        self.assertEqual(
            str(received_msg[0].frm),
            str(self.plugin._build_forward_proxy()),
        )
        self.assertEqual(received_msg[0].body, '!testcmd hello world')
        self.assertEqual(received_args[0], 'hello world')
        self.assertTrue(any(
            'AUDIT:' in call.args[0]
            and '"typ": "Cmd"' in call.args[0]
            and '"outcome": "accepted"' in call.args[0]
            for call in self.plugin.log.info.call_args_list
        ))
        self.assertLess(audit_order.index('audit'), audit_order.index('delete'))

        # Ensure a reply post was published preserving reply_to routing
        self.plugin.sc.publishPost.assert_called()
        published_args = self.plugin.sc.publishPost.call_args[0]
        reply_data = json.loads(published_args[0])
        self.assertEqual(reply_data['typ'], 'Rep')
        self.assertEqual(reply_data['reply_to'], '@sender:test.org')
        self.assertEqual(reply_data['cmd'], 'testcmd')
        self.assertIn('sig', reply_data)
        unquoted_reply = urllib.parse.unquote(reply_data['args'])
        self.assertIn(
            f"Hello from {self.plugin._build_forward_proxy()}: hello world",
            unquoted_reply,
        )

    def test_manage_command_publishes_signed_generic_error_reply(self):
        def failing_command(mess, args):
            raise RuntimeError('secret internal details')

        self.bot.all_commands['failing'] = failing_command
        self.plugin.config['forward_permissions'] = {'bot1': ['failing']}

        self.plugin.manageCommand(
            'test-channel',
            {
                'typ': 'Cmd',
                'cmd': '!failing',
                'args': '',
                'frm': '@requester:test.org',
                'reply_to': '@requester:test.org',
                'req_id': 'req-failing',
                'sender': 'bot1',
                'userName': 'requester',
                'userHost': 'test.org',
            },
            {'ts': 'failing-command'},
        )

        reply_post = self.plugin.sc.publishPost.call_args.args[0]
        reply_payload, verified, is_signed = self.plugin._try_verify_envelope(
            reply_post
        )
        self.assertTrue(is_signed)
        self.assertTrue(verified)
        self.assertEqual(reply_payload['typ'], 'Rep')
        self.assertEqual(reply_payload['req_id'], 'req-failing')
        self.assertEqual(reply_payload['reply_to'], '@requester:test.org')
        error_text = urllib.parse.unquote(reply_payload['args'])
        self.assertIn("Remote command 'failing' failed unexpectedly.", error_text)
        self.assertNotIn('secret internal details', error_text)

    def test_forward_execute_and_receive_signed_reply_with_encoded_args(self):
        with tempfile.TemporaryDirectory() as directory:
            key_path = os.path.join(directory, 'bot1_key.pem')
            self.plugin.config.update({
                'bot_id': 'bot1',
                'priv_key_path': key_path,
                'forward_permissions': {'bot1': ['echo']},
            })
            private_key = self.plugin._load_private_key()
            public_key = base64.b64encode(
                private_key.public_key().public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                )
            ).decode('ascii')
            self.plugin._load_peer_keys = MagicMock(return_value={'bot1': public_key})

            received_args = []

            def dummy_echo(mess, args):
                received_args.append(args)
                return f"reply for {args}"

            self.bot.all_commands['echo'] = dummy_echo
            requester = Message(frm=self.bot.build_identifier('@requester:test.org'))

            self.plugin.forwardCommand(requester, '!echo hello world')
            command_post = self.plugin.sc.publishPost.call_args.args[0]
            command_payload = json.loads(command_post)
            self.assertEqual(command_payload['reply_to'], '@requester:test.org')
            self.assertEqual(command_payload['exec_as'], 'guest')
            self.plugin.sc.publishPost.reset_mock()
            self.plugin.sc.getPosts.return_value = [{
                'ts': 'command-1',
                'text': command_post,
            }]

            self.plugin.managePosts()

            self.assertEqual(received_args, ['hello world'])
            reply_post = self.plugin.sc.publishPost.call_args.args[0]
            reply_payload, verified, is_signed = self.plugin._try_verify_envelope(
                reply_post
            )
            self.assertTrue(is_signed)
            self.assertTrue(verified)
            self.assertEqual(reply_payload['typ'], 'Rep')
            self.assertEqual(reply_payload['reply_to'], '@requester:test.org')
            self.assertEqual(reply_payload['args'], 'reply%20for%20hello%20world')

    def test_manage_command_uses_empty_sender_without_admin_fallback(self):
        received_senders = []

        def command(mess, args):
            received_senders.append(mess.frm)
            return None

        self.bot.all_commands['status'] = command
        self.plugin.log.warning = MagicMock()

        self.plugin.manageCommand(
            'test-channel',
            {
                'typ': 'Cmd',
                'cmd': '!status',
                'args': '',
                'frm': '',
            },
            {'ts': 'command-without-sender'},
        )

        self.assertEqual(received_senders, [])
        self.plugin.sc.deletePostId.assert_called_once_with('command-without-sender')
        self.assertTrue(any(
            'security_event=' in call.args[0]
            and 'command_sender_substituted' in call.args[0]
            for call in self.plugin.log.warning.call_args_list
        ))

    def test_forward_permissions_are_scoped_to_signed_peer(self):
        self.plugin.config['forward_permissions'] = {
            'bot1': ['status'],
            'bot2': ['!health'],
        }
        method = MagicMock()

        self.assertTrue(
            self.plugin._forward_command_allowed('bot1', 'status', method)
        )
        self.assertFalse(
            self.plugin._forward_command_allowed('bot1', 'health', method)
        )
        self.assertTrue(
            self.plugin._forward_command_allowed('bot2', 'health', method)
        )
        self.assertFalse(
            self.plugin._forward_command_allowed('unknown', 'status', method)
        )

    def test_security_level_defaults_to_strict(self):
        self.assertEqual(self.plugin._get_security_level(), 'strict')

    def test_permissive_security_level_bypasses_forward_command_allowlist(self):
        self.plugin.config['security_level'] = 'permissive'
        self.assertTrue(
            self.plugin._forward_command_allowed('bot1', 'status', MagicMock())
        )

    def test_check_configuration_rejects_unknown_security_level(self):
        from errbot import ValidationException

        with self.assertRaises(ValidationException):
            self.plugin.check_configuration({
                'channel': 'general',
                'security_level': 'unknown',
            })

    def test_forward_permissions_require_explicit_admin_command_entry(self):
        self.plugin.config['forward_permissions'] = {
            'bot1': ['*'],
            'bot2': ['admin_status'],
        }
        admin_method = MagicMock()
        admin_method._err_command_admin_only = True

        self.assertFalse(
            self.plugin._forward_command_allowed('bot1', 'admin_status', admin_method)
        )
        self.assertTrue(
            self.plugin._forward_command_allowed('bot2', 'admin_status', admin_method)
        )

    def test_forward_proxy_identity_can_be_configured(self):
        self.plugin.config.update({
            'module': 'moduleIRC',
            'forward_proxy_identity': {
                'moduleIRC': 'errforward!~errforward@*',
            },
        })

        proxy = self.plugin._build_forward_proxy()

        self.assertEqual(proxy.person, 'errforward!~errforward@*')
        self.assertEqual(proxy.aclattr, 'errforward!~errforward@*')
        self.assertEqual(proxy.email, '')

    def test_forward_proxy_identity_defaults_to_bot_identifier(self):
        self.bot.bot_config.BOT_ADMINS = ('admin!~admin@secret.host',)
        cases = [
            ('mybot!mybot@irc.example.org', 'errforward!~errforward@errforward.alt'),
            ('123456', '999999'),
            ('@errbot', '@errforward'),
            ('Err', 'errforward'),
        ]
        for raw_bot_id, expected_proxy in cases:
            with self.subTest(bot_identifier=raw_bot_id):
                self.bot.bot_identifier = self.bot.build_identifier(raw_bot_id)
                proxy = self.plugin._build_forward_proxy()

                self.assertEqual(str(proxy), expected_proxy)
                self.assertEqual(proxy.person, expected_proxy)
                self.assertEqual(proxy.aclattr, expected_proxy)
                self.assertEqual(proxy.email, '')

    def test_forward_proxy_identity_falls_back_when_bot_identifier_missing(self):
        self.bot.bot_config.BOT_ADMINS = ('admin!~admin@secret.host',)
        self.bot.bot_identifier = None

        proxy = self.plugin._build_forward_proxy()

        self.assertEqual(str(proxy), 'errforward')
        self.assertEqual(proxy.aclattr, 'errforward')

    def test_manage_command_uses_empty_sender_for_foreign_backend_sender(self):
        received_senders = []

        def command(mess, args):
            received_senders.append(mess.frm)
            return None

        self.bot.all_commands['status'] = command
        self.bot.build_identifier = MagicMock(
            side_effect=ValueError('foreign backend id')
        )

        self.plugin.manageCommand(
            'test-channel',
            {
                'typ': 'Cmd',
                'cmd': '!status',
                'args': '',
                'frm': '14775004',
            },
            {'ts': 'command-with-foreign-sender'},
        )

        self.assertEqual(received_senders, [])
        self.plugin.sc.deletePostId.assert_called_once_with('command-with-foreign-sender')

    def test_manage_command_forces_proxy_identity_when_exec_as_omitted(self):
        received_senders = []

        def admin_only_cmd(mess, args):
            received_senders.append(str(mess.frm))
            return 'secret'

        admin_only_cmd._err_command_admin_only = True
        self.bot.all_commands['secret'] = admin_only_cmd
        self.plugin.config['forward_permissions'] = {'bot1': ['secret']}
        self.bot._process_command_filters = MagicMock(
            side_effect=lambda msg, cmd, args, dry_run=False: (
                (msg, cmd, args)
                if str(msg.frm) in self.bot.bot_config.BOT_ADMINS
                else (None, None, None)
            )
        )

        self.plugin.manageCommand(
            'test-channel',
            {
                'typ': 'Cmd',
                'cmd': '!secret',
                'args': '',
                'sender': 'bot1',
                'frm': '@admin:test.org',
            },
            {'ts': 'spoofed-frm-without-exec-as'},
        )

        self.assertEqual(received_senders, [])
        checked_msg = self.bot._process_command_filters.call_args.args[0]
        self.assertEqual(str(checked_msg.frm), str(self.plugin._build_forward_proxy()))
        self.assertNotIn(str(checked_msg.frm), self.bot.bot_config.BOT_ADMINS)

    def test_chained_forward_execution(self):
        """
        Test that forwardCommand can be invoked via manageCommand without crashing
        (Double forward: !fw !fw *status).
        """
        self.bot.all_commands['fw'] = self.plugin.forwardCommand

        msg_e = {
            'typ': 'Cmd',
            'cmd': '!fw',
            'args': '!status%20extra',
            'frm': '@origin:test.org',
            'userName': 'peerbot',
            'userHost': 'peerhost'
        }
        raw_msg = {'ts': '1111.2222'}

        # Calling manageCommand for !fw should execute forwardCommand and not crash with AttributeError
        self.plugin.manageCommand('test-channel', msg_e, raw_msg)

        # publishPost should have been called for forwarding
        self.plugin.sc.publishPost.assert_called()

    def test_manage_reply_sends_to_original_requester(self):
        sent_messages = []
        self.plugin.send = lambda to, text: sent_messages.append((to, text))
        self.plugin._register_pending_request('req-legacy-test', '@requester:test.org')

        msg_e = {
            'typ': 'Rep',
            'cmd': 'status',
            'req_id': 'req-legacy-test',
            'sender': 'bot2',
            'userName': 'testuser',
            'userHost': 'testhost',
            'frm': '@requester:test.org',
            'args': 'Bot%20is%20healthy_and_running'
        }
        raw_msg = {'ts': '9999.8888'}

        self.plugin.manageReply('test-channel', msg_e, raw_msg)

        self.assertEqual(len(sent_messages), 1)
        dest, content = sent_messages[0]
        self.assertEqual(str(dest), '@requester:test.org')
        # Check underscore escaped properly
        self.assertIn(r'healthy\_and\_running', content)

    def test_manage_reply_preserves_newlines(self):
        sent_messages = []
        self.plugin.send = lambda to, text: sent_messages.append((to, text))
        self.plugin._register_pending_request('req-newlines', '@requester:test.org')

        self.plugin.manageReply(
            'test-channel',
            {
                'typ': 'Rep',
                'cmd': 'status',
                'req_id': 'req-newlines',
                'sender': 'bot2',
                'userName': 'testuser',
                'userHost': 'testhost',
                'frm': '@requester:test.org',
                'args': urllib.parse.quote('first line\nsecond line'),
            },
            {'ts': 'reply-with-newlines'},
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertEqual(str(sent_messages[0][0]), '@requester:test.org')
        self.assertEqual(sent_messages[0][1], 'first line\nsecond line')

    def test_manage_reply_rejects_missing_recipient_without_admin_fallback(self):
        sent_messages = []
        self.plugin.send = lambda to, text: sent_messages.append((to, text))
        self.plugin.log.warning = MagicMock()

        self.plugin.manageReply(
            'test-channel',
            {
                'typ': 'Rep',
                'cmd': 'status',
                'userName': 'testuser',
                'userHost': 'testhost',
                'frm': '',
                'args': 'Reply',
            },
            {'ts': 'reply-without-recipient'},
        )

        self.assertEqual(sent_messages, [])
        self.plugin.sc.deletePostId.assert_not_called()
        self.assertTrue(any(
            'security_event=' in call.args[0]
            and 'reply_rejected' in call.args[0]
            for call in self.plugin.log.warning.call_args_list
        ))

    def test_manage_reply_routes_req_id_using_stored_recipient(self):
        sent_messages = []
        self.plugin.send = lambda to, text: sent_messages.append((str(to), text))
        self.plugin.log.info = MagicMock()
        self.plugin._register_pending_request('req-1', '@original:test.org')

        self.plugin.manageReply(
            'test-channel',
            {
                'typ': 'Rep',
                'req_id': 'req-1',
                'sender': 'bot2',
                'userName': 'attacker',
                'userHost': 'attacker.example',
                'reply_to': '@attacker:test.org',
                'frm': '@attacker:test.org',
                'args': 'Reply',
            },
            {'ts': 'reply-req-1'},
        )

        self.assertEqual(sent_messages, [('@original:test.org', 'Reply')])
        self.assertTrue(any(
            'AUDIT:' in call.args[0]
            and '"typ": "Rep"' in call.args[0]
            and '"req_id": "req-1"' in call.args[0]
            for call in self.plugin.log.info.call_args_list
        ))

    def test_manage_reply_rejects_unknown_req_id(self):
        sent_messages = []
        self.plugin.send = lambda to, text: sent_messages.append((str(to), text))
        self.plugin.log.warning = MagicMock()

        self.plugin.manageReply(
            'test-channel',
            {
                'typ': 'Rep',
                'req_id': 'unknown',
                'sender': 'bot2',
                'reply_to': '@attacker:test.org',
                'args': 'Reply',
            },
            {'ts': 'reply-unknown'},
        )

        self.assertEqual(sent_messages, [])
        self.plugin.sc.deletePostId.assert_not_called()
        self.assertTrue(any(
            'unknown_or_unexpected_req_id' in call.args[0]
            for call in self.plugin.log.warning.call_args_list
        ))

    def test_manage_reply_rejects_legacy_bot_id_target(self):
        sent_messages = []
        self.plugin.send = lambda to, text: sent_messages.append((to, text))
        self.plugin.config['bot_id'] = 'legacy-bot'
        self.plugin.log.warning = MagicMock()

        msg_e = {
            'typ': 'Rep',
            'cmd': 'status',
            'userName': 'legacy-bot',
            'userHost': 'err-forward',
            'frm': '@requester:test.org',
            'args': 'Legacy%20reply',
        }

        self.plugin.manageReply('test-channel', msg_e, {'ts': '9999.8888'})

        self.assertEqual(sent_messages, [])
        self.plugin.sc.deletePostId.assert_not_called()
        self.assertTrue(any(
            'missing_req_id' in call.args[0]
            for call in self.plugin.log.warning.call_args_list
        ))

    def test_forward_command_validation_and_feedback(self):
        msg = Message(frm=self.bot.build_identifier('@alice:test.org'))

        # Empty args returns usage
        res = self.plugin.forwardCommand(msg, '')
        self.assertIn('Usage: forward', res)

        # Forward with args returns confirmation
        res = self.plugin.forwardCommand(msg, '!status')
        self.assertIn("Forwarded '!status'", res)
        self.plugin.sc.publishPost.assert_called()
        forwarded = json.loads(self.plugin.sc.publishPost.call_args.args[0])
        self.assertEqual(forwarded['userName'], 'testuser')
        self.assertEqual(forwarded['userHost'], 'testhost')
        self.assertEqual(forwarded['reply_to'], '@alice:test.org')
        self.assertEqual(forwarded['exec_as'], 'guest')
        self.assertEqual(forwarded['ttl'], 3)
        self.assertEqual(forwarded['trace'], ['bot1'])

        # Broadcast with *
        self.plugin.sc.publishPost.reset_mock()
        self.plugin.sc.getPosts.return_value = [{
            'text': "Bot 'bot1' online. Commands [!].",
            'sent': '2026-11-13T10:00:00Z',
        }]
        res = self.plugin.forwardCommand(msg, '*status')
        self.assertIn("Broadcasted 'status'", res)
        self.plugin.sc.publishPost.assert_called_once()
        broadcasted = json.loads(self.plugin.sc.publishPost.call_args.args[0])
        self.assertEqual(broadcasted['cmd'], '!status')
        self.assertEqual(broadcasted['ttl'], 3)
        self.assertEqual(broadcasted['trace'], ['bot1'])

    def test_forward_command_stops_at_hop_limit(self):
        msg = Message(frm=self.bot.build_identifier('@alice:test.org'))
        msg.forward_ttl = 1
        msg.forward_trace = ['bot2']

        result = self.plugin.forwardCommand(msg, '!status')

        self.assertIn('hop limit', result)
        self.plugin.sc.publishPost.assert_not_called()

    def test_forward_command_decrements_ttl_and_appends_trace(self):
        msg = Message(frm=self.bot.build_identifier('@alice:test.org'))
        msg.forward_ttl = 2
        msg.forward_trace = ['bot2']

        self.plugin.forwardCommand(msg, '!status')

        forwarded = json.loads(self.plugin.sc.publishPost.call_args.args[0])
        self.assertEqual(forwarded['ttl'], 1)
        self.assertEqual(forwarded['trace'], ['bot2', 'bot1'])

    def test_validate_forward_route_rejects_missing_metadata(self):
        valid, reason = self.plugin._validate_forward_route({
            'sender': 'bot2',
            'typ': 'Cmd',
            'cmd': '!status',
        })

        self.assertFalse(valid)
        self.assertEqual(reason, 'invalid_routing_metadata')

    def test_manage_posts_rejects_forwarding_loop(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        peer_priv = ed25519.Ed25519PrivateKey.generate()
        peer_pub = base64.b64encode(
            peer_priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        ).decode('ascii')

        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(
                directory,
                own_id='bot1',
                peer_keys={'bot2': peer_pub},
            )
            self.plugin.manage_command = MagicMock()
            looped_cmd = self._sign_with_custom_fields(peer_priv, {
                'ver': 1,
                'ts': int(time.time()),
                'nonce': 'looped-command',
                'sender': 'bot2',
                'typ': 'Cmd',
                'cmd': '!status',
                'args': '',
                'trace': ['bot2', 'bot1'],
                'ttl': 2,
            })
            self.plugin.sc.getPosts.return_value = [{'ts': 'loop', 'text': looped_cmd}]

            self.plugin.managePosts()

            self.plugin.manage_command.assert_not_called()
            self.assertTrue(any(
                'forwarding_rejected' in call.args[0]
                and 'forwarding_loop' in call.args[0]
                for call in self.plugin.log.warning.call_args_list
            ))

    def test_errforward_listb_without_end_artifact(self):
        self.plugin.sc.getPosts.return_value = [{
            'text': "Bot 'bot1' online. Commands [!].",
            'sent': '2026-11-13T10:00:00Z',
        }, {
            'text': json.dumps({
                'typ': 'Msg',
                'args': "Bot 'bot2' online. IP: 127.0.0.2. Commands [>].",
            }),
            'sent': '2026-11-13T10:00:00Z',
        }]
        res = self.plugin.errforward_listb(None, None)
        self.assertEqual(res, '[!] bot1\n[>] bot2')
        self.assertEqual(
            list(self.plugin.list_bots_cmd(None, None)),
            ['[!] bot1\n[>] bot2'],
        )

    def test_get_bots_skips_malformed_and_keeps_first_announcement(self):
        self.plugin.sc.getPosts.return_value = [{
            'text': 'not an announcement',
            'sent': '2026-11-13T10:00:00Z',
        }, {
            'text': json.dumps({
                'typ': 'Cmd',
                'cmd': '!echo',
                'args': "Bot 'fake' online. Commands [!].",
            }),
            'sent': '2026-11-13T10:00:00Z',
        }, {
            'text': "Bot 'bot1' online. Commands [!].",
            'sent': '2026-11-13T10:00:00Z',
        }, {
            'text': "Bot 'bot1' online. IP: 127.0.0.2. Commands [>].",
            'sent': '2026-11-14T10:00:00Z',
        }]

        self.assertEqual(
            self.plugin.getBots(),
            ['[!] bot1'],
        )

    def test_manage_posts_safely_handles_exceptions(self):
        # Force setPosts to raise an exception
        self.plugin.sc.setPosts.side_effect = RuntimeError("Slack API timeout")
        # Should not raise exception
        self.plugin.managePosts()

    def test_manage_posts_skips_when_unconfigured(self):
        self.plugin.channel = None
        self.plugin.config = None
        self.plugin.managePosts()
        self.plugin.sc.setPosts.assert_not_called()

    def test_manage_posts_drops_unverifiable_signed_message_when_authentication_is_available(self):
        self.plugin.sc.getPosts.return_value = [{'text': 'signed'}]
        self.plugin._try_verify_envelope = MagicMock(return_value=(
            {'typ': 'Cmd', 'cmd': '!status', 'args': ''},
            False,
            True,
        ))
        self.plugin._has_signing_capability = MagicMock(return_value=True)
        self.plugin.manage_command = MagicMock()
        self.plugin.managePosts()

        self.plugin.manage_command.assert_not_called()

    def test_manage_posts_drops_unsigned_message(self):
        self.plugin.sc.getPosts.return_value = [{
            'text': json.dumps({'typ': 'Cmd', 'cmd': '!status', 'args': ''}),
        }]
        self.plugin.manage_command = MagicMock()
        self.plugin.managePosts()

        self.plugin.manage_command.assert_not_called()

    def _configure_signing_peer(self, directory, own_id='bot1', peer_keys=None):
        key_path = os.path.join(directory, f'{own_id}_key.pem')
        self.plugin.config.update({
            'bot_id': own_id,
            'priv_key_path': key_path,
        })
        private_key = self.plugin._load_private_key()
        public_key = base64.b64encode(
            private_key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        ).decode('ascii')
        keys = {own_id: public_key}
        if peer_keys:
            keys.update(peer_keys)
        self.plugin._load_peer_keys = MagicMock(return_value=keys)
        return private_key

    def _sign_with_custom_fields(self, private_key, payload):
        message = dict(payload)
        if message.get('typ') == 'Cmd' and (
            'ttl' not in message or 'trace' not in message
        ):
            message['ttl'] = 3
            message['trace'] = [message.get('sender', 'peer')]
        encoded = json.dumps(message, sort_keys=True).encode('utf-8')
        message['sig'] = base64.b64encode(private_key.sign(encoded)).decode('ascii')
        return json.dumps(message)

    def test_sign_envelope_includes_unix_ts_and_unique_nonces(self):
        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')
            with patch('errForward.time.time', return_value=1700000123.9):
                first = json.loads(self.plugin._sign_envelope({'typ': 'Cmd', 'cmd': '!status'}))
                second = json.loads(self.plugin._sign_envelope({'typ': 'Cmd', 'cmd': '!status'}))

            self.assertEqual(first['ts'], 1700000123)
            self.assertTrue(first.get('nonce'))
            self.assertTrue(second.get('nonce'))
            self.assertNotEqual(first['nonce'], second['nonce'])

    def test_manage_posts_rejects_replayed_command_nonce(self):
        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')
            self.plugin.manage_command = MagicMock()
            self.plugin.log.warning = MagicMock()

            signed_cmd = self.plugin._sign_envelope({
                'typ': 'Cmd',
                'cmd': '!status',
                'args': '',
                'frm': '@alice:test.org',
            })
            self.plugin.sc.getPosts.return_value = [
                {'ts': '100.1', 'text': signed_cmd},
                {'ts': '100.2', 'text': signed_cmd},
            ]

            self.plugin.managePosts()

            self.assertEqual(self.plugin.manage_command.call_count, 1)
            self.assertTrue(any(
                'replay_rejected' in call.args[0] and 'duplicate_nonce' in call.args[0]
                for call in self.plugin.log.warning.call_args_list
            ))

    def test_manage_posts_drops_stale_peer_command_without_deleting_peer_post(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519
        peer_priv = ed25519.Ed25519PrivateKey.generate()
        peer_pub = base64.b64encode(
            peer_priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        ).decode('ascii')

        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1', peer_keys={'bot2': peer_pub})
            self.plugin.manage_command = MagicMock()
            self.plugin.log.warning = MagicMock()

            stale_cmd = self._sign_with_custom_fields(peer_priv, {
                'ver': 1,
                'ts': 1000,
                'nonce': 'peer-nonce-1',
                'sender': 'bot2',
                'typ': 'Cmd',
                'cmd': '!status',
                'args': '',
            })
            self.plugin.sc.getPosts.return_value = [{'ts': '200.1', 'text': stale_cmd}]

            with patch('errForward.time.time', return_value=1400):
                self.plugin.managePosts()

            self.plugin.manage_command.assert_not_called()
            self.plugin.sc.deletePostId.assert_not_called()
            self.assertTrue(any(
                'replay_rejected' in call.args[0] and 'stale_timestamp' in call.args[0]
                for call in self.plugin.log.warning.call_args_list
            ))

    def test_manage_posts_allows_delayed_reply_within_reply_window_and_rejects_expired(self):
        with tempfile.TemporaryDirectory() as directory:
            priv = self._configure_signing_peer(directory, own_id='bot1')
            self.plugin.manage_reply = MagicMock()

            delayed_rep = self._sign_with_custom_fields(priv, {
                'ver': 1,
                'ts': 10000,
                'nonce': 'rep-nonce-1',
                'sender': 'bot1',
                'typ': 'Rep',
                'cmd': 'status',
                'args': 'ok',
                'frm': '@alice:test.org',
            })
            expired_rep = self._sign_with_custom_fields(priv, {
                'ver': 1,
                'ts': 5000,
                'nonce': 'rep-nonce-2',
                'sender': 'bot1',
                'typ': 'Rep',
                'cmd': 'status',
                'args': 'old',
                'frm': '@alice:test.org',
            })
            # At t=10900: delayed_rep is 900s old (>300s Cmd window, <3600s Rep window);
            # expired_rep is 5900s old (>3600s Rep window).
            self.plugin.sc.getPosts.return_value = [
                {'ts': '300.1', 'text': delayed_rep},
                {'ts': '300.2', 'text': delayed_rep},
                {'ts': '300.3', 'text': expired_rep},
            ]

            with patch('errForward.time.time', return_value=10900):
                self.plugin.managePosts()

            self.assertEqual(self.plugin.manage_reply.call_count, 1)
            self.assertEqual(self.plugin.manage_reply.call_args.args[0]['nonce'], 'rep-nonce-1')

    def test_manage_posts_cleans_up_expired_own_command_and_notifies_once(self):
        with tempfile.TemporaryDirectory() as directory:
            priv = self._configure_signing_peer(directory, own_id='bot1')
            sent_messages = []
            self.plugin.send = lambda to, text: sent_messages.append((str(to), text))
            self.plugin.manage_command = MagicMock()

            expired_own_cmd = self._sign_with_custom_fields(priv, {
                'ver': 1,
                'ts': 1000,
                'nonce': 'own-nonce-1',
                'req_id': 'req-1',
                'sender': 'bot1',
                'typ': 'Cmd',
                'cmd': '!status',
                'args': '',
                'reply_to': '@alice:test.org',
                'frm': '@alice:test.org',
            })
            self.plugin.sc.getPosts.return_value = [{'ts': '400.1', 'text': expired_own_cmd}]

            with patch('errForward.time.time', return_value=1400):
                self.plugin.managePosts()
                self.plugin.managePosts()

            self.plugin.manage_command.assert_not_called()
            self.assertEqual(self.plugin.sc.deletePostId.call_count, 2)
            self.plugin.sc.deletePostId.assert_called_with('400.1')
            self.assertEqual(len(sent_messages), 1)
            self.assertEqual(sent_messages[0][0], '@alice:test.org')
            self.assertIn('timed out', sent_messages[0][1])

    def test_manage_posts_skips_timeout_notice_when_reply_already_received(self):
        with tempfile.TemporaryDirectory() as directory:
            priv = self._configure_signing_peer(directory, own_id='bot1')
            sent_messages = []
            self.plugin.send = lambda to, text: sent_messages.append((str(to), text))
            self.plugin._register_pending_request(
                'req-answered',
                '@alice:test.org',
            )

            reply_post = self._sign_with_custom_fields(priv, {
                'ver': 1,
                'ts': 1350,
                'nonce': 'rep-nonce-answered',
                'req_id': 'req-answered',
                'sender': 'bot1',
                'typ': 'Rep',
                'userName': self.plugin.user_name,
                'userHost': self.plugin.user_host,
                'reply_to': '@alice:test.org',
                'frm': '@alice:test.org',
                'cmd': 'status',
                'args': 'healthy',
            })
            expired_own_cmd = self._sign_with_custom_fields(priv, {
                'ver': 1,
                'ts': 1000,
                'nonce': 'own-nonce-answered',
                'req_id': 'req-answered',
                'sender': 'bot1',
                'typ': 'Cmd',
                'cmd': '!status',
                'args': '',
                'reply_to': '@alice:test.org',
                'frm': '@alice:test.org',
            })
            self.plugin.sc.getPosts.return_value = [
                {'ts': '500.1', 'text': reply_post},
                {'ts': '500.2', 'text': expired_own_cmd},
            ]

            with patch('errForward.time.time', return_value=1400):
                self.plugin.managePosts()

            # Only the actual reply is sent, no duplicate timeout notice
            self.assertEqual(sent_messages, [('@alice:test.org', 'healthy')])
            self.assertEqual(
                [call.args[0] for call in self.plugin.sc.deletePostId.call_args_list],
                ['500.1', '500.2'],
            )

    def test_manage_posts_cleans_up_expired_own_command_without_own_key_in_peer_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            key_path = os.path.join(directory, 'bot1_key.pem')
            peer_keys_path = os.path.join(directory, 'peer_keys.json')
            with open(peer_keys_path, 'w') as f:
                json.dump({}, f)

            self.plugin.config.update({
                'bot_id': 'bot1',
                'priv_key_path': key_path,
            })
            private_key = self.plugin._load_private_key()

            sent_messages = []
            self.plugin.send = lambda to, text: sent_messages.append((str(to), text))
            self.plugin.manage_command = MagicMock()
            self.plugin.log.warning = MagicMock()

            expired_own_cmd = self._sign_with_custom_fields(private_key, {
                'ver': 1,
                'ts': 1000,
                'nonce': 'own-nonce-no-peer-key',
                'req_id': 'req-no-peer-key',
                'sender': 'bot1',
                'typ': 'Cmd',
                'cmd': '!status',
                'args': '',
                'reply_to': '@alice:test.org',
                'frm': '@alice:test.org',
            })
            self.plugin.sc.getPosts.return_value = [{'ts': '600.1', 'text': expired_own_cmd}]

            with patch('errForward.PEER_KEYS_FILE', peer_keys_path), \
                 patch('errForward.time.time', return_value=1400):
                self.plugin.managePosts()

            self.plugin.manage_command.assert_not_called()
            self.plugin.sc.deletePostId.assert_called_once_with('600.1')
            self.assertEqual(len(sent_messages), 1)
            self.assertEqual(sent_messages[0][0], '@alice:test.org')
            self.assertIn('timed out', sent_messages[0][1])
            self.assertTrue(any(
                'expired_command_cleaned' in call.args[0]
                for call in self.plugin.log.warning.call_args_list
            ))

    def test_manage_posts_stores_unknown_key_as_enrollment_candidate(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519
        peer_priv = ed25519.Ed25519PrivateKey.generate()
        peer_pub = base64.b64encode(
            peer_priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        ).decode('ascii')

        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')
            self.plugin.config['security_level'] = 'enrollment'
            saved_candidates = {}
            self.plugin._load_peer_keys = MagicMock(return_value={})
            self.plugin._load_peer_key_candidates = MagicMock(return_value={})
            self.plugin._save_peer_key_candidates = MagicMock(
                side_effect=lambda k: saved_candidates.update(k)
            )

            old_announce = self._sign_with_custom_fields(peer_priv, {
                'ver': 1,
                'ts': 100,
                'nonce': 'announce-old',
                'sender': 'bot2',
                'typ': 'KeyAnnounce',
                'pubkey': peer_pub,
            })
            self.plugin.sc.getPosts.return_value = [{'ts': '600.1', 'text': old_announce}]

            with patch('errForward.time.time', return_value=50000):
                self.plugin.managePosts()

            self.assertEqual(saved_candidates.get('bot2'), peer_pub)

    def test_approve_peer_requires_matching_fingerprint(self):
        peer_pub = 'AQIDBAUGBwgJCgsMDQ4PEA=='
        self.plugin._load_peer_key_candidates = MagicMock(
            return_value={'bot2': peer_pub}
        )
        self.plugin._load_peer_keys = MagicMock(return_value={})
        self.plugin._save_peer_keys = MagicMock()
        self.plugin._save_peer_key_candidates = MagicMock()

        result = list(self.plugin.approve_peer(None, ['bot2', '00:11']))

        self.assertEqual(result, ['Fingerprint mismatch for bot2.'])
        self.plugin._save_peer_keys.assert_not_called()

    def test_approve_peer_moves_candidate_to_approved_keys(self):
        peer_pub = 'AQIDBAUGBwgJCgsMDQ4PEA=='
        fingerprint = self.plugin._key_fingerprint(peer_pub)
        candidates = {'bot2': peer_pub}
        approved = {}
        self.plugin._load_peer_key_candidates = MagicMock(return_value=candidates)
        self.plugin._load_peer_keys = MagicMock(return_value={})
        self.plugin._save_peer_keys = MagicMock(
            side_effect=lambda keys: approved.update(keys)
        )
        self.plugin._save_peer_key_candidates = MagicMock()

        result = list(self.plugin.approve_peer(None, ['bot2', fingerprint]))

        self.assertEqual(result, ['Approved peer key for bot2.'])
        self.assertEqual(approved, {'bot2': peer_pub})
        self.assertEqual(candidates, {})

    def test_rotate_peer_replaces_approved_key_after_fingerprint_approval(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        old_priv = ed25519.Ed25519PrivateKey.generate()
        new_priv = ed25519.Ed25519PrivateKey.generate()
        old_pub = base64.b64encode(old_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )).decode('ascii')
        new_pub = base64.b64encode(new_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )).decode('ascii')
        payload = {
            'ver': 1,
            'ts': 100,
            'nonce': 'rotation',
            'sender': 'bot2',
            'typ': 'KeyAnnounce',
            'pubkey': new_pub,
        }
        previous_signature = base64.b64encode(old_priv.sign(
            json.dumps(payload, sort_keys=True).encode('utf-8')
        )).decode('ascii')
        fingerprint = self.plugin._key_fingerprint(new_pub)
        candidates = {
            'bot2': {
                'pubkey': new_pub,
                'payload': payload,
                'prev_sig': previous_signature,
            }
        }
        approved = {'bot2': old_pub}
        self.plugin._load_peer_key_candidates = MagicMock(
            return_value=candidates
        )
        self.plugin._load_peer_keys = MagicMock(return_value=approved)
        self.plugin._save_peer_keys = MagicMock(
            side_effect=lambda keys: approved.update(keys)
        )
        self.plugin._save_peer_key_candidates = MagicMock()

        result = list(self.plugin.rotate_peer(None, ['bot2', fingerprint]))

        self.assertEqual(result, ['Rotated peer key for bot2.'])
        self.assertEqual(approved, {'bot2': new_pub})
        self.assertEqual(candidates, {})

    def test_enrollment_captures_changed_key_as_rotation_candidate(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        old_priv = ed25519.Ed25519PrivateKey.generate()
        new_priv = ed25519.Ed25519PrivateKey.generate()
        new_pub = base64.b64encode(
            new_priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        ).decode('ascii')
        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')
            self.plugin.config['security_level'] = 'enrollment'
            old_pub = base64.b64encode(
                old_priv.public_key().public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                )
            ).decode('ascii')
            self.plugin._load_peer_keys = MagicMock(
                return_value={'bot2': old_pub}
            )
            candidates = {}
            self.plugin._load_peer_key_candidates = MagicMock(return_value={})
            self.plugin._save_peer_key_candidates = MagicMock(
                side_effect=lambda keys: candidates.update(keys)
            )
            payload = {
                'ver': 1,
                'ts': 100,
                'nonce': 'rotation-candidate',
                'sender': 'bot2',
                'typ': 'KeyAnnounce',
                'pubkey': new_pub,
            }
            announcement = json.loads(self._sign_with_custom_fields(new_priv, payload))
            announcement['prev_sig'] = base64.b64encode(old_priv.sign(
                json.dumps(payload, sort_keys=True).encode('utf-8')
            )).decode('ascii')
            announcement.pop('sig')
            announcement['sig'] = base64.b64encode(new_priv.sign(
                json.dumps(announcement, sort_keys=True).encode('utf-8')
            )).decode('ascii')
            self.plugin.sc.getPosts.return_value = [
                {'ts': 'rotation-1', 'text': json.dumps(announcement)}
            ]

            self.plugin.managePosts()

            self.assertEqual(candidates['bot2']['pubkey'], new_pub)

    def test_enrollment_captures_rotation_candidate_with_slack_linked_userhost(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        old_priv = ed25519.Ed25519PrivateKey.generate()
        new_priv = ed25519.Ed25519PrivateKey.generate()
        new_pub = base64.b64encode(
            new_priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        ).decode('ascii')
        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')
            self.plugin.config['security_level'] = 'enrollment'
            old_pub = base64.b64encode(
                old_priv.public_key().public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                )
            ).decode('ascii')
            approved = {'bot2': old_pub}
            self.plugin._load_peer_keys = MagicMock(return_value=approved)
            self.plugin._save_peer_keys = MagicMock(
                side_effect=lambda keys: approved.update(keys)
            )
            candidates = {}
            self.plugin._load_peer_key_candidates = MagicMock(
                side_effect=lambda: dict(candidates)
            )
            self.plugin._save_peer_key_candidates = MagicMock(
                side_effect=lambda keys: candidates.clear() or candidates.update(keys)
            )
            payload = {
                'ver': 1,
                'ts': 100,
                'nonce': 'rotation-slack-host',
                'sender': 'bot2',
                'userHost': 'elmundoesimperfecto.com',
                'typ': 'KeyAnnounce',
                'pubkey': new_pub,
            }
            announcement = json.loads(self._sign_with_custom_fields(new_priv, payload))
            announcement['prev_sig'] = base64.b64encode(old_priv.sign(
                json.dumps(payload, sort_keys=True).encode('utf-8')
            )).decode('ascii')
            announcement.pop('sig')
            announcement['sig'] = base64.b64encode(new_priv.sign(
                json.dumps(announcement, sort_keys=True).encode('utf-8')
            )).decode('ascii')
            # Simulate Slack auto-linking userHost in the posted channel message
            announcement['userHost'] = '<http://elmundoesimperfecto.com|elmundoesimperfecto.com>'
            self.plugin.sc.getPosts.return_value = [
                {'ts': 'rotation-slack-1', 'text': json.dumps(announcement)}
            ]

            self.plugin.managePosts()

            self.assertIn('bot2', candidates)
            self.assertEqual(candidates['bot2']['pubkey'], new_pub)
            self.assertEqual(
                candidates['bot2']['payload']['userHost'],
                'elmundoesimperfecto.com',
            )

            fingerprint = self.plugin._key_fingerprint(new_pub)
            result = list(self.plugin.rotate_peer(None, ['bot2', fingerprint]))
            self.assertEqual(result, ['Rotated peer key for bot2.'])
            self.assertEqual(approved['bot2'], new_pub)

    def test_enrollment_rejects_changed_key_without_previous_signature(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        old_priv = ed25519.Ed25519PrivateKey.generate()
        new_priv = ed25519.Ed25519PrivateKey.generate()
        old_pub = base64.b64encode(old_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )).decode('ascii')
        new_pub = base64.b64encode(new_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )).decode('ascii')
        self.plugin.config['security_level'] = 'enrollment'
        self.plugin._load_peer_keys = MagicMock(
            return_value={'bot2': old_pub}
        )
        self.plugin._load_peer_key_candidates = MagicMock(return_value={})
        self.plugin._save_peer_key_candidates = MagicMock()
        announcement = self._sign_with_custom_fields(new_priv, {
            'ver': 1,
            'ts': 100,
            'nonce': 'missing-previous-signature',
            'sender': 'bot2',
            'typ': 'KeyAnnounce',
            'pubkey': new_pub,
        })

        self.assertFalse(
            self.plugin._capture_key_announce_candidate(announcement)
        )
        self.plugin._save_peer_key_candidates.assert_not_called()

    def test_strict_mode_rejects_unknown_key_announce(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        peer_priv = ed25519.Ed25519PrivateKey.generate()
        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')
            self.plugin._load_peer_keys = MagicMock(return_value={})
            self.plugin._save_peer_keys = MagicMock()
            announce = self._sign_with_custom_fields(peer_priv, {
                'ver': 1,
                'ts': 100,
                'nonce': 'strict-unknown',
                'sender': 'bot2',
                'typ': 'KeyAnnounce',
                'pubkey': base64.b64encode(
                    peer_priv.public_key().public_bytes(
                        encoding=serialization.Encoding.Raw,
                        format=serialization.PublicFormat.Raw,
                    )
                ).decode('ascii'),
            })
            self.plugin.sc.getPosts.return_value = [{'ts': 'strict-1', 'text': announce}]

            self.plugin.managePosts()

            self.plugin._save_peer_keys.assert_not_called()

    def test_enrollment_mode_does_not_overwrite_existing_key(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        peer_priv = ed25519.Ed25519PrivateKey.generate()
        peer_pub = base64.b64encode(
            peer_priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        ).decode('ascii')

        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')
            self.plugin.config['security_level'] = 'enrollment'
            self.plugin._load_peer_keys = MagicMock(
                return_value={'bot2': peer_pub}
            )
            self.plugin._save_peer_keys = MagicMock()
            announce = self._sign_with_custom_fields(peer_priv, {
                'ver': 1,
                'ts': 100,
                'nonce': 'duplicate-key',
                'sender': 'bot2',
                'typ': 'KeyAnnounce',
                'pubkey': peer_pub,
            })
            self.plugin.sc.getPosts.return_value = [{'ts': 'duplicate-1', 'text': announce}]

            self.plugin.managePosts()

            self.plugin._save_peer_keys.assert_not_called()

    def test_permissive_rejects_stale_and_replayed_key_announce(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        old_priv = ed25519.Ed25519PrivateKey.generate()
        new_priv = ed25519.Ed25519PrivateKey.generate()
        old_pub = base64.b64encode(old_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )).decode('ascii')
        new_pub = base64.b64encode(new_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )).decode('ascii')

        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')
            self.plugin.config['security_level'] = 'permissive'
            peer_keys = {'bot2': new_pub}
            self.plugin._load_peer_keys = MagicMock(side_effect=lambda: dict(peer_keys))
            self.plugin._save_peer_keys = MagicMock(
                side_effect=lambda updated: peer_keys.clear() or peer_keys.update(updated)
            )
            self.plugin.log.warning = MagicMock()

            stale_old_announce = self._sign_with_custom_fields(old_priv, {
                'ver': 1,
                'ts': 100,
                'nonce': 'old-key-announce',
                'sender': 'bot2',
                'typ': 'KeyAnnounce',
                'pubkey': old_pub,
            })
            fresh_announce = self._sign_with_custom_fields(old_priv, {
                'ver': 1,
                'ts': 10000,
                'nonce': 'fresh-key-nonce',
                'sender': 'bot2',
                'typ': 'KeyAnnounce',
                'pubkey': old_pub,
            })
            replay_same_nonce_new_key = self._sign_with_custom_fields(new_priv, {
                'ver': 1,
                'ts': 10050,
                'nonce': 'fresh-key-nonce',
                'sender': 'bot2',
                'typ': 'KeyAnnounce',
                'pubkey': new_pub,
            })

            with patch('errForward.time.time', return_value=10050):
                # Stale KeyAnnounce must not downgrade bot2 back to old_pub
                self.plugin.sc.getPosts.return_value = [{'ts': 'k1', 'text': stale_old_announce}]
                self.plugin.managePosts()
                self.assertEqual(peer_keys['bot2'], new_pub)

                # Fresh KeyAnnounce updates key and records nonce
                self.plugin.sc.getPosts.return_value = [{'ts': 'k2', 'text': fresh_announce}]
                self.plugin.managePosts()
                self.assertEqual(peer_keys['bot2'], old_pub)

                # Reusing the same nonce for a different key must be rejected
                self.plugin.sc.getPosts.return_value = [{'ts': 'k3', 'text': replay_same_nonce_new_key}]
                self.plugin.managePosts()
                self.assertEqual(peer_keys['bot2'], old_pub)

            self.assertTrue(any(
                'replay_rejected' in call.args[0] and 'duplicate_nonce' in call.args[0]
                for call in self.plugin.log.warning.call_args_list
            ))

    def test_enrollment_rejects_replayed_key_announce_nonce_after_approval(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        peer_priv = ed25519.Ed25519PrivateKey.generate()
        peer_pub = base64.b64encode(peer_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )).decode('ascii')

        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')
            self.plugin.config['security_level'] = 'enrollment'
            candidates = {}
            self.plugin._load_peer_keys = MagicMock(return_value={})
            self.plugin._load_peer_key_candidates = MagicMock(
                side_effect=lambda: dict(candidates)
            )
            self.plugin._save_peer_key_candidates = MagicMock(
                side_effect=lambda updated: candidates.clear() or candidates.update(updated)
            )

            announce = self._sign_with_custom_fields(peer_priv, {
                'ver': 1,
                'ts': 1000,
                'nonce': 'enroll-nonce-1',
                'sender': 'bot2',
                'typ': 'KeyAnnounce',
                'pubkey': peer_pub,
            })

            with patch('errForward.time.time', return_value=1010):
                self.plugin.sc.getPosts.return_value = [{'ts': 'e1', 'text': announce}]
                self.plugin.managePosts()
                self.assertEqual(candidates.get('bot2'), peer_pub)

                # Simulate admin removing/approving candidate, then replay of same KeyAnnounce
                candidates.clear()
                self.plugin.managePosts()
                self.assertNotIn('bot2', candidates)

    def test_self_signed_key_announce_cannot_spoof_own_bot_id(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        attacker_priv = ed25519.Ed25519PrivateKey.generate()
        attacker_pub = base64.b64encode(attacker_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )).decode('ascii')

        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')
            self.plugin.config['security_level'] = 'permissive'
            spoofed = self._sign_with_custom_fields(attacker_priv, {
                'ver': 1,
                'ts': 1000,
                'nonce': 'spoof-own',
                'sender': 'bot1',
                'typ': 'KeyAnnounce',
                'pubkey': attacker_pub,
            })
            _, verified, is_signed = self.plugin._try_verify_envelope(spoofed)
            self.assertTrue(is_signed)
            self.assertFalse(verified)

    def test_check_configuration_validates(self):
        full_cfg = self.plugin.get_configuration_template()
        self.assertIn('module', full_cfg)
        self.assertIn('id_post_override', full_cfg)
        self.assertIn('user_name', full_cfg)
        self.assertIn('user_host', full_cfg)
        self.assertIn('bot_id', full_cfg)
        self.assertIn('priv_key_path', full_cfg)
        full_cfg['channel'] = 'custom-channel'
        self.plugin.check_configuration(full_cfg)
        # Minimal configuration with just 'channel' should also be accepted
        self.plugin.check_configuration({'channel': 'general'})
        from errbot import ValidationException
        with self.assertRaises(ValidationException):
            bad_cfg = dict(full_cfg)
            bad_cfg['channel'] = ''
            self.plugin.check_configuration(bad_cfg)

    def test_check_configuration_accepts_optional_keys(self):
        cfg = {
            'channel': 'general',
            'bot_id': 'bot1',
            'priv_key_path': '/tmp/test_key.pem',
            'announce_ip': True,
        }
        # Should not raise ValidationException
        self.plugin.check_configuration(cfg)

    def test_check_configuration_rejects_unknown_keys_and_suggests_typos(self):
        from errbot import ValidationException

        with self.assertRaises(ValidationException) as ctx:
            self.plugin.check_configuration({'security-level': 'permissive'})

        self.assertIn('security-level', str(ctx.exception))
        self.assertIn('security_level', str(ctx.exception))

        # Stale unknown keys already present on self.config should be pruned on configure()
        self.plugin.config['security-level'] = 'permissive'
        self.plugin.check_configuration({'security_level': 'enrollment'})
        self.plugin.configure({'security_level': 'enrollment'})
        self.assertNotIn('security-level', self.plugin.config)
        self.assertEqual(self.plugin.config['security_level'], 'enrollment')

    def test_configure_merges_partial_updates_with_existing_without_template_bloat(self):
        from errbot import ValidationException

        plugin = ErrForward(self.bot)
        plugin.config = None
        plugin._name = 'ErrForward'
        plugin_manager = MagicMock()
        self.bot.plugin_manager = plugin_manager

        with self.assertRaises(ValidationException):
            plugin.check_configuration({'security_level': 'enrollment'})

        initial = {'channel': 'ops', 'bot_id': 'my-bot', 'forward_permissions': {'peer1': ['status']}}
        plugin.check_configuration(initial)
        plugin.configure(initial)

        self.assertEqual(plugin.config, initial)
        self.assertEqual(plugin._get_security_level(), 'strict')

        # Partial update of only 2 keys must retain prior custom settings without adding template defaults
        partial = {'security_level': 'enrollment', 'announce_ip': True}
        plugin.check_configuration(partial)
        plugin.configure(partial)

        self.assertEqual(
            plugin.config,
            {
                'channel': 'ops',
                'bot_id': 'my-bot',
                'forward_permissions': {'peer1': ['status']},
                'security_level': 'enrollment',
                'announce_ip': True,
            },
        )
        plugin_manager.set_plugin_configuration.assert_called_with('ErrForward', dict(plugin.config))

    def test_configure_none_leaves_plugin_unconfigured(self):
        plugin = ErrForward(self.bot)
        plugin.configure(None)
        self.assertIsNone(plugin.config)

    def test_check_configuration_validates_partial_field_types(self):
        from errbot import ValidationException

        self.plugin.config = {'channel': 'ops', 'security_level': 'strict'}
        self.plugin.check_configuration({'announce_ip': True})

        for bad_update in (
            None,
            {'channel': '   '},
            {'security_level': 'bad'},
            {'forward_permissions': ['not-a-dict']},
            {'announce_ip': 'true'},
            {'replay_window_sec': 0},
            {'reply_replay_window_sec': True},
        ):
            with self.subTest(bad_update=bad_update):
                with self.assertRaises(ValidationException):
                    self.plugin.check_configuration(bad_update)

    def test_default_key_path_and_loading(self):
        default_path = self.plugin._get_default_key_path()
        self.assertTrue(len(default_path) > 0)
        self.assertTrue(default_path.endswith('.pem'))
        key = self.plugin._load_private_key()
        self.assertIsNotNone(key)

    def test_get_data_dir_requires_existing_bot_data_dir(self):
        delattr(self.bot.bot_config, 'BOT_DATA_DIR')
        with self.assertRaises(RuntimeError):
            self.plugin._get_data_dir()

        self.bot.bot_config.BOT_DATA_DIR = os.path.join(self.data_dir.name, 'missing')
        with self.assertRaises(RuntimeError):
            self.plugin._get_data_dir()



    def test_manage_command_split_args_with_space(self):
        """
        When the target command is decorated with split_args_with=' ',
        manage_command must pass a split list to the method (mirroring errbot core).
        This was the root cause of .fw ,list c0 returning 0 results.
        """
        received_args = []

        def dummy_list(mess, args):
            received_args.append(args)
            return f"list received: {args!r}"

        # Mimic @botcmd(split_args_with=' ')
        dummy_list._err_command_split_args_with = ' '
        dummy_list._err_command_template = None

        self.bot.all_commands['list'] = dummy_list
        self.plugin.config['forward_permissions'] = {'bot1': ['list']}

        msg_e = {
            'typ': 'Cmd',
            'cmd': '!list',
            'args': urllib.parse.quote('c0'),
            'frm': '@sender:test.org',
            'sender': 'bot1',
            'userName': 'peer',
            'userHost': 'peerhost',
        }
        self.plugin.manageCommand('test-channel', msg_e, {'ts': '1111.0001'})

        self.assertEqual(len(received_args), 1)
        # Must be a list, not the raw string
        self.assertIsInstance(received_args[0], list)
        self.assertEqual(received_args[0], ['c0'])

    def test_manage_command_split_args_with_none(self):
        """
        When the target command is decorated with split_args_with=None,
        manage_command must split on whitespace (same as str.split()).
        """
        received_args = []

        def dummy_search(mess, args):
            received_args.append(args)
            return f"search: {args!r}"

        dummy_search._err_command_split_args_with = None
        dummy_search._err_command_template = None

        self.bot.all_commands['search'] = dummy_search
        self.plugin.config['forward_permissions'] = {'bot1': ['search']}

        msg_e = {
            'typ': 'Cmd',
            'cmd': '!search',
            'args': urllib.parse.quote('foo bar baz'),
            'frm': '@sender:test.org',
            'sender': 'bot1',
            'userName': 'peer',
            'userHost': 'peerhost',
        }
        self.plugin.manageCommand('test-channel', msg_e, {'ts': '1111.0002'})

        self.assertEqual(len(received_args), 1)
        self.assertIsInstance(received_args[0], list)
        self.assertEqual(received_args[0], ['foo', 'bar', 'baz'])

    def test_manage_command_no_split_args_with_keeps_string(self):
        """
        When the target command has the default split_args_with="" (no splitting),
        manage_command must pass the raw string unchanged.
        """
        received_args = []

        def dummy_echo(mess, args):
            received_args.append(args)
            return f"echo: {args}"

        dummy_echo._err_command_split_args_with = ""   # default: no splitting
        dummy_echo._err_command_template = None

        self.bot.all_commands['echo'] = dummy_echo
        self.plugin.config['forward_permissions'] = {'bot1': ['echo']}

        msg_e = {
            'typ': 'Cmd',
            'cmd': '!echo',
            'args': urllib.parse.quote('hello world'),
            'frm': '@sender:test.org',
            'sender': 'bot1',
            'userName': 'peer',
            'userHost': 'peerhost',
        }
        self.plugin.manageCommand('test-channel', msg_e, {'ts': '1111.0003'})

        self.assertEqual(len(received_args), 1)
        self.assertIsInstance(received_args[0], str)
        self.assertEqual(received_args[0], 'hello world')

    def test_get_bot_id(self):
        # 1. Config override
        self.plugin.config = {'bot_id': 'custom_bot'}
        self.assertEqual(self.plugin._get_bot_id(), 'custom_bot')

        # 2. Generate and persist an opaque ID when no override is configured
        self.plugin.config = {}
        self.plugin.user_name = 'alice'
        self.plugin.user_host = 'example.org'
        bot_id = self.plugin._get_bot_id()
        self.assertRegex(bot_id, r'^ef-[0-9a-f]{32}$')
        with open(
            os.path.join(self.data_dir.name, 'errforward_bot_id'),
            encoding='ascii',
        ) as f:
            self.assertEqual(bot_id, f.read().strip())

        # 3. A new plugin instance reuses the persisted ID
        restarted = ErrForward(self.bot)
        restarted.config = {}
        self.assertEqual(restarted._get_bot_id(), bot_id)

    def test_normalize_sender(self):
        normalize = self.plugin._normalize_sender
        # Plain sender unchanged
        self.assertEqual(normalize('ftricas::raspberrypi'), 'ftricas::raspberrypi')
        # Slack-mangled host portion in bot_id
        self.assertEqual(
            normalize('ftricas::<http://elmundoesimperfecto.com|elmundoesimperfecto.com>'),
            'ftricas::elmundoesimperfecto.com'
        )
        # No :: separator – returned as-is
        self.assertEqual(normalize('ftricas'), 'ftricas')
        # Empty string
        self.assertEqual(normalize(''), '')


    def test_normalize_user_host(self):
        norm = self.plugin._normalize_user_host
        # plain host stays the same
        self.assertEqual(norm('example.com'), 'example.com')
        # Slack markup with display part
        self.assertEqual(norm('<http://example.com|example.com>'), 'example.com')
        # Protocol stripped by default
        self.assertEqual(norm('http://example.com'), 'example.com')
        # Protocol kept when flag is True
        self.assertEqual(norm('http://example.com', keep_protocol=True), 'http://example.com')
        # Angle brackets without display, just URL
        self.assertEqual(norm('<https://example.com>'), 'example.com')
        # Mixed case: keep_protocol=True should retain display without protocol stripping
        self.assertEqual(norm('<http://example.com|example.com>', keep_protocol=True), 'example.com')

    def test_cleanup_own_startup_posts_deletes_only_own_startup_and_key_announce(self):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        self.plugin.user_name = 'alice'
        self.plugin.user_host = 'example.org'
        self.plugin.id_post = 'ts'

        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')
            peer_priv = ed25519.Ed25519PrivateKey.generate()

            own_hello_dict = json.loads(self.plugin._sign_envelope({
                'typ': 'Msg',
                'userName': 'alice',
                'userHost': 'example.org',
                'args': "Bot 'bot1' online. Commands [!].",
            }))
            own_hello_dict['userHost'] = '<http://example.org|example.org>'
            own_hello = json.dumps(own_hello_dict)
            own_signed_msg = self.plugin._sign_envelope({
                'typ': 'Msg',
                'userName': 'alice',
                'userHost': 'example.org',
            })
            own_key_announce = self.plugin._sign_envelope({
                'typ': 'KeyAnnounce',
                'pubkey': 'abc',
            })
            forged_unsigned_hello = json.dumps({
                'typ': 'Msg',
                'userName': 'alice',
                'userHost': 'example.org',
                'sender': 'bot1',
                'args': "Bot 'bot1' online. Commands [!].",
            })
            forged_bad_sig_key_announce = self._sign_with_custom_fields(peer_priv, {
                'typ': 'KeyAnnounce',
                'sender': 'bot1',
                'pubkey': 'forged',
                'ver': 1,
                'ts': 10,
                'nonce': 'forged-1',
            })
            peer_hello = json.dumps({
                'typ': 'Msg',
                'userName': 'bob',
                'userHost': 'other.org',
                'args': "Bot 'bot2' online. Commands [!].",
            })
            peer_key_announce = json.dumps({
                'typ': 'KeyAnnounce',
                'sender': 'bob::other.org',
                'pubkey': 'xyz',
                'ver': 1,
                'ts': 11,
                'sig': 'dummy',
            })
            pending_cmd = self.plugin._sign_envelope({
                'typ': 'Cmd',
                'userName': 'alice',
                'userHost': 'example.org',
                'cmd': '!status',
                'args': '',
            })
            pending_rep = self.plugin._sign_envelope({
                'typ': 'Rep',
                'userName': 'alice',
                'userHost': 'example.org',
                'args': 'ok',
            })
            human_msg = 'just chatting in the channel'

            posts = [
                {'ts': '1', 'text': own_hello},
                {'ts': '2', 'text': own_signed_msg},
                {'ts': '3', 'text': own_key_announce},
                {'ts': '4', 'text': peer_hello},
                {'ts': '5', 'text': peer_key_announce},
                {'ts': '6', 'text': pending_cmd},
                {'ts': '7', 'text': pending_rep},
                {'ts': '8', 'text': human_msg},
                {'ts': '9', 'text': forged_unsigned_hello},
                {'ts': '10', 'text': forged_bad_sig_key_announce},
            ]

            self.plugin.sc = MagicMock()
            self.plugin.sc.getPosts.return_value = posts

            deleted = self.plugin._cleanup_own_startup_posts()

            self.assertEqual(deleted, 3)
            self.assertEqual(
                [call.args[0] for call in self.plugin.sc.deletePostId.call_args_list],
                ['1', '2', '3'],
            )

    def test_cleanup_own_startup_posts_handles_errors_gracefully(self):
        self.plugin.user_name = 'alice'
        self.plugin.user_host = 'example.org'
        self.plugin.id_post = 'ts'
        self.plugin.sc = MagicMock()
        self.plugin.sc.setPosts.side_effect = RuntimeError('network error')

        with tempfile.TemporaryDirectory() as directory:
            self._configure_signing_peer(directory, own_id='bot1')

            deleted = self.plugin._cleanup_own_startup_posts()
            self.assertEqual(deleted, 0)

            self.plugin.sc.setPosts.side_effect = None
            self.plugin.sc.getPosts.return_value = [
                {'ts': '1', 'text': self.plugin._sign_envelope({'typ': 'Msg', 'userName': 'alice', 'userHost': 'example.org', 'args': "Bot 'bot1' online."})},
                {'ts': '2', 'text': self.plugin._sign_envelope({'typ': 'KeyAnnounce', 'pubkey': 'abc'})},
            ]
            self.plugin.sc.deletePostId.side_effect = [RuntimeError('rate limit'), None]

            deleted = self.plugin._cleanup_own_startup_posts()
            self.assertEqual(deleted, 1)

    def test_activate_rejects_social_client_missing_required_methods(self):
        class IncompleteSocialClient:
            def setUrl(self, url):
                pass

            def setClient(self, client):
                pass

            def setChannel(self, channel):
                pass

            def getChannel(self):
                return 'general'

            def setPosts(self):
                pass

            def getPosts(self):
                return []

            def publishPost(self, text, reply='', chan=''):
                pass

        plugin = ErrForward(self.bot)
        plugin.config = {'channel': 'general', 'module': 'moduleSlack', 'bot_id': 'bot1'}
        plugin.start_poller = MagicMock()
        plugin.log.error = MagicMock()
        plugin.log.warning = MagicMock()
        fake_mod = type('FakeMod', (), {'moduleSlack': IncompleteSocialClient})

        with patch('errForward.importlib.import_module', return_value=fake_mod):
            plugin.activate()

        self.assertIsNone(plugin.sc)
        plugin.start_poller.assert_not_called()
        self.assertTrue(any(
            'missing required social client methods' in call.args[0]
            and 'deletePostId' in call.args[0]
            for call in plugin.log.error.call_args_list
        ))
        self.assertTrue(any(
            'invalid_social_module' in call.args[0]
            for call in plugin.log.warning.call_args_list
        ))

    def test_activate_accepts_social_client_with_required_methods(self):
        class CompleteSocialClient:
            def __init__(self):
                self.channel = None
                self.posts = []
                self.url_arg = None
                self.client_arg = None

            def setUrl(self, url):
                self.url_arg = url

            def setClient(self, client):
                self.client_arg = client

            def setChannel(self, channel):
                self.channel = channel

            def getChannel(self):
                return self.channel

            def setPosts(self):
                pass

            def getPosts(self):
                return self.posts

            def publishPost(self, text, reply='', chan=''):
                self.posts.append({'ts': '1', 'text': text})

            def deletePostId(self, post_id):
                pass

        with tempfile.TemporaryDirectory() as directory:
            plugin = ErrForward(self.bot)
            plugin.config = {
                'channel': 'general',
                'module': 'moduleSlack',
                'bot_id': 'bot1',
                'priv_key_path': os.path.join(directory, 'bot1_key.pem'),
            }
            plugin.start_poller = MagicMock()
            fake_mod = type('FakeMod', (), {'moduleSlack': CompleteSocialClient})

            with patch('errForward.importlib.import_module', return_value=fake_mod):
                plugin.activate()

            self.assertIsInstance(plugin.sc, CompleteSocialClient)
            self.assertEqual(plugin.sc.getChannel(), 'general')
            plugin.start_poller.assert_called_once_with(60, plugin.manage_posts)

if __name__ == '__main__':
    unittest.main()
