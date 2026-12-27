import base64
import importlib.util
import json
import logging
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ERR_FORWARD_PATH = os.path.join(REPO_ROOT, 'errForward.py')


def _load_errforward_module():
    """Load errForward.py with minimal stubs for POSIX/Errbot dependencies."""
    stubs = {}
    if 'pwd' not in sys.modules:
        pwd_mod = types.ModuleType('pwd')
        pwd_mod.getpwuid = lambda uid: ('testuser',)
        stubs['pwd'] = pwd_mod

    errbot_mod = types.ModuleType('errbot')

    class _BotPlugin:
        def __init__(self, bot=None, name=None):
            self._bot = bot
            self.name = name or self.__class__.__name__
            self.config = None
            self.log = logging.getLogger('errforward.test')
            self._storage = {}

        def activate(self):
            return None

        def configure(self, configuration):
            self.config = configuration

        def is_open_storage(self):
            return False

        def get(self, key):
            return self._storage.get(key)

        def __getitem__(self, key):
            return self._storage[key]

        def __setitem__(self, key, value):
            self._storage[key] = value

    def _botcmd(*args, **kwargs):
        def _decorator(func):
            func._err_command = True
            func._err_command_name = kwargs.get('name', func.__name__)
            func._err_command_admin_only = kwargs.get('admin_only', False)
            func._err_command_template = kwargs.get('template')
            return func

        if args and callable(args[0]) and not kwargs:
            return _decorator(args[0])
        return _decorator

    class _ValidationException(Exception):
        pass

    errbot_mod.BotPlugin = _BotPlugin
    errbot_mod.botcmd = _botcmd
    errbot_mod.ValidationException = _ValidationException

    backends_mod = types.ModuleType('errbot.backends')
    base_mod = types.ModuleType('errbot.backends.base')

    class _Message:
        def __init__(self, frm=None, body=''):
            self.frm = frm
            self.body = body
            self.reply_to = None

    base_mod.Message = _Message

    templating_mod = types.ModuleType('errbot.templating')
    templating_mod.tenv = None

    stubs.update({
        'errbot': errbot_mod,
        'errbot.backends': backends_mod,
        'errbot.backends.base': base_mod,
        'errbot.templating': templating_mod,
    })

    spec = importlib.util.spec_from_file_location('errForward_under_test', ERR_FORWARD_PATH)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module, stubs


EF, STUBS = _load_errforward_module()


class _FakeChannelClient:
    def __init__(self, channel='tavern', posts=None):
        self.channel = channel
        self.posts = list(posts or [])
        self.published = []
        self.deleted = []
        self.events = []
        self.fail_publish = False
        self.fail_delete = False
        self.fail_get_channel = False
        self.append_published_to_posts = False
        self._next_post_id = 10000

    def getChannel(self):
        if self.fail_get_channel:
            raise RuntimeError('getChannel failure')
        return self.channel

    def setChannel(self, channel):
        self.channel = channel

    def setPosts(self):
        return None

    def getPosts(self):
        return list(self.posts)

    def publishPost(self, body, extra='', chan=''):
        if self.fail_publish:
            raise RuntimeError('publish failure')
        self.published.append((body, extra, chan))
        self.events.append(('publish', body, chan))
        if self.append_published_to_posts:
            self._next_post_id += 1
            self.posts.append({'ts': str(self._next_post_id), 'text': body})

    def deletePostId(self, post_id):
        if self.fail_delete:
            raise RuntimeError('delete failure')
        self.deleted.append(post_id)
        self.events.append(('delete', post_id))


def _write_ed25519_key(path):
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    with open(path, 'wb') as handle:
        handle.write(pem)
    pub_b64 = base64.b64encode(
        key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    ).decode('ascii')
    return key, pub_b64


class KeyRequestTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.peer_keys_path = os.path.join(self.tmpdir.name, 'peer_keys.json')
        self.candidates_path = os.path.join(self.tmpdir.name, 'peer_key_candidates.json')
        self.patchers = [
            mock.patch.object(EF, 'PEER_KEYS_FILE', self.peer_keys_path),
            mock.patch.object(EF, 'PEER_KEY_CANDIDATES_FILE', self.candidates_path),
        ]
        for patcher in self.patchers:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.tmpdir.cleanup()

    def _make_plugin(
        self,
        bot_id,
        security_level='strict',
        cooldown=300,
        previous_key_path='',
        with_key=True,
        user_name='botuser',
        user_host='host.local',
    ):
        data_dir = os.path.join(self.tmpdir.name, bot_id.replace(':', '_'))
        os.makedirs(data_dir, exist_ok=True)
        key_path = os.path.join(data_dir, 'ed25519.pem')
        priv_key, pub_b64 = (None, None)
        if with_key:
            priv_key, pub_b64 = _write_ed25519_key(key_path)

        bot_config = types.SimpleNamespace(BOT_DATA_DIR=data_dir, BOT_PREFIX='!')
        bot = types.SimpleNamespace(bot_config=bot_config)
        plugin = EF.ErrForward(bot=bot, name='ErrForward')
        plugin.config = {
            'channel': 'tavern',
            'bot_id': bot_id,
            'priv_key_path': key_path,
            'previous_priv_key_path': previous_key_path,
            'security_level': security_level,
            'key_request_cooldown_sec': cooldown,
            'replay_window_sec': 300,
            'reply_replay_window_sec': 3600,
        }
        plugin.channel = 'tavern'
        plugin.user_name = user_name
        plugin.user_host = user_host
        plugin.id_post = 'ts'
        plugin.sc = _FakeChannelClient('tavern')
        plugin.log = logging.getLogger(f'errforward.test.{bot_id}')
        plugin.log.addHandler(logging.NullHandler())
        plugin.log.propagate = False
        return plugin, priv_key, pub_b64, key_path

    def _make_signed_cmd(self, sender_plugin, cmd='!status'):
        payload = sender_plugin._build_message(typ='Cmd', cmd=cmd, frm='alice')
        return sender_plugin._sign_envelope(payload)

    def _published_json(self, plugin):
        return [json.loads(body) for body, _, _ in plugin.sc.published]

    def test_configuration_template_and_validation(self):
        plugin, _, _, _ = self._make_plugin('bot-a')
        template = plugin.get_configuration_template()
        self.assertEqual(template['key_request_cooldown_sec'], 300)

        with mock.patch.dict(sys.modules, STUBS):
            plugin.check_configuration({'key_request_cooldown_sec': 120})
            plugin.check_configuration({'key_request_cooldown_sec': 1.5})

            validation_exc = STUBS['errbot'].ValidationException
            for invalid in (0, -10, '300', True, False):
                with self.assertRaises(validation_exc):
                    plugin.check_configuration({'key_request_cooldown_sec': invalid})

    def test_missing_peer_key_triggers_targeted_request_with_cooldown(self):
        receiver, _, _, _ = self._make_plugin('bot-a', cooldown=300)
        sender_b, _, _, _ = self._make_plugin('bot-b')
        sender_c, _, _, _ = self._make_plugin('bot-c')

        with mock.patch.object(EF.time, 'time', return_value=1000.0):
            signed_b = self._make_signed_cmd(sender_b)
            signed_c = self._make_signed_cmd(sender_c)
            receiver.sc.posts = [
                {'ts': '1', 'text': signed_b},
                {'ts': '2', 'text': signed_c},
            ]
            receiver.manage_posts()

        sent = self._published_json(receiver)
        self.assertEqual(len(sent), 2)
        self.assertEqual({m['typ'] for m in sent}, {'KeyRequest'})
        self.assertEqual({m['target'] for m in sent}, {'bot-b', 'bot-c'})
        self.assertTrue(all(m['sender'] == 'bot-a' and 'sig' in m for m in sent))

        # Within cooldown: 60s poll does not resend.
        with mock.patch.object(EF.time, 'time', return_value=1060.0):
            receiver.sc.posts = [{'ts': '3', 'text': self._make_signed_cmd(sender_b)}]
            receiver.manage_posts()
        self.assertEqual(len(receiver.sc.published), 2)

        # After cooldown: sends again for bot-b only.
        with mock.patch.object(EF.time, 'time', return_value=1301.0):
            receiver.sc.posts = [{'ts': '4', 'text': self._make_signed_cmd(sender_b)}]
            receiver.manage_posts()
        self.assertEqual(len(receiver.sc.published), 3)
        self.assertEqual(self._published_json(receiver)[-1]['target'], 'bot-b')

    def test_changed_peer_key_triggers_key_request(self):
        receiver, _, _, _ = self._make_plugin('bot-a', cooldown=300)
        old_key_path = os.path.join(self.tmpdir.name, 'old_b.pem')
        _, old_pub_b64 = _write_ed25519_key(old_key_path)
        receiver._save_peer_keys({'bot-b': old_pub_b64})

        # bot-b has a new key different from old_pub_b64.
        sender_b, _, _, _ = self._make_plugin('bot-b')
        with mock.patch.object(EF.time, 'time', return_value=2000.0):
            receiver.sc.posts = [{'ts': '10', 'text': self._make_signed_cmd(sender_b)}]
            receiver.manage_posts()

        sent = self._published_json(receiver)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['typ'], 'KeyRequest')
        self.assertEqual(sent[0]['target'], 'bot-b')

    def test_no_key_request_loop_for_own_or_key_announce_or_missing_sender(self):
        receiver, _, _, _ = self._make_plugin('bot-a', security_level='strict')
        sender_b, _, _, _ = self._make_plugin('bot-b')

        # Old key for own bot_id (simulates unverifiable own signed post).
        old_self_plugin, _, _, _ = self._make_plugin('bot-a-old')
        old_self_msg = json.loads(self._make_signed_cmd(old_self_plugin))
        old_self_msg['sender'] = 'bot-a'

        with mock.patch.object(EF.time, 'time', return_value=3000.0):
            receiver.sc.posts = [
                {'ts': '1', 'text': json.dumps(old_self_msg)},
                {'ts': '2', 'text': sender_b._build_key_announce()},
                {'ts': '3', 'text': json.dumps({'typ': 'Cmd', 'sig': 'AAAA'})},
                {'ts': '4', 'text': json.dumps({'typ': 'KeyRequest'})},
                {'ts': '5', 'text': json.dumps({'typ': 'KeyRequest', 'sender': 'bot-b', 'target': 123})},
                {'ts': '6', 'text': json.dumps({'typ': 'KeyRequest', 'sender': 'bot-b', 'ts': True})},
                {'ts': '7', 'text': json.dumps({'typ': 'KeyRequest', 'sender': 'bot-b', 'ts': 1000})},
            ]
            receiver.manage_posts()

        self.assertEqual(receiver.sc.published, [])

    def test_respond_to_targeted_and_broadcast_requests_and_cleanup_safely(self):
        responder, _, pub_b64, _ = self._make_plugin(
            'bot-b',
            cooldown=300,
            user_name='shareduser',
            user_host='shared.host',
        )
        requester_a, _, _, _ = self._make_plugin('bot-a')
        requester_c, _, _, _ = self._make_plugin('bot-c', with_key=False)

        old_own_announce = responder._build_key_announce()
        own_hello = responder._sign_envelope(
            responder._build_message(typ='Msg', args="Bot 'bot-b' online.")
        )
        other_bot_same_host = json.dumps({
            'typ': 'KeyAnnounce',
            'sender': 'bot-other',
            'userName': 'shareduser',
            'userHost': 'shared.host',
            'pubkey': pub_b64,
            'sig': 'AAAA',
        })

        with mock.patch.object(EF.time, 'time', return_value=4000.0):
            req_targeted = requester_a._prepare_peer_message(
                requester_a._build_message(typ='KeyRequest') | {'target': 'bot-b'}
            )
            responder.sc.posts = [
                {'ts': '100', 'text': old_own_announce},
                {'ts': '101', 'text': own_hello},
                {'ts': '102', 'text': other_bot_same_host},
                {'ts': '103', 'text': req_targeted},
            ]
            responder.manage_posts()

        self.assertEqual(responder.sc.deleted, ['100'])
        sent = self._published_json(responder)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['typ'], 'KeyAnnounce')
        self.assertEqual(sent[0]['sender'], 'bot-b')
        self.assertEqual(sent[0]['pubkey'], pub_b64)

        # Response cooldown blocks another fresh request even from a different sender.
        with mock.patch.object(EF.time, 'time', return_value=4060.0):
            self.assertTrue(requester_c._publish_key_request(target=None, chan='tavern'))
            req_broadcast = requester_c.sc.published[-1][0]
            self.assertEqual(json.loads(req_broadcast)['sender'], 'bot-c')
            self.assertNotIn('sig', json.loads(req_broadcast))
            responder.sc.posts = [{'ts': '104', 'text': req_broadcast}]
            responder.manage_posts()
        self.assertEqual(len(responder.sc.published), 1)

        # Re-seeing the same lingering request (103 and 104) after cooldown does not re-fire.
        with mock.patch.object(EF.time, 'time', return_value=4350.0):
            responder.sc.posts = [
                {'ts': '103', 'text': req_targeted},
                {'ts': '104', 'text': req_broadcast},
            ]
            responder.manage_posts()
        self.assertEqual(len(responder.sc.published), 1)

        # A brand-new broadcast unsigned request after cooldown succeeds.
        with mock.patch.object(EF.time, 'time', return_value=4370.0):
            self.assertTrue(requester_c._publish_key_request(target=None, chan='tavern'))
            req_broadcast_new = requester_c.sc.published[-1][0]
            responder.sc.posts = [{'ts': '105', 'text': req_broadcast_new}]
            responder.manage_posts()
        self.assertEqual(len(responder.sc.published), 2)
        self.assertEqual(self._published_json(responder)[-1]['typ'], 'KeyAnnounce')

    def test_respond_with_prev_sig_on_key_rotation_and_startup_reuse(self):
        old_key_path = os.path.join(self.tmpdir.name, 'old_bot_b.pem')
        old_priv, old_pub_b64 = _write_ed25519_key(old_key_path)
        responder, _, new_pub_b64, _ = self._make_plugin(
            'bot-b',
            previous_key_path=old_key_path,
        )
        requester_a, _, _, _ = self._make_plugin('bot-a')

        with mock.patch.object(EF.time, 'time', return_value=5000.0):
            req = requester_a._prepare_peer_message(
                requester_a._build_message(typ='KeyRequest') | {'target': 'bot-b'}
            )
            responder.sc.posts = [{'ts': '200', 'text': req}]
            responder.manage_posts()

        sent = self._published_json(responder)
        self.assertEqual(len(sent), 1)
        announce = sent[0]
        self.assertEqual(announce['typ'], 'KeyAnnounce')
        self.assertEqual(announce['pubkey'], new_pub_b64)
        self.assertIn('prev_sig', announce)

        # Verify prev_sig using old public key.
        payload_without_sigs = dict(announce)
        prev_sig = base64.b64decode(payload_without_sigs.pop('prev_sig'))
        payload_without_sigs.pop('sig')
        old_priv.public_key().verify(
            prev_sig,
            json.dumps(payload_without_sigs, sort_keys=True).encode('utf-8'),
        )

        # Startup posts also publish Hello! + signed KeyAnnounce with prev_sig.
        responder.sc.published.clear()
        responder._publish_startup_posts('tavern')
        startup_sent = self._published_json(responder)
        self.assertEqual([m['typ'] for m in startup_sent], ['Msg', 'KeyAnnounce'])
        self.assertIn('prev_sig', startup_sent[1])
        self.assertEqual(startup_sent[1]['pubkey'], new_pub_b64)

        # Receiver in enrollment mode stores rotation candidate without overwriting trusted key.
        receiver, _, _, _ = self._make_plugin('bot-a', security_level='enrollment')
        receiver._save_peer_keys({'bot-b': old_pub_b64})
        receiver.sc.posts = [{'ts': '201', 'text': json.dumps(announce)}]
        receiver.manage_posts()
        self.assertEqual(receiver._load_peer_keys()['bot-b'], old_pub_b64)
        candidates = receiver._load_peer_key_candidates()
        self.assertIsInstance(candidates['bot-b'], dict)
        self.assertEqual(candidates['bot-b']['pubkey'], new_pub_b64)

    def test_ignores_own_and_other_target_key_requests(self):
        responder, _, _, _ = self._make_plugin('bot-b')
        requester_a, _, _, _ = self._make_plugin('bot-a')

        with mock.patch.object(EF.time, 'time', return_value=6000.0):
            own_req = responder._prepare_peer_message(
                responder._build_message(typ='KeyRequest')
            )
            other_req = requester_a._prepare_peer_message(
                requester_a._build_message(typ='KeyRequest') | {'target': 'bot-c'}
            )
            responder.sc.posts = [
                {'ts': '300', 'text': own_req},
                {'ts': '301', 'text': other_req},
            ]
            responder.manage_posts()

        self.assertEqual(responder.sc.published, [])

    def test_key_announce_security_levels_enforced_after_request(self):
        responder, _, pub_b64, _ = self._make_plugin('bot-b')
        announce_raw = responder._build_key_announce()

        # strict: never auto-trust or capture candidate
        strict_bot, _, _, _ = self._make_plugin('bot-s', security_level='strict')
        strict_bot.sc.posts = [{'ts': '1', 'text': announce_raw}]
        strict_bot.manage_posts()
        self.assertEqual(strict_bot._load_peer_keys(), {})
        self.assertEqual(strict_bot._load_peer_key_candidates(), {})

        # enrollment: capture untrusted candidate only
        enroll_bot, _, _, _ = self._make_plugin('bot-e', security_level='enrollment')
        enroll_bot.sc.posts = [{'ts': '1', 'text': announce_raw}]
        enroll_bot.manage_posts()
        self.assertEqual(enroll_bot._load_peer_keys(), {})
        self.assertEqual(enroll_bot._load_peer_key_candidates().get('bot-b'), pub_b64)

        # permissive: auto-store key
        perm_bot, _, _, _ = self._make_plugin('bot-p', security_level='permissive')
        perm_bot.sc.posts = [{'ts': '1', 'text': announce_raw}]
        perm_bot.manage_posts()
        self.assertEqual(perm_bot._load_peer_keys().get('bot-b'), pub_b64)

    def test_manual_request_key_command(self):
        bot_a, _, _, _ = self._make_plugin('bot-a', cooldown=300)
        self.assertTrue(bot_a.request_key._err_command_admin_only)
        self.assertEqual(bot_a.request_key._err_command_name, 'request_key')

        with mock.patch.object(EF.time, 'time', return_value=7000.0):
            targeted_out = list(bot_a.request_key(None, 'bot-b'))
            self.assertIn("bot-b", targeted_out[0])

            # Manual command bypasses cooldown for immediate repeat, then updates cooldown.
            targeted_out_2 = list(bot_a.request_key(None, 'bot-b'))
            self.assertIn("bot-b", targeted_out_2[0])

            broadcast_out = list(bot_a.request_key(None, ''))
            self.assertIn('Broadcasted', broadcast_out[0])

            self_out = list(bot_a.request_key(None, 'bot-a'))
            self.assertIn('Refusing', self_out[0])

            usage_out = list(bot_a.request_key(None, 'bot-b bot-c'))
            self.assertIn('Usage:', usage_out[0])

        # Automatic trigger right after manual request respects the updated cooldown.
        sender_b, _, _, _ = self._make_plugin('bot-b')
        with mock.patch.object(EF.time, 'time', return_value=7060.0):
            bot_a.sc.posts = [{'ts': '1', 'text': self._make_signed_cmd(sender_b)}]
            bot_a.manage_posts()

        sent = self._published_json(bot_a)
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[0]['target'], 'bot-b')
        self.assertEqual(sent[1]['target'], 'bot-b')
        self.assertNotIn('target', sent[2])

        bot_a.sc = None
        unconfigured = list(bot_a.request_key(None, 'bot-b'))
        self.assertIn('not configured', unconfigured[0])

    def test_exception_safety_on_publish_delete_and_build_failures(self):
        bot_a, _, _, _ = self._make_plugin('bot-a', cooldown=300)
        sender_b, _, _, _ = self._make_plugin('bot-b')

        # 1. publishPost failure while auto-requesting does not crash or set cooldown.
        bot_a.sc.fail_publish = True
        with mock.patch.object(EF.time, 'time', return_value=8000.0):
            bot_a.sc.posts = [{'ts': '1', 'text': self._make_signed_cmd(sender_b)}]
            bot_a.manage_posts()
        self.assertEqual(getattr(bot_a, '_last_key_request_ts', {}), {})

        # Recovery on next poll works because cooldown was not poisoned.
        bot_a.sc.fail_publish = False
        with mock.patch.object(EF.time, 'time', return_value=8060.0):
            bot_a.manage_posts()
        self.assertEqual(len(bot_a.sc.published), 1)

        # 2. deletePostId failure still allows publishing fresh KeyAnnounce.
        old_own = bot_a._build_key_announce()
        bot_a.sc.fail_delete = True
        with mock.patch.object(EF.time, 'time', return_value=8100.0):
            req = sender_b._prepare_peer_message(
                sender_b._build_message(typ='KeyRequest') | {'target': 'bot-a'}
            )
            bot_a.sc.posts = [{'ts': '2', 'text': old_own}, {'ts': '3', 'text': req}]
            bot_a.manage_posts()
        self.assertEqual(len(bot_a.sc.published), 2)
        self.assertEqual(self._published_json(bot_a)[-1]['typ'], 'KeyAnnounce')

        # 3. _build_key_announce failure does not delete old KeyAnnounce or set cooldown.
        bot_a.sc.fail_delete = False
        with mock.patch.object(EF.time, 'time', return_value=8500.0), \
                mock.patch.object(bot_a, '_build_key_announce', side_effect=RuntimeError('boom')):
            req2 = sender_b._prepare_peer_message(
                sender_b._build_message(typ='KeyRequest') | {'target': 'bot-a'}
            )
            bot_a.sc.posts = [{'ts': '2', 'text': old_own}, {'ts': '4', 'text': req2}]
            bot_a.manage_posts()
        self.assertEqual(bot_a.sc.deleted, [])
        self.assertEqual(bot_a._last_key_announce_ts, 8100.0)

        # 4. publishPost failure while responding does not crash, delete old announce, or advance cooldown.
        bot_a.sc.fail_publish = True
        with mock.patch.object(EF.time, 'time', return_value=8500.0):
            req3 = sender_b._prepare_peer_message(
                sender_b._build_message(typ='KeyRequest') | {'target': 'bot-a'}
            )
            bot_a.sc.posts = [{'ts': '2', 'text': old_own}, {'ts': '5', 'text': req3}]
            bot_a.manage_posts()
        self.assertEqual(len(bot_a.sc.deleted), 0)
        self.assertEqual(bot_a._last_key_announce_ts, 8100.0)

    def test_slack_markup_normalized_in_signed_key_request(self):
        responder, _, _, _ = self._make_plugin('alice::host.example')
        requester, _, req_pub_b64, _ = self._make_plugin('bob::sender.example')
        responder._save_peer_keys({'bob::sender.example': req_pub_b64})

        with mock.patch.object(EF.time, 'time', return_value=9000.0):
            payload = requester._build_message(typ='KeyRequest')
            payload['target'] = 'alice::host.example'
            signed = json.loads(requester._sign_envelope(payload))
            # Simulate Slack auto-linking both sender and target host portions.
            signed['sender'] = 'bob::<http://sender.example|sender.example>'
            signed['target'] = 'alice::<http://host.example|host.example>'

            parsed, verified, is_signed = responder._try_verify_envelope(json.dumps(signed))
            self.assertTrue(is_signed)
            self.assertTrue(verified)
            self.assertEqual(parsed['target'], 'alice::host.example')

            responder.sc.posts = [{'ts': '50', 'text': json.dumps(signed)}]
            responder.manage_posts()

        sent = self._published_json(responder)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['typ'], 'KeyAnnounce')
        self.assertEqual(sent[0]['sender'], 'alice::host.example')

    def test_publish_key_announce_preserves_old_on_failure_and_keeps_new_post(self):
        responder, _, _, _ = self._make_plugin('bot-b')
        old_own = responder._build_key_announce()
        responder.sc.posts = [{'ts': 'old-1', 'text': old_own}]

        # Publish failure with explicit cleanup_posts snapshot leaves old announcement intact.
        responder.sc.fail_publish = True
        self.assertFalse(
            responder._publish_key_announce(cleanup_posts=responder.sc.posts)
        )
        self.assertEqual(len(responder.sc.deleted), 0)

        # Publish failure with cleanup_existing=True (cleanup_posts=None) also leaves old announcement intact.
        self.assertFalse(
            responder._publish_key_announce(cleanup_posts=None, cleanup_existing=True)
        )
        self.assertEqual(len(responder.sc.deleted), 0)

        # Publish success publishes FIRST, then deletes ONLY old announcements even when
        # publishPost mutates sc.posts in place and cleanup_posts aliases sc.posts.
        responder.sc.fail_publish = False
        responder.sc.append_published_to_posts = True
        self.assertTrue(
            responder._publish_key_announce(cleanup_posts=responder.sc.posts)
        )
        self.assertEqual(responder.sc.events[0][0], 'publish')
        self.assertEqual(responder.sc.events[1], ('delete', 'old-1'))
        self.assertEqual(responder.sc.deleted, ['old-1'])
        self.assertNotIn('10001', responder.sc.deleted)

        # cleanup_posts=None with cleanup_existing=True snapshots before publish and never deletes the new post.
        responder.sc.deleted.clear()
        responder.sc.events.clear()
        responder.sc.posts = [{'ts': '10001', 'text': responder.sc.published[-1][0]}]
        self.assertTrue(
            responder._publish_key_announce(cleanup_posts=None, cleanup_existing=True)
        )
        self.assertEqual(responder.sc.events[0][0], 'publish')
        self.assertEqual(responder.sc.deleted, ['10001'])
        self.assertNotIn('10002', responder.sc.deleted)

    def test_unsigned_and_signed_key_request_lifecycle_no_repeat_across_cooldowns(self):
        unsigned_req_bot, _, _, _ = self._make_plugin('bot-c', with_key=False)
        signed_req_bot, _, _, _ = self._make_plugin('bot-a', with_key=True)

        with mock.patch.object(EF.time, 'time', return_value=10000.0):
            self.assertTrue(unsigned_req_bot._publish_key_request(target='bot-b', chan='tavern'))
            self.assertTrue(signed_req_bot._publish_key_request(target='bot-b', chan='tavern'))

        unsigned_raw = unsigned_req_bot.sc.published[0][0]
        unsigned_obj = json.loads(unsigned_raw)
        self.assertEqual(unsigned_obj['typ'], 'KeyRequest')
        self.assertEqual(unsigned_obj['ver'], 1)
        self.assertEqual(unsigned_obj['ts'], 10000)
        self.assertEqual(unsigned_obj['sender'], 'bot-c')
        self.assertTrue(isinstance(unsigned_obj['nonce'], str) and unsigned_obj['nonce'])
        self.assertNotIn('sig', unsigned_obj)

        signed_raw = signed_req_bot.sc.published[0][0]
        signed_obj = json.loads(signed_raw)
        self.assertEqual(signed_obj['typ'], 'KeyRequest')
        self.assertEqual(signed_obj['ver'], 1)
        self.assertEqual(signed_obj['ts'], 10000)
        self.assertEqual(signed_obj['sender'], 'bot-a')
        self.assertTrue(isinstance(signed_obj['nonce'], str) and signed_obj['nonce'])
        self.assertIn('sig', signed_obj)

        # Polling the same lingering unsigned request across multiple cooldown cycles (600s+) responds at most once.
        responder_unsigned, _, _, _ = self._make_plugin('bot-b', cooldown=120)
        responder_unsigned.sc.posts = [{'ts': 'u-1', 'text': unsigned_raw}]
        for poll_ts in (10000.0, 10060.0, 10121.0, 10242.0, 10300.0, 10301.0, 10450.0, 10700.0, 11000.0):
            with mock.patch.object(EF.time, 'time', return_value=poll_ts):
                responder_unsigned.manage_posts()
        self.assertEqual(len(responder_unsigned.sc.published), 1)

        # Polling the same lingering signed request across multiple cooldown cycles (600s+) responds at most once.
        responder_signed, _, _, _ = self._make_plugin('bot-b', cooldown=120)
        responder_signed.sc.posts = [{'ts': 's-1', 'text': signed_raw}]
        for poll_ts in (10000.0, 10060.0, 10121.0, 10242.0, 10300.0, 10301.0, 10450.0, 10700.0, 11000.0):
            with mock.patch.object(EF.time, 'time', return_value=poll_ts):
                responder_signed.manage_posts()
        self.assertEqual(len(responder_signed.sc.published), 1)

        # Forward clock skew (+50s) still responds at most once across expiry boundary and later polls.
        responder_skew, _, _, _ = self._make_plugin('bot-b', cooldown=120)
        skewed = dict(unsigned_obj, ts=10050, nonce='skew-nonce-1')
        responder_skew.sc.posts = [{'ts': 'u-skew', 'text': json.dumps(skewed)}]
        for poll_ts in (10000.0, 10121.0, 10301.0, 10350.0, 10351.0, 10700.0):
            with mock.patch.object(EF.time, 'time', return_value=poll_ts):
                responder_skew.manage_posts()
        self.assertEqual(len(responder_skew.sc.published), 1)

        # Legacy/malformed KeyRequest missing ts or with NaN ts is rejected immediately.
        responder_reject, _, _, _ = self._make_plugin('bot-b', cooldown=120)
        missing_ts = json.dumps({'typ': 'KeyRequest', 'sender': 'bot-c', 'nonce': 'no-ts'})
        with mock.patch.object(EF.time, 'time', return_value=10000.0):
            responder_reject.sc.posts = [{'ts': 'u-missing', 'text': missing_ts}]
            responder_reject.manage_posts()
            self.assertFalse(
                responder_reject._handle_key_request(
                    {'typ': 'KeyRequest', 'sender': 'bot-c', 'ts': float('nan')},
                    {'ts': 'u-nan'},
                )
            )
        self.assertEqual(responder_reject.sc.published, [])

    def test_expired_unverifiable_cmd_and_rep_do_not_retrigger_key_request(self):
        receiver, _, _, _ = self._make_plugin('bot-a', cooldown=300)
        sender_b, _, _, _ = self._make_plugin('bot-b')
        sender_d, _, _, _ = self._make_plugin('bot-d')

        with mock.patch.object(EF.time, 'time', return_value=20000.0):
            lingering_cmd = self._make_signed_cmd(sender_b)
        with mock.patch.object(EF.time, 'time', return_value=10000.0):
            already_expired_cmd = self._make_signed_cmd(sender_b)

        # Already-expired unverifiable Cmd never triggers KeyRequest across multiple cooldowns.
        receiver.sc.posts = [{'ts': 'exp-1', 'text': already_expired_cmd}]
        for poll_ts in (20000.0, 20301.0, 20602.0):
            with mock.patch.object(EF.time, 'time', return_value=poll_ts):
                receiver.manage_posts()
        self.assertEqual(receiver.sc.published, [])

        # Missing or invalid ts on unverifiable signed Cmd never triggers KeyRequest.
        invalid_ts_cmd = json.loads(lingering_cmd)
        invalid_ts_cmd.pop('ts', None)
        with mock.patch.object(EF.time, 'time', return_value=20000.0):
            receiver.sc.posts = [{'ts': 'exp-2', 'text': json.dumps(invalid_ts_cmd)}]
            receiver.manage_posts()
            self.assertFalse(
                receiver._maybe_request_peer_key(
                    {'typ': 'Cmd', 'sender': 'bot-b', 'ts': float('nan')}
                )
            )
        self.assertEqual(receiver.sc.published, [])

        # Fresh unverifiable Cmd triggers once; once expired, polling across multiple cooldowns does not retrigger.
        receiver.sc.posts = [{'ts': 'cmd-1', 'text': lingering_cmd}]
        for poll_ts in (20000.0, 20060.0, 20301.0, 20602.0, 20903.0, 21204.0):
            with mock.patch.object(EF.time, 'time', return_value=poll_ts):
                receiver.manage_posts()
        sent_b = [m for m in self._published_json(receiver) if m.get('target') == 'bot-b']
        self.assertEqual(len(sent_b), 1)

        # Unverifiable Rep respects reply_replay_window_sec (3600s) and stops once expired.
        with mock.patch.object(EF.time, 'time', return_value=30000.0):
            rep_payload = sender_d._build_message(typ='Rep', cmd='status', args='ok', frm='alice')
            lingering_rep = sender_d._sign_envelope(rep_payload)
        receiver.sc.posts = [{'ts': 'rep-1', 'text': lingering_rep}]
        for poll_ts in (31000.0, 33601.0, 34000.0, 34400.0):
            with mock.patch.object(EF.time, 'time', return_value=poll_ts):
                receiver.manage_posts()
        sent_d = [m for m in self._published_json(receiver) if m.get('target') == 'bot-d']
        self.assertEqual(len(sent_d), 1)

    def test_get_channel_exception_degrades_and_does_not_abort_manage_posts(self):
        bot_a, _, _, _ = self._make_plugin('bot-a', cooldown=300)
        trusted_peer, _, trusted_pub, _ = self._make_plugin('bot-trusted')
        unknown_peer, _, _, _ = self._make_plugin('bot-unknown')
        requester, _, _, _ = self._make_plugin('bot-req')

        executed = []

        def _ping_cmd(mess, args):
            executed.append((mess, args))
            return 'pong'

        bot_a._bot.all_commands = {'ping': _ping_cmd}
        bot_a._bot._process_command_filters = lambda msg, cmd, args, dry_run=False: (msg, cmd, args)
        bot_a._bot.build_identifier = lambda value: value
        bot_a.config['forward_permissions'] = {'bot-trusted': ['ping']}
        bot_a._save_peer_keys({'bot-trusted': trusted_pub})

        # 1. getChannel() raises, but degrades to config['channel'] and processes all posts in the poll.
        bot_a.sc.fail_get_channel = True
        bot_a.channel = None
        bot_a.config['channel'] = 'cfg-tavern'
        with mock.patch.object(EF.time, 'time', return_value=40000.0):
            key_req = requester._prepare_peer_message(
                requester._build_message(typ='KeyRequest') | {'target': 'bot-a'}
            )
            unknown_cmd = self._make_signed_cmd(unknown_peer, cmd='!ping')
            trusted_cmd = self._make_signed_cmd(trusted_peer, cmd='!ping')
            bot_a.sc.posts = [
                {'ts': '400', 'text': key_req},
                {'ts': '401', 'text': unknown_cmd},
                {'ts': '402', 'text': trusted_cmd},
            ]
            bot_a.manage_posts()

        self.assertEqual(len(executed), 1)
        published_types_and_chans = [(json.loads(body)['typ'], chan) for body, _, chan in bot_a.sc.published]
        self.assertEqual(
            published_types_and_chans,
            [
                ('KeyAnnounce', 'cfg-tavern'),
                ('KeyRequest', 'cfg-tavern'),
                ('Rep', 'cfg-tavern'),
            ],
        )

        # 2. getChannel() raises AND no fallback channel exists -> skips key posts cleanly without aborting Cmd.
        bot_a.sc.published.clear()
        bot_a.channel = None
        bot_a.config['channel'] = ''
        with mock.patch.object(EF.time, 'time', return_value=40500.0):
            key_req_2 = requester._prepare_peer_message(
                requester._build_message(typ='KeyRequest') | {'target': 'bot-a'}
            )
            unknown_cmd_2 = self._make_signed_cmd(unknown_peer, cmd='!ping')
            trusted_cmd_2 = self._make_signed_cmd(trusted_peer, cmd='!ping')
            bot_a.sc.posts = [
                {'ts': '403', 'text': key_req_2},
                {'ts': '404', 'text': unknown_cmd_2},
                {'ts': '405', 'text': trusted_cmd_2},
            ]
            bot_a.manage_posts()

        self.assertEqual(len(executed), 2)
        self.assertEqual(bot_a.sc.published, [])

        # 3. Manual !request_key degrades to self.channel or fails gracefully when channel cannot be resolved.
        with mock.patch.object(EF.time, 'time', return_value=40600.0):
            no_chan_out = list(bot_a.request_key(None, 'bot-unknown'))
            self.assertIn('unable to resolve channel', no_chan_out[0])

            bot_a.channel = 'fallback-chan'
            fallback_out = list(bot_a.request_key(None, 'bot-unknown'))
            self.assertIn('fallback-chan', fallback_out[0])
            self.assertEqual(bot_a.sc.published[-1][2], 'fallback-chan')

        # 4. Unexpected exceptions in _handle_key_request / _maybe_request_peer_key do not abort subsequent Cmd.
        bot_a.sc.fail_get_channel = False
        bot_a.channel = 'tavern'
        bot_a.config['channel'] = 'tavern'
        with mock.patch.object(EF.time, 'time', return_value=41000.0), \
                mock.patch.object(bot_a, '_handle_key_request', side_effect=RuntimeError('boom-req')), \
                mock.patch.object(bot_a, '_maybe_request_peer_key', side_effect=RuntimeError('boom-auto')):
            key_req_3 = requester._prepare_peer_message(
                requester._build_message(typ='KeyRequest') | {'target': 'bot-a'}
            )
            unknown_cmd_3 = self._make_signed_cmd(unknown_peer, cmd='!ping')
            trusted_cmd_3 = self._make_signed_cmd(trusted_peer, cmd='!ping')
            bot_a.sc.posts = [
                {'ts': '406', 'text': key_req_3},
                {'ts': '407', 'text': unknown_cmd_3},
                {'ts': '408', 'text': trusted_cmd_3},
            ]
            bot_a.manage_posts()

        self.assertEqual(len(executed), 3)

    def test_publish_return_value_failures_preserve_state_and_old_posts(self):
        for failure_return in (
            {'success': False, 'error': 'slack_down'},
            {'ok': False, 'error': 'rate_limited'},
            'Fail: channel_not_found',
            False,
        ):
            with self.subTest(failure_return=failure_return):
                responder, _, _, _ = self._make_plugin('bot-a', cooldown=300)
                requester, _, _, _ = self._make_plugin('bot-b', cooldown=300)
                old_announce = responder._build_key_announce()
                with mock.patch.object(EF.time, 'time', return_value=50000.0):
                    req_body = requester._prepare_peer_message(
                        requester._build_message(typ='KeyRequest') | {'target': 'bot-a'}
                    )
                responder.sc.posts = [
                    {'ts': 'old-ann', 'text': old_announce},
                    {'ts': 'req-1', 'text': req_body},
                ]
                with mock.patch.object(responder.sc, 'publishPost', return_value=failure_return):
                    with mock.patch.object(EF.time, 'time', return_value=50000.0):
                        responder.manage_posts()

                # Failed publish return value must NOT delete old announcement, advance cooldown, or dedup request.
                self.assertEqual(responder.sc.deleted, [])
                self.assertEqual(getattr(responder, '_last_key_announce_ts', 0.0), 0.0)
                self.assertEqual(getattr(responder, '_seen_key_requests', {}), {})

                # Once publishPost recovers, the next poll succeeds and replaces the old announcement.
                with mock.patch.object(EF.time, 'time', return_value=50010.0):
                    responder.manage_posts()
                self.assertEqual(len(responder.sc.published), 1)
                self.assertEqual(responder.sc.deleted, ['old-ann'])

                # KeyRequest publish return-value failure must NOT advance cooldown or claim success.
                receiver, _, _, _ = self._make_plugin('bot-c', cooldown=300)
                with mock.patch.object(EF.time, 'time', return_value=50000.0):
                    unknown_cmd = self._make_signed_cmd(requester)
                receiver.sc.posts = [{'ts': 'cmd-1', 'text': unknown_cmd}]
                with mock.patch.object(receiver.sc, 'publishPost', return_value=failure_return) as mock_pub:
                    with mock.patch.object(EF.time, 'time', return_value=50000.0):
                        receiver.manage_posts()
                        manual_out = list(receiver.request_key(None, 'bot-b'))
                    with mock.patch.object(EF.time, 'time', return_value=50010.0):
                        receiver.manage_posts()

                self.assertEqual(getattr(receiver, '_last_key_request_ts', {}), {})
                self.assertEqual(mock_pub.call_count, 3)
                self.assertIn('Failed to publish key request', manual_out[0])


if __name__ == '__main__':
    unittest.main()
