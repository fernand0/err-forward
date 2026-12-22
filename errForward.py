import base64
from collections.abc import Mapping
import difflib
import hashlib
import importlib
import inspect
import json

import os
import pwd
import re
import socket
import threading
import time
import urllib.parse
import uuid

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives import serialization
from errbot import BotPlugin, botcmd
from errbot.backends.base import Message
try:
    from errbot.templating import tenv
except ImportError:
    tenv = None


# Path to store peer public keys
PEER_KEYS_FILE = os.path.join(os.path.dirname(__file__), 'peer_keys.json')
PEER_KEY_CANDIDATES_FILE = os.path.join(
    os.path.dirname(__file__),
    'peer_key_candidates.json',
)

# Mapping of social modules to their respective message ID fields
MODULE_ID_MAP = {
    'moduleSlack': 'ts',
    'moduleGitter': 'id',
    'moduleMastodon': 'id',
    'moduleTwitter': 'id_str',
}

REQUIRED_SOCIAL_METHODS = (
    'setUrl',
    'setClient',
    'setChannel',
    'getChannel',
    'setPosts',
    'getPosts',
    'publishPost',
    'deletePostId',
)

# Maximum message length for platforms like Slack
MAX_MESSAGE_LENGTH = 3800  # Slightly less than 4000 to allow for JSON overhead

# Default replay-protection windows (seconds)
DEFAULT_REPLAY_WINDOW_SEC = 300
DEFAULT_REPLY_REPLAY_WINDOW_SEC = 3600
DEFAULT_FORWARD_TTL = 3
SECURITY_LEVELS = {'strict', 'enrollment', 'permissive'}
BOT_ID_FILENAME = 'errforward_bot_id'


class _ForwardProxyIdentity:
    """Backend-neutral identity used for forwarded command ACL evaluation."""

    def __init__(self, value):
        self.person = value
        self.aclattr = value
        self.nick = value
        self.fullname = value
        self.email = ''
        self.client = 'errforward'

    def __str__(self):
        return self.person


class ErrForward(BotPlugin):
    """
    An Err plugin for forwarding instructions
    """

    def _sc_call(self, method_name, *args):
        """Call a social client method while holding the shared-client lock."""
        lock = getattr(self, '_sc_lock', None)
        if lock is None:
            lock = threading.RLock()
            self._sc_lock = lock
        with lock:
            return getattr(self.sc, method_name)(*args)

    def _get_bot_id_path(self):
        """Return the persistent path used for an automatically generated ID."""
        bot_config = getattr(self._bot, 'bot_config', None)
        bot_data_dir = getattr(bot_config, 'BOT_DATA_DIR', None)
        user_errbot = os.path.expanduser('~/.errbot')

        if bot_data_dir:
            data_dir = bot_data_dir
        elif os.path.isdir(user_errbot):
            data_dir = user_errbot
        else:
            data_dir = os.path.dirname(__file__)

        if not os.path.isdir(data_dir):
            raise RuntimeError(f"Bot data directory does not exist: {data_dir}")
        return os.path.join(data_dir, BOT_ID_FILENAME)

    def _get_bot_id(self):
        """Return the configured or persistently generated protocol identity."""
        configured = (self.config or {}).get('bot_id')
        if configured and str(configured).strip():
            return str(configured).strip()

        bot_id_path = self._get_bot_id_path()
        try:
            with open(bot_id_path, 'r', encoding='ascii') as f:
                bot_id = f.read().strip()
        except FileNotFoundError:
            bot_id = f"ef-{uuid.uuid4().hex}"
            try:
                with open(bot_id_path, 'x', encoding='ascii') as f:
                    f.write(bot_id + '\n')
                os.chmod(bot_id_path, 0o600)
            except FileExistsError:
                with open(bot_id_path, 'r', encoding='ascii') as f:
                    bot_id = f.read().strip()
            except OSError as e:
                raise RuntimeError(
                    f"Failed to persist generated bot_id to {bot_id_path}: {e}"
                ) from e

        if not bot_id:
            raise RuntimeError(f"Persisted bot_id is empty: {bot_id_path}")
        return bot_id

    def _get_default_key_path(self):
        """Determine a sensible default path for the bot's private key.
        Prefers Errbot's BOT_DATA_DIR, then ~/.errbot, and falls back to the plugin dir.
        """
        bot_id = self._get_bot_id()
        key_name = f"{bot_id}_key.pem"

        data_dir = getattr(getattr(self, '_bot', None), 'bot_config', None)
        bot_data_dir = getattr(data_dir, 'BOT_DATA_DIR', None)
        user_errbot = os.path.expanduser('~/.errbot')

        target_path = os.path.join(os.path.dirname(__file__), key_name)
        if bot_data_dir and os.path.isdir(bot_data_dir):
            target_path = os.path.join(bot_data_dir, key_name)
        elif os.path.isdir(user_errbot):
            target_path = os.path.join(user_errbot, key_name)
        return target_path

    def _load_private_key(self):
        """Load or generate an Ed25519 private key for this bot.
        Returns the private key object.
        """
        priv_key_path = self.config.get('priv_key_path') if self.config else None
        if not priv_key_path:
            priv_key_path = self._get_default_key_path()

        private_key = None
        if priv_key_path and os.path.exists(priv_key_path):
            with open(priv_key_path, 'rb') as f:
                priv_bytes = f.read()
                private_key = serialization.load_pem_private_key(priv_bytes, password=None)
        else:
            private_key = ed25519.Ed25519PrivateKey.generate()
            if priv_key_path:
                try:
                    pem = private_key.private_bytes(
                        encoding=serialization.Encoding.PEM,
                        format=serialization.PrivateFormat.PKCS8,
                        encryption_algorithm=serialization.NoEncryption()
                    )
                    with open(priv_key_path, 'wb') as f:
                        f.write(pem)
                    os.chmod(priv_key_path, 0o600)
                except Exception as e:
                    self.log.error(f"Failed to save private key to {priv_key_path}: {e}")
        return private_key

    def _load_peer_keys(self):
        """Load known peer public keys from JSON file.
        Returns a dict mapping bot_id to base64-encoded public key.
        """
        peer_keys = {}
        if os.path.exists(PEER_KEYS_FILE):
            try:
                with open(PEER_KEYS_FILE, 'r') as f:
                    peer_keys = json.load(f)
            except Exception:
                self.log.warning("Failed to load peer_keys.json, starting fresh.")
        return peer_keys

    def _save_peer_keys(self, keys_dict):
        """Persist peer public keys dict to JSON file."""
        try:
            with open(PEER_KEYS_FILE, 'w') as f:
                json.dump(keys_dict, f, indent=2)
        except Exception as e:
            self.log.error(f"Failed to save peer keys: {e}")
        return None

    def _load_peer_key_candidates(self):
        candidates = {}
        if os.path.exists(PEER_KEY_CANDIDATES_FILE):
            try:
                with open(PEER_KEY_CANDIDATES_FILE, 'r') as f:
                    candidates = json.load(f)
            except Exception:
                self.log.warning(
                    "Failed to load peer_key_candidates.json, starting fresh."
                )
        return candidates if isinstance(candidates, dict) else {}

    def _save_peer_key_candidates(self, candidates):
        try:
            with open(PEER_KEY_CANDIDATES_FILE, 'w') as f:
                json.dump(candidates, f, indent=2)
        except Exception as e:
            self.log.error(f"Failed to save peer key candidates: {e}")
        return None

    @staticmethod
    def _key_fingerprint(pubkey):
        try:
            key_bytes = base64.b64decode(pubkey, validate=True)
        except (TypeError, ValueError):
            return ''
        digest = hashlib.sha256(key_bytes).hexdigest().upper()
        return ':'.join(digest[index:index + 2] for index in range(0, len(digest), 2))

    def _normalize_signed_payload(self, envelope):
        """Return a copy of envelope without sig and with Slack markup stripped."""
        sender = self._normalize_sender(envelope.get('sender') or '')
        payload = dict(envelope)
        payload.pop('sig', None)
        # Restore normalized sender and userHost so payload matches what was signed
        if sender:
            payload['sender'] = sender
        if payload.get('userHost'):
            payload['userHost'] = self._normalize_user_host(payload['userHost'])
        return payload, sender

    @staticmethod
    def _candidate_pubkey(candidate):
        return candidate.get('pubkey') if isinstance(candidate, dict) else candidate

    def _check_key_announce_replay(
        self, payload, sender, enforce_freshness=True, post_id=None
    ):
        """Run replay checks for KeyAnnounce and log structured rejections."""
        ttl_sec = (
            None
            if enforce_freshness
            else max(self._get_replay_window('Rep'), 86400)
        )
        replay_ok, replay_reason = self._check_replay(
            payload,
            'KeyAnnounce',
            enforce_freshness=enforce_freshness,
            ttl_sec=ttl_sec,
        )
        if not replay_ok:
            fields = {'reason': replay_reason, 'typ': 'KeyAnnounce', 'sender': sender}
            if post_id is not None:
                fields['post_id'] = post_id
            self._log_security_event('replay_rejected', **fields)
        return replay_ok

    def _capture_key_announce_candidate(self, envelope_str):
        """Capture a valid self-signed key announcement without trusting it."""
        if self._get_security_level() != 'enrollment':
            return False
        try:
            envelope = json.loads(envelope_str)
            if (
                not isinstance(envelope, dict)
                or envelope.get('typ') != 'KeyAnnounce'
                or not envelope.get('sender')
                or not envelope.get('pubkey')
                or not envelope.get('sig')
            ):
                return False
            signed_message, sender = self._normalize_signed_payload(envelope)
            if sender == self._get_bot_id():
                return False
            pubkey = envelope['pubkey']
            candidates = self._load_peer_key_candidates()
            if self._candidate_pubkey(candidates.get(sender)) == pubkey:
                return False

            signature = base64.b64decode(envelope['sig'], validate=True)
            previous_signature = signed_message.pop('prev_sig', None)
            public_key = ed25519.Ed25519PublicKey.from_public_bytes(
                base64.b64decode(pubkey, validate=True)
            )
            payload_json = json.dumps(signed_message, sort_keys=True).encode('utf-8')
            signed_with_previous = dict(signed_message)
            if previous_signature:
                signed_with_previous['prev_sig'] = previous_signature
            public_key.verify(
                signature,
                json.dumps(signed_with_previous, sort_keys=True).encode('utf-8'),
            )
            peer_keys = self._load_peer_keys()
            existing_key = peer_keys.get(sender)
            if existing_key and existing_key != pubkey:
                if not previous_signature:
                    return False
                old_public_key = ed25519.Ed25519PublicKey.from_public_bytes(
                    base64.b64decode(existing_key, validate=True)
                )
                old_public_key.verify(
                    base64.b64decode(previous_signature, validate=True),
                    payload_json,
                )
            if not self._check_key_announce_replay(
                signed_message, sender, enforce_freshness=False
            ):
                return False
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            return False
        except Exception as e:
            self.log.debug(f"Failed to validate key candidate: {type(e).__name__}: {e}")
            return False

        if existing_key and existing_key != pubkey:
            candidates[sender] = {
                'pubkey': pubkey,
                'payload': signed_message,
                'prev_sig': previous_signature,
            }
        else:
            candidates[sender] = pubkey
        self._save_peer_key_candidates(candidates)
        self.log.info(
            f"Stored untrusted peer key candidate for {sender} "
            f"(fingerprint={self._key_fingerprint(pubkey)})"
        )
        return True

    def _sign_payload_with_key(self, payload, private_key):
        payload_json = json.dumps(payload, sort_keys=True).encode('utf-8')
        return base64.b64encode(private_key.sign(payload_json)).decode('utf-8')

    def _load_previous_private_key(self):
        previous_path = self.config.get('previous_priv_key_path') if self.config else None
        if not previous_path or not os.path.exists(previous_path):
            return None
        try:
            with open(previous_path, 'rb') as key_file:
                return serialization.load_pem_private_key(
                    key_file.read(), password=None
                )
        except Exception as e:
            self.log.error(f"Failed to load previous private key: {e}")
            return None

    def _sign_envelope(self, payload_dict):
        """Sign a message dict while keeping its command fields top-level."""
        private_key = self._load_private_key()
        sender_pub = base64.b64encode(private_key.public_key().public_bytes(
             encoding=serialization.Encoding.Raw,
             format=serialization.PublicFormat.Raw
        )).decode('ascii')
        self.log.debug(f"Sender active public key: {sender_pub}")  # <--- ADD THIS

        bot_id = self._get_bot_id()
        now_ts = int(time.time())
        # Ensure payload dict is normalized (userHost) before signing
        if isinstance(payload_dict, dict) and payload_dict.get('userHost'):
            payload_dict['userHost'] = self._normalize_user_host(payload_dict['userHost'])
        message = dict(payload_dict)
        if message.get('typ') == 'Cmd' and (
            'ttl' not in message or 'trace' not in message
        ):
            message['ttl'], message['trace'] = self._new_forward_route()
        message.update({
            "ver": 1,
            "ts": now_ts,
            "nonce": uuid.uuid4().hex,
            "sender": bot_id,
        })
        payload_json = json.dumps(message, sort_keys=True).encode('utf-8')
        self.log.debug(f"Payload signed: {payload_json}")

        signature = private_key.sign(payload_json)
        message["sig"] = base64.b64encode(signature).decode('utf-8')
        self.log.debug(f"Sender sig: {message['sig']}")  # <--- HERE (or self.log.info(...))

        return json.dumps(message)

    def _has_signing_capability(self):
        """Return True if this bot can sign (private key is available/loadable)."""
        result = False
        try:
            priv_key_path = self.config.get('priv_key_path') if self.config else None
            priv_key_path = priv_key_path or self._get_default_key_path()
            if priv_key_path and os.path.exists(priv_key_path):
                with open(priv_key_path, 'rb') as key_file:
                    serialization.load_pem_private_key(key_file.read(), password=None)
                result = True
        except Exception:
            result = False
        return result

    def _get_own_public_key_b64(self):
        """Return this bot's base64-encoded Ed25519 public key, or None if unavailable."""
        pub_b64 = None
        if self._has_signing_capability():
            try:
                private_key = self._load_private_key()
                pub_bytes = private_key.public_key().public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                )
                pub_b64 = base64.b64encode(pub_bytes).decode('ascii')
            except Exception as e:
                self.log.debug(f"Failed to load own public key: {e}")
        return pub_b64


    def _try_verify_envelope(self, envelope_str):
        """Attempt to verify a signed envelope string.

        Returns a 3-tuple (payload, verified, is_signed):
          - payload:   the inner payload dict (or None if parsing failed entirely)
          - verified:  True if signature matched a known peer key, False otherwise
          - is_signed: True if the message looks like a signed envelope
        """
        payload = None
        verified = False
        is_signed = False
        try:
            envelope = json.loads(envelope_str) if isinstance(envelope_str, str) else envelope_str
            self.log.info(f"Envelope: {envelope}")
            if isinstance(envelope, dict) and 'sig' in envelope:
                is_signed = True
                sig_b64 = envelope.get('sig')
                self.log.debug(f"Signature: {sig_b64}")
                payload, sender = self._normalize_signed_payload(envelope)

                signed_message = payload
                if payload and sig_b64 and sender:
                    peer_keys = self._load_peer_keys()
                    own_bot_id = self._normalize_sender(self._get_bot_id() or '')
                    security_level = self._get_security_level()
                    if sender == own_bot_id:
                        pub_b64 = self._get_own_public_key_b64() or peer_keys.get(sender)
                    elif (
                        payload.get('typ') == 'KeyAnnounce'
                        and payload.get('pubkey')
                        and (
                            security_level == 'permissive'
                            or (security_level == 'enrollment' and sender not in peer_keys)
                        )
                    ):
                        pub_b64 = payload.get('pubkey')
                    else:
                        pub_b64 = peer_keys.get(sender)
                    self.log.debug(f"Pub: {pub_b64}")
                    if pub_b64:
                        self.log.debug(f"Receiver using public key for '{sender}': {pub_b64}")  # <--- ADD
                        pub_bytes = base64.b64decode(pub_b64)
                        public_key = ed25519.Ed25519PublicKey.from_public_bytes(pub_bytes)
                        payload_json = json.dumps(signed_message, sort_keys=True).encode('utf-8')
                        self.log.debug(f"Payload json: {payload_json}")
                        signature = base64.b64decode(sig_b64)
                        try:
                            public_key.verify(signature, payload_json)
                            verified = True
                        except Exception as verify_err:
                            self.log.debug(f"Signature verification failed: "
                                           f"{type(verify_err).__name__}: {verify_err} "
                                           f"Payload signed: {payload_json}")

                            verified = False
                    else:
                        self.log.debug(f"No public key found for sender '{sender}' — cannot verify.")
        except Exception as e:
            self.log.debug(f"Envelope verification failed: {type(e).__name__} ({e})")
            verified = False
        return payload, verified, is_signed

    def _prepare_peer_message(self, payload):
        """Serialize a command for a peer, signing it when this bot has a key."""
        if self._has_signing_capability():
            result = self._sign_envelope(payload)
        else:
            result = json.dumps(payload)
        return result

    def _new_forward_route(self):
        """Return routing metadata for a command originating at this bot."""
        return DEFAULT_FORWARD_TTL, [self._get_bot_id()]

    def _validate_forward_route(self, payload):
        """Validate hop metadata and reject commands that have looped back."""
        if not isinstance(payload, dict):
            return False, 'invalid_routing_metadata'

        ttl = payload.get('ttl')
        trace = payload.get('trace')
        if (
            not isinstance(ttl, int)
            or isinstance(ttl, bool)
            or ttl <= 0
            or not isinstance(trace, list)
            or not trace
            or any(not isinstance(bot_id, str) or not bot_id for bot_id in trace)
            or len(set(trace)) != len(trace)
        ):
            return False, 'invalid_routing_metadata'

        bot_id = self._get_bot_id()
        # A command originated locally may be observed once by this bot's
        # poller before it reaches its peer. Any longer route containing the
        # local ID has already looped back.
        if bot_id in trace and not (
            payload.get('sender') == bot_id and trace == [bot_id]
        ):
            return False, 'forwarding_loop'
        return True, None

    def _forward_route(self, message=None):
        """Return decremented routing metadata for a forwarded command."""
        ttl = getattr(message, 'forward_ttl', None)
        trace = getattr(message, 'forward_trace', None)
        if ttl is None or trace is None:
            ttl, trace = self._new_forward_route()
            return ttl, trace
        if (
            not isinstance(ttl, int)
            or isinstance(ttl, bool)
            or ttl <= 1
            or not isinstance(trace, list)
        ):
            return None

        bot_id = self._get_bot_id()
        if bot_id in trace:
            return None
        return ttl - 1, [*trace, bot_id]

    def _cleanup_own_startup_posts(self):
        """Delete previous startup (Msg) and KeyAnnounce posts from this bot."""
        deleted = 0
        if hasattr(self, 'sc') and self.sc:
            posts = []
            try:
                lock = getattr(self, '_sc_lock', None)
                if lock is None:
                    lock = threading.RLock()
                    self._sc_lock = lock
                with lock:
                    self.sc.setPosts()
                    posts = self.sc.getPosts() or []
            except Exception as e:
                self.log.error(f"Failed to fetch posts for startup cleanup: {e}")
                posts = []

            bot_id = self._get_bot_id()
            for msg in posts:
                if not isinstance(msg, dict) or self.id_post not in msg:
                    continue
                raw_text = msg.get('text')
                if not raw_text:
                    continue

                payload, verified, _ = self._try_verify_envelope(raw_text)
                if not verified or not isinstance(payload, dict):
                    continue
                msg_e = payload

                msg_type = msg_e.get('typ') or msg_e.get('type')
                if msg_type not in ('Msg', 'KeyAnnounce'):
                    continue

                sender = self._normalize_sender(msg_e.get('sender') or '')
                if bot_id and sender == bot_id:
                    try:
                        self._sc_call('deletePostId', msg[self.id_post])
                        deleted += 1
                    except Exception as e:
                        self.log.error(f"Failed to delete startup post {msg[self.id_post]}: {e}")

            if deleted:
                self.log.info(f"Cleaned up {deleted} previous startup post(s)")
        return deleted

    def _publish_startup_posts(self, chan):
        """Publish signed activation (Hello!) and KeyAnnounce posts to the channel."""
        bot_prefix = getattr(self._bot.bot_config, 'BOT_PREFIX', '!')
        bot_identifier = self._get_bot_id()
        ip_info = (
            f" IP: {self.get_my_ip()}."
            if self.config.get('announce_ip', False)
            else ""
        )
        private_key = self._load_private_key()

        hello_payload = self._build_message(
            typ='Msg',
            args=f"Bot '{bot_identifier}' online.{ip_info} Commands [{bot_prefix}].",
        )

        pub_bytes = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw
        )
        key_payload = self._build_message(typ='KeyAnnounce')
        key_payload['pubkey'] = base64.b64encode(pub_bytes).decode('utf-8')

        key_announce = self._sign_envelope(key_payload)
        previous_private_key = self._load_previous_private_key()
        if previous_private_key:
            key_announce_payload = json.loads(key_announce)
            key_announce_payload.pop('sig')
            key_announce_payload['prev_sig'] = self._sign_payload_with_key(
                dict(key_announce_payload),
                previous_private_key,
            )
            current_private_key = self._load_private_key()
            key_announce_payload['sig'] = self._sign_payload_with_key(
                dict(key_announce_payload),
                current_private_key,
            )
            key_announce = json.dumps(key_announce_payload)

        startup_posts = [
            (self._sign_envelope(hello_payload), "activation message"),
            (key_announce, "key announcement"),
        ]
        for post_body, label in startup_posts:
            try:
                self._sc_call('publishPost', post_body, '', chan)
            except Exception as e:
                self.log.error(f"Failed to publish {label}: {e}")
        return None

    def activate(self):
        """
        Triggers on plugin activation
        """
        self.log.info("Super activation")
        super().activate()

        channel = None
        sc = None
        id_post = 'ts'
        idPost = 'ts'
        user_name = None
        user_host = None

        self._sc_lock = threading.RLock()
        self.channel = channel
        self.sc = sc
        self.id_post = id_post
        self.idPost = idPost
        self.user_name = user_name
        self.user_host = user_host


        if not self.config:
            self.log.info("ErrForward is not configured. Forbid activation")
        else:
            my_module = self.config.get('module', 'moduleSlack')
            my_soc_module = f"socialModules.{my_module}"

            # Use override if provided, otherwise use mapping, default to 'id'
            self.id_post = self.config.get('id_post_override') or MODULE_ID_MAP.get(my_module, 'id')
            self.idPost = self.id_post

            # Restore compatible identification with system defaults
            self.user_name = self.config.get('user_name') or pwd.getpwuid(os.getuid())[0]
            self['userName'] = self.user_name
            self.user_host = self.config.get('user_host') or os.uname()[1]
            self['userHost'] = self.user_host
            self.log.info(f"ErrForward bot_id: {self._get_bot_id()}")

            loaded = False
            try:
                mod = importlib.import_module(my_soc_module)
                cls = getattr(mod, my_module)
                site = cls()
                missing_methods = [
                    method_name
                    for method_name in REQUIRED_SOCIAL_METHODS
                    if not callable(getattr(site, method_name, None))
                ]
                if missing_methods:
                    self.log.error(
                        f"Module {my_module} is missing required social client methods: "
                        f"{', '.join(missing_methods)}"
                    )
                    self._log_security_event(
                        'invalid_social_module',
                        module=my_module,
                        missing_methods=missing_methods,
                    )
                else:
                    site.setUrl(my_module)
                    site.setClient(my_module)
                    self.sc = site
                    loaded = True
            except (ImportError, AttributeError, Exception) as e:
                self.log.error(f"Failed to load module {my_module}: {e}")

            if loaded:
                chan = str(self.config.get('channel', 'general'))
                self.channel = chan
                # self['chan'] = chan
                self._sc_call('setChannel', chan)
                self._cleanup_own_startup_posts()
                self._publish_startup_posts(chan)

                self.start_poller(60, self.manage_posts)
                self.log.info("ErrForward has been activated")
                self.log.info(f"chanAct {self._sc_call('getChannel')}")
        return None

    def get_configuration_template(self):
        return {
            'channel': 'general',
            'module': 'moduleSlack',
            'id_post_override': '',
            'user_name': '',
            'user_host': '',
            'bot_id': '',
            'priv_key_path': '',
            'previous_priv_key_path': '',
            'forward_permissions': {},
            'forward_proxy_identity': '',
            'security_level': 'strict',
            'announce_ip': False,
            'replay_window_sec': DEFAULT_REPLAY_WINDOW_SEC,
            'reply_replay_window_sec': DEFAULT_REPLY_REPLAY_WINDOW_SEC,
        }

    def _merge_configuration(self, configuration):
        """Merge partial config values over the active configuration."""
        template = self.get_configuration_template()
        current = getattr(self, 'config', None)
        merged = {}
        if isinstance(current, Mapping):
            for key, value in current.items():
                if key in template:
                    merged[key] = value
        if isinstance(configuration, Mapping):
            merged.update(configuration)
        return merged

    def configure(self, configuration):
        """Merge partial updates with the active configuration and delegate to super()."""
        if configuration is None or not isinstance(configuration, Mapping):
            super().configure(configuration)
        else:
            merged = self._merge_configuration(configuration)
            super().configure(merged)

            # Real Errbot persists the raw dict from `!plugin config` before calling
            # configure(); write back the merged dict so restarts and inspections keep
            # previously configured parameters.
            plugin_manager = getattr(self._bot, 'plugin_manager', None)
            plugin_name = getattr(self, 'name', None) or self.__class__.__name__
            if (
                plugin_manager is not None
                and callable(getattr(plugin_manager, 'set_plugin_configuration', None))
            ):
                plugin_manager.set_plugin_configuration(plugin_name, dict(merged))
        return None

    def check_configuration(self, configuration):
        from errbot import ValidationException

        if not isinstance(configuration, Mapping):
            raise ValidationException("Configuration must be a dictionary.")

        template = self.get_configuration_template()
        unknown_keys = sorted(set(configuration.keys()) - set(template.keys()))
        if unknown_keys:
            suggestions = []
            for key in unknown_keys:
                matches = difflib.get_close_matches(str(key), template.keys(), n=1, cutoff=0.6)
                if matches:
                    suggestions.append(f"'{key}' (did you mean '{matches[0]}'?)")
                else:
                    suggestions.append(f"'{key}'")
            raise ValidationException(
                f"Unknown configuration key(s): {', '.join(suggestions)}."
            )

        merged = self._merge_configuration(configuration)

        channel = merged.get('channel')
        if not isinstance(channel, str) or not channel.strip():
            raise ValidationException("The 'channel' configuration key must not be empty.")

        security_level = merged.get('security_level', 'strict')
        if security_level not in SECURITY_LEVELS:
            raise ValidationException(
                f"'security_level' must be one of: {', '.join(sorted(SECURITY_LEVELS))}."
            )

        permissions = merged.get('forward_permissions', {})
        if permissions is not None and not isinstance(permissions, Mapping):
            raise ValidationException("'forward_permissions' must be a dictionary.")

        if 'announce_ip' in merged and not isinstance(merged['announce_ip'], bool):
            raise ValidationException("'announce_ip' must be a boolean.")

        for window_key in ('replay_window_sec', 'reply_replay_window_sec'):
            if window_key in merged:
                window_val = merged[window_key]
                if (
                    not isinstance(window_val, (int, float))
                    or isinstance(window_val, bool)
                    or window_val <= 0
                ):
                    raise ValidationException(f"'{window_key}' must be a positive number.")

        return None

    def _get_security_level(self):
        """Return the configured security preset, defaulting to strict mode."""
        configured = self.config.get('security_level') if self.config else None
        return configured if configured in SECURITY_LEVELS else 'strict'

    def _check_config(self, option):
        """
        Safely check if an option exists in plugin configuration
        """
        res = None
        if self.config is not None and option in self.config:
            res = self.config[option]
        return res

    def _forward_command_allowed(self, peer_id, command, method):
        """Check the explicit command policy for a signed forwarding peer."""
        if self._get_security_level() == 'permissive':
            return bool(peer_id)

        permissions = self.config.get('forward_permissions', {}) if self.config else {}
        if not peer_id or not isinstance(permissions, dict):
            return False

        allowed = permissions.get(peer_id)
        if isinstance(allowed, str):
            allowed = [allowed]
        if not isinstance(allowed, (list, tuple, set)):
            return False

        command_names = {command}
        bot_prefix = getattr(self._bot.bot_config, 'BOT_PREFIX', '!')
        if bot_prefix:
            command_names.add(f"{bot_prefix}{command}")
        allowed_names = {str(item) for item in allowed}
        if '*' not in allowed_names and not command_names.intersection(allowed_names):
            return False

        # Admin commands require an explicit entry; wildcard permissions do
        # not implicitly grant administrative access.
        is_admin_command = getattr(
            method,
            '_err_command_admin_only',
            getattr(getattr(method, '__func__', None), '_err_command_admin_only', False),
        )
        self.log.debug(f"Command '{command}' is admin: {is_admin_command}")
        if is_admin_command:
            return command_names.intersection(allowed_names) != set()
        return True

    def _get_forward_proxy_value(self):
        """Return the configured or derived identity for forwarded commands."""
        configured = self.config.get('forward_proxy_identity') if self.config else None
        original = configured
        if isinstance(configured, dict):
            original = configured.get(self.config.get('module'))

        if original:
            result = str(original)
        else:
            bot_identifier = getattr(self._bot, 'bot_identifier', None)
            original = str(bot_identifier) if bot_identifier is not None else None
            result = 'errforward'
            if original:
                if '!' in original and '@' in original:
                    result = 'errforward!~errforward@errforward.alt'
                elif original.isdigit():
                    result = '9' * len(original)
                elif original.startswith('@'):
                    result = '@errforward'

        self.log.info(
            f"Forward proxy identity: original={original!r}, resulting={result!r}"
        )
        return result

    def _build_forward_proxy(self):
        """Build an ACL-compatible proxy identity without backend parsing."""
        return _ForwardProxyIdentity(self._get_forward_proxy_value())

    def get_my_ip(self):
        """
        Get the outbound IP of the host safely with fallback
        """
        ip = "127.0.0.1"
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(2.0)
                s.connect(('1.1.1.1', 53))
                ip = s.getsockname()[0]
        except Exception:
            pass
        return ip

    @botcmd(admin_only=True)
    def myip(self, mess, args):
        """
        IP of the bot (restricted to bot administrators)
        """
        yield self.get_my_ip()

    @botcmd(admin_only=True)
    def myIP(self, mess, args):
        """
        IP of the bot (legacy alias, restricted to bot administrators)
        """
        yield self.get_my_ip()

    @botcmd(name='peer_candidates', template='monospace', admin_only=True)
    def peer_candidates(self, mess, args):
        """List untrusted peer-key candidates awaiting approval."""
        candidates = self._load_peer_key_candidates()
        if not candidates:
            yield "No peer-key candidates are awaiting approval."
            return
        for sender, candidate in sorted(candidates.items()):
            pubkey = (
                candidate.get('pubkey')
                if isinstance(candidate, dict)
                else candidate
            )
            yield f"{sender} {self._key_fingerprint(pubkey)}"

    @botcmd(name='approve_peer', admin_only=True)
    def approve_peer(self, mess, args):
        """Approve a peer-key candidate by sender and fingerprint."""
        parts = args if isinstance(args, (list, tuple)) else str(args or '').split()
        if len(parts) != 2:
            yield "Usage: !approve_peer <sender> <fingerprint>"
            return

        sender, fingerprint = parts
        candidates = self._load_peer_key_candidates()
        candidate = candidates.get(sender)
        pubkey = (
            candidate.get('pubkey')
            if isinstance(candidate, dict)
            else candidate
        )
        if not pubkey:
            yield f"No pending key candidate found for {sender}."
            return

        expected = self._key_fingerprint(pubkey)
        if fingerprint.replace(':', '').upper() != expected.replace(':', ''):
            self._log_security_event(
                'key_approval_rejected',
                sender=sender,
                reason='fingerprint_mismatch',
            )
            yield f"Fingerprint mismatch for {sender}."
            return

        keys = self._load_peer_keys()
        existing_key = keys.get(sender)
        if existing_key and existing_key != pubkey:
            yield f"Refusing to replace an existing key for {sender}."
            return

        keys[sender] = pubkey
        self._save_peer_keys(keys)
        candidates.pop(sender, None)
        self._save_peer_key_candidates(candidates)
        self.log.info(f"Approved peer public key for {sender}")
        yield f"Approved peer key for {sender}."

    @botcmd(name='rotate_peer', admin_only=True)
    def rotate_peer(self, mess, args):
        """Approve a replacement key for an already-approved peer."""
        parts = args if isinstance(args, (list, tuple)) else str(args or '').split()
        if len(parts) != 2:
            yield "Usage: !rotate_peer <sender> <fingerprint>"
            return

        sender, fingerprint = parts
        candidates = self._load_peer_key_candidates()
        candidate = candidates.get(sender)
        pubkey = (
            candidate.get('pubkey')
            if isinstance(candidate, dict)
            else candidate
        )
        keys = self._load_peer_keys()
        old_pubkey = keys.get(sender)
        if not pubkey:
            yield f"No pending key candidate found for {sender}."
            return
        if not old_pubkey:
            yield f"No approved key found for {sender}; use !approve_peer."
            return
        if not isinstance(candidate, dict):
            yield f"Rotation proof missing for {sender}; request a new announcement."
            return

        expected = self._key_fingerprint(pubkey)
        if fingerprint.replace(':', '').upper() != expected.replace(':', ''):
            self._log_security_event(
                'key_rotation_rejected',
                sender=sender,
                reason='fingerprint_mismatch',
            )
            yield f"Fingerprint mismatch for {sender}."
            return

        try:
            payload = candidate['payload']
            signature = base64.b64decode(candidate['prev_sig'], validate=True)
            old_public_key = ed25519.Ed25519PublicKey.from_public_bytes(
                base64.b64decode(old_pubkey, validate=True)
            )
            old_public_key.verify(
                signature,
                json.dumps(payload, sort_keys=True).encode('utf-8'),
            )
        except (KeyError, TypeError, ValueError):
            self._log_security_event(
                'key_rotation_rejected',
                sender=sender,
                reason='invalid_previous_signature',
            )
            yield f"Invalid rotation proof for {sender}."
            return

        keys[sender] = pubkey
        self._save_peer_keys(keys)
        candidates.pop(sender, None)
        self._save_peer_key_candidates(candidates)
        self._log_security_event(
            'key_rotated',
            sender=sender,
            old_fingerprint=self._key_fingerprint(old_pubkey),
            new_fingerprint=expected,
        )
        yield f"Rotated peer key for {sender}."

    def _split_message(self, text, limit=MAX_MESSAGE_LENGTH):
        """
        Splits a message into chunks within the limit,
        preferring newline boundaries.
        """
        chunks = []
        if len(text) <= limit:
            chunks = [text]
        else:
            remaining = text
            while remaining:
                if len(remaining) <= limit:
                    chunks.append(remaining)
                    break

                split_at = remaining.rfind('\n', 0, limit)
                if split_at == -1:
                    split_at = limit

                chunks.append(remaining[:split_at])
                remaining = remaining[split_at:].lstrip('\n')
        return chunks

    def _build_message(
        self,
        usr="",
        host="",
        frm="",
        mess=None,
        typ="",
        cmd="",
        args="",
    ):
        """Build a message payload dictionary."""
        if not frm and mess:
            frm = getattr(mess, 'frm', str(mess))

        if args and typ != 'Msg':
            self.log.debug(f"prepare_message args: {args}")
            args = urllib.parse.quote(str(args))

        msg = {
            'userName': usr or self.user_name or pwd.getpwuid(os.getuid())[0],
            'userHost': self._normalize_user_host(host or self.user_host or os.uname()[1]),
            'frm': str(frm) if frm else '',
            'typ': typ,
            'cmd': cmd,
            'args': args,
        }
        return msg

    def prepare_message(
        self,
        usr="",
        host="",
        frm="",
        mess=None,
        typ="",
        cmd="",
        args="",
    ):
        self.log.info("Start prepare_message")
        msg = self._build_message(
            usr=usr,
            host=host,
            frm=frm,
            mess=mess,
            typ=typ,
            cmd=cmd,
            args=args,
        )
        msg_j = json.dumps(msg)
        self.log.info("End prepare_message")
        return msg_j

    def extract_args(self, msg):
        self.log.debug(f"Msg: {msg}")

        msg_e = None
        if isinstance(msg, dict) and 'text' in msg:
            try:
                msg_e = json.loads(msg['text'])
            except (json.JSONDecodeError, TypeError, ValueError):
                self.log.debug(f"Error converting json: {msg.get('text')}")
                msg_e = None
        else:
            self.log.info("No valid text in message")
            msg_e = None

        # Support both 'typ' and 'type' for maximum compatibility
        if isinstance(msg_e, dict) and 'args' in msg_e:
            msg_type = msg_e.get('typ') or msg_e.get('type')
            if msg_type and msg_type != 'Msg':
                if isinstance(msg_e['args'], str):
                    msg_e['args'] = urllib.parse.unquote(msg_e['args'])
                # Ensure 'typ' exists even if the sender used 'type'
                if 'typ' not in msg_e:
                    msg_e['typ'] = msg_type

        return msg_e

    def broadcast_command(self, msg, cmd):
        self.log.info("Starting Broadcast")
        if hasattr(self, 'sc') and self.sc:
            chan = self._sc_call('getChannel')
            try:
                list_bots = self.getBots() or []
            except Exception as e:
                self.log.error(f"Failed to get bots for broadcast: {e}")
                list_bots = []

            for bot in list_bots:
                try:
                    bracket_open = bot.find('[')
                    bracket_close = bot.find(']')
                    if bracket_open >= 0 and bracket_close > bracket_open:
                        start = bot[bracket_open + 1:bracket_close]
                    else:
                        continue

                    new_cmd = start + cmd
                    original_mess = msg.get('mess')
                    reply_to = str(
                        getattr(original_mess, 'reply_to', None)
                        or getattr(original_mess, 'frm', '')
                    )
                    payload = self._build_message(
                        frm=reply_to,
                        typ='Cmd',
                        cmd=new_cmd,
                        args=msg.get('args', ''),
                    )
                    route = msg.get('route')
                    if route is None:
                        route = self._forward_route(original_mess)
                    if route is None:
                        self.log.warning(
                            f"Skipping broadcast to bot {bot}: forwarding hop limit reached"
                        )
                        continue
                    payload['ttl'], payload['trace'] = route
                    payload['reply_to'] = reply_to
                    payload['exec_as'] = 'guest'
                    payload['req_id'] = uuid.uuid4().hex
                    self._register_pending_request(
                        payload['req_id'],
                        reply_to,
                        peer_id=bot.split('] ', 1)[-1],
                    )
                    try:
                        msg_j = self._prepare_peer_message(payload)
                        self._sc_call('publishPost', msg_j, '', chan)
                    except Exception:
                        self._remove_pending_request(payload['req_id'])
                        raise
                except Exception as e:
                    self.log.error(f"Failed to broadcast to bot {bot}: {e}")
        else:
            self.log.error("Plugin not configured for broadcast")
        self.log.info("End Broadcast")
        return None

    def manage_command(self, *args):
        if len(args) == 3:
            chan, msg_e, msg = args
        elif len(args) == 2:
            msg_e, msg = args
            chan = self._sc_call('getChannel') if hasattr(self, 'sc') and self.sc else None
        else:
            return None

        post_id_key = getattr(self, 'id_post', 'ts')
        cmd = msg_e.get('cmd', '') if isinstance(msg_e, dict) else ''
        self.log.info(f"Start manage command ({cmd})")
        bot_prefix = getattr(self._bot.bot_config, 'BOT_PREFIX', '!')
        self.log.info(f"Bot prefix: {bot_prefix}")
        len_prefix = len(bot_prefix)
        prefix = cmd[:len_prefix]
        cmd_name = cmd[len_prefix:]

        if prefix == bot_prefix:
            self.log.info(f"Command '{cmd_name}' it's for me")
            reply_to = msg_e.get('reply_to') or msg_e.get('frm') or ''
            sender = self._build_forward_proxy()
            sender_str = msg_e.get('frm')
            if not msg_e.get('exec_as') or not sender_str or sender_str == '-':
                self._log_security_event(
                    'command_sender_substituted',
                    reason='missing_or_untrusted_sender',
                    command=cmd_name,
                    post_id=msg.get(post_id_key) if isinstance(msg, dict) else None,
                    execution_identity=str(sender),
                )

            self._log_audit_event(
                'Cmd',
                msg_e,
                command=cmd_name,
                outcome='accepted',
                post_id=msg.get(post_id_key) if isinstance(msg, dict) else None,
            )
            try:
                if isinstance(msg, dict) and post_id_key in msg:
                    self._sc_call('deletePostId', msg[post_id_key])
            except Exception as e:
                self.log.error(f"Failed to delete command post: {e}")

            list_commands = self._bot.all_commands

            # Determine the effective command and arguments (support longer
            # compound commands)
            effective_cmd = cmd_name
            raw_args = msg_e.get('args', '')
            unquoted_args = urllib.parse.unquote(raw_args) if (isinstance(raw_args, str) and raw_args) else (raw_args or "")

            potential_parts = unquoted_args.split() if isinstance(unquoted_args, str) else []
            args_remaining = unquoted_args
            for i in range(len(potential_parts), 0, -1):
                test_long_cmd = f"{cmd_name}_{'_'.join(potential_parts[:i])}"
                if test_long_cmd in list_commands:
                    effective_cmd = test_long_cmd
                    args_remaining = ' '.join(potential_parts[i:])
                    break

            if effective_cmd in list_commands:
                method = list_commands[effective_cmd]
                txt_r = ''
                new_args = args_remaining
                peer_id = msg_e.get('sender')
                if not self._forward_command_allowed(peer_id, effective_cmd, method):
                    self.log.warning(
                        f"Forwarded command '{effective_cmd}' denied for peer "
                        f"'{peer_id or '<unknown>'}'"
                    )
                    self._publish_command_denied(chan, msg_e, reply_to, effective_cmd)
                    return None

                # Run forwarded commands through Errbot's authorization and
                # command-filter pipeline before parsing or invoking them.
                body_text = (
                    f"{bot_prefix}{effective_cmd} {new_args}".strip()
                    if new_args else f"{bot_prefix}{effective_cmd}"
                )
                new_msg = Message(frm=sender, body=body_text)
                new_msg.reply_to = reply_to
                new_msg.forward_ttl = msg_e.get('ttl')
                new_msg.forward_trace = msg_e.get('trace')
                process_filters = getattr(
                    self._bot,
                    '_process_command_filters',
                    None,
                )
                if not callable(process_filters):
                    self.log.error(
                        "Cannot execute forwarded command: Errbot command "
                        "filter pipeline is unavailable"
                    )
                    self._publish_command_denied(chan, msg_e, reply_to, effective_cmd)
                    return None
                try:
                    filtered_msg, filtered_cmd, filtered_args = process_filters(
                        new_msg,
                        effective_cmd,
                        new_args,
                        dry_run=False,
                    )
                    self.log.info(f"Filtered msg: {filtered_msg}")
                    self.log.info(f"Filtered cmd: {filtered_cmd}")
                    self.log.info(f"Filtered args: {filtered_args}")
                except Exception as e:
                    self.log.error(
                        f"Forwarded command '{effective_cmd}' blocked by "
                        f"command-filter error: {e}"
                    )
                    self._publish_command_denied(chan, msg_e, reply_to, effective_cmd)
                    return None

                if filtered_msg is None or not filtered_cmd:
                    self.log.warning(
                        f"Forwarded command '{effective_cmd}' blocked by "
                        f"command filters for sender {sender}"
                    )
                    self._publish_command_denied(chan, msg_e, reply_to, effective_cmd)
                    return None

                new_msg = filtered_msg
                new_msg.forward_ttl = msg_e.get('ttl')
                new_msg.forward_trace = msg_e.get('trace')
                effective_cmd = filtered_cmd
                new_args = filtered_args if filtered_args is not None else ""
                method = list_commands.get(effective_cmd)
                if method is None:
                    self.log.warning(
                        f"Command filter returned unavailable command "
                        f"'{effective_cmd}'"
                    )
                    self._publish_command_denied(chan, msg_e, reply_to, effective_cmd)
                    return None

                # Parse/split args according to the command's expected split settings
                split_args_with = getattr(
                    method,
                    '_err_command_split_args_with',
                    getattr(getattr(method, '__func__', None), '_err_command_split_args_with', "")
                )
                parsed_args = new_args
                if split_args_with != "":
                    try:
                        if hasattr(split_args_with, "parse_args"):
                            import shlex
                            parsed_args = split_args_with.parse_args(shlex.split(new_args))
                        elif callable(split_args_with):
                            parsed_args = split_args_with(new_args)
                        elif split_args_with is None:
                            parsed_args = new_args.split() if new_args else []
                        else:
                            parsed_args = new_args.split(split_args_with) if new_args else []
                    except Exception as e:
                        self.log.warning(f"Error splitting command args with {split_args_with}: {e}")
                        parsed_args = new_args.split() if new_args else []

                try:
                    try:
                        replies = method(new_msg, parsed_args)
                    except TypeError as te:
                        if parsed_args != new_args:
                            replies = method(new_msg, new_args)
                        else:
                            raise te

                    if (not inspect.isgeneratorfunction(method)
                            and not isinstance(replies, (tuple, list))):
                        replies = [replies]

                    for reply in replies:
                        if reply is None:
                            continue
                        if isinstance(reply, str):
                            txt_r = f"{txt_r}\n{reply}" if txt_r else reply
                        else:
                            template = getattr(method, '_err_command_template', None)
                            if not template:
                                txt_r = (f"{txt_r} {reply}").strip()
                            else:
                                txt_r = txt_r + tenv().get_template(
                                    f"{template}.md"
                                ).render(reply)

                    txt_chunks = self._split_message(txt_r)
                except Exception as e:
                    self.log.exception(
                        f"Error executing forwarded command '{effective_cmd}'"
                    )
                    self._publish_command_error(
                        chan,
                        msg_e,
                        reply_to,
                        effective_cmd,
                    )
                    return None

                try:
                    publish_chan = chan or self._sc_call('getChannel')
                    for chunk in txt_chunks:
                        reply_payload = self._build_message(
                            typ='Rep',
                            usr=msg_e.get('userName', ''),
                            host=msg_e.get('userHost', ''),
                            frm=reply_to,
                            cmd=effective_cmd,
                            args=chunk,
                        )
                        reply_payload['reply_to'] = reply_to
                        if msg_e.get('req_id'):
                            reply_payload['req_id'] = msg_e['req_id']
                        reply_msg = self._sign_envelope(reply_payload)
                        self._sc_call('publishPost', reply_msg, '', publish_chan)
                except Exception as e:
                    self.log.error(f"Error replying to command {cmd_name}: {e}")
            else:
                self.log.info(f"Command not available: {effective_cmd}")
        self.log.info("End manage command")
        return None

    def _publish_command_denied(self, chan, msg_e, reply_to, command):
        """Return a filtered command failure to the original requester."""
        reply_payload = self._build_message(
            typ='Rep',
            usr=msg_e.get('userName', ''),
            host=msg_e.get('userHost', ''),
            frm=reply_to,
            cmd=command,
            args="Access denied: You are not authorized to run this command.",
        )
        reply_payload['reply_to'] = reply_to
        if msg_e.get('req_id'):
            reply_payload['req_id'] = msg_e['req_id']
        try:
            self._sc_call(
                'publishPost',
                self._sign_envelope(reply_payload),
                '',
                chan or self._sc_call('getChannel'),
            )
        except Exception as e:
            self.log.error(f"Failed to publish command denial: {e}")

    def _publish_command_error(self, chan, msg_e, reply_to, command):
        """Return a generic signed failure for an unexpected command error."""
        reply_payload = self._build_message(
            typ='Rep',
            usr=msg_e.get('userName', ''),
            host=msg_e.get('userHost', ''),
            frm=reply_to,
            cmd=command,
            args=f"Remote command '{command}' failed unexpectedly.",
        )
        reply_payload['reply_to'] = reply_to
        if msg_e.get('req_id'):
            reply_payload['req_id'] = msg_e['req_id']
        try:
            self._sc_call(
                'publishPost',
                self._sign_envelope(reply_payload),
                '',
                chan or self._sc_call('getChannel'),
            )
        except Exception as e:
            self.log.error(f"Failed to publish command error: {e}")

    def manage_reply(self, *args):
        if len(args) == 3:
            chan, msg_e, msg = args
        elif len(args) == 2:
            msg_e, msg = args
            chan = self.sc.getChannel() if hasattr(self, 'sc') and self.sc else None
        else:
            return None

        post_id_key = getattr(self, 'id_post', 'ts')
        self.log.info(f"Start manage reply ({msg})")
        if isinstance(msg_e, dict):
            req_id = msg_e.get('req_id')
            if req_id:
                pending = self._get_pending_request(req_id)
                expected_peer = pending.get('peer_id') if pending else ''
                actual_peer = self._normalize_sender(msg_e.get('sender') or '')
                if (
                    not pending
                    or (expected_peer and actual_peer != expected_peer)
                ):
                    self._log_security_event(
                        'reply_rejected',
                        reason='unknown_or_unexpected_req_id',
                        req_id=req_id,
                        sender=actual_peer,
                        post_id=msg.get(post_id_key) if isinstance(msg, dict) else None,
                    )
                    try:
                        if isinstance(msg, dict) and post_id_key in msg:
                            self._sc_call('deletePostId', msg[post_id_key])
                    except Exception as e:
                        self.log.error(f"Failed to delete rejected reply post: {e}")
                    return None

                raw_args = msg_e.get('args', '')
                replies = urllib.parse.unquote(raw_args) if raw_args else ""
                msg_to = None
                try:
                    msg_to = self._bot.build_identifier(pending['recipient'])
                except Exception:
                    pass

                self._log_audit_event(
                    'Rep',
                    msg_e,
                    command=msg_e.get('cmd'),
                    outcome='accepted',
                    recipient=pending.get('recipient'),
                    post_id=msg.get(post_id_key) if isinstance(msg, dict) else None,
                )
                try:
                    if isinstance(msg, dict) and post_id_key in msg:
                        self._sc_call('deletePostId', msg[post_id_key])
                except Exception as e:
                    self.log.error(f"Failed to delete reply post: {e}")

                replies = replies.replace('_', r'\_')
                if msg_to and replies:
                    self.send(msg_to, replies)
                else:
                    self._log_security_event(
                        'reply_rejected',
                        reason='stored_recipient_invalid',
                        req_id=req_id,
                    )
                self._record_answered_req_id(req_id)
                return None

            self._log_security_event(
                'reply_rejected',
                reason='missing_req_id',
                post_id=msg.get(post_id_key) if isinstance(msg, dict) else None,
            )
            try:
                if isinstance(msg, dict) and post_id_key in msg:
                    self._sc_call('deletePostId', msg[post_id_key])
            except Exception as e:
                self.log.error(f"Failed to delete rejected reply post: {e}")

        return None

    def _normalize_user_host(self, host: str, keep_protocol: bool = False) -> str:
        """Strip Slack link markup from a userHost value.
        Slack may turn a plain URL like ``elmundoesimperfecto.com`` into
        ``<http://elmundoesimperfecto.com|elmundoesimperfecto.com>``.
        For signature consistency we want the raw host string.
        """
        result = host
        if not result:
            result = self.user_host or os.uname()[1]
        else:
            # Remove surrounding angle brackets
            if result.startswith('<') and result.endswith('>'):
                result = result[1:-1]
            # Slack format ``url|display`` – keep the display part if present
            if '|' in result:
                _, display = result.split('|', 1)
                result = display
        if not keep_protocol:
            if result.startswith('http://'):
                result = result[len('http://'):]
            if result.startswith('https://'):
                result = result[len('https://'):]
        return result


    def _normalize_sender(self, sender: str) -> str:
        """Strip Slack markup from a sender field.
        When the sender uses the ``username::userhost`` format, the host
        portion may be auto-linked by Slack, e.g.
        ``ftricas::<http://elmundoesimperfecto.com|elmundoesimperfecto.com>``.
        This normalizes only the host portion using ``_normalize_user_host``.
        """
        result = sender or ''
        if '::' in result:
            user_part, host_part = result.split('::', 1)
            result = f"{user_part}::{self._normalize_user_host(host_part)}"
        return result

    def _log_security_event(self, event, **fields):
        record = {'event': event, **fields}
        self.log.warning(f"security_event={json.dumps(record, sort_keys=True)}")

    def _log_audit_event(self, msg_type, msg_e, **fields):
        record = {
            'typ': msg_type,
            'sender': msg_e.get('sender'),
            'req_id': msg_e.get('req_id'),
            **fields,
        }
        self.log.info(f"AUDIT: {json.dumps(record, sort_keys=True)}")

    def _get_replay_window(self, msg_type):
        """Return the freshness window in seconds for the given message type."""
        if msg_type == 'Rep':
            key = 'reply_replay_window_sec'
            default = DEFAULT_REPLY_REPLAY_WINDOW_SEC
        else:
            key = 'replay_window_sec'
            default = DEFAULT_REPLAY_WINDOW_SEC

        configured = self.config.get(key) if self.config else None
        if (
            isinstance(configured, (int, float))
            and not isinstance(configured, bool)
            and configured > 0
        ):
            return float(configured)
        return float(default)

    def _storage_available(self):
        return bool(
            callable(getattr(self, 'is_open_storage', None))
            and self.is_open_storage()
        )

    def _load_replay_map(self, attr_name, storage_key, now):
        data = getattr(self, attr_name, None)
        if data is None:
            data = {}
            if self._storage_available():
                try:
                    stored = self.get(storage_key)
                    if isinstance(stored, dict):
                        data = dict(stored)
                except Exception:
                    data = {}
            setattr(self, attr_name, data)

        expired_keys = [
            k for k, exp in data.items()
            if not isinstance(exp, (int, float)) or exp <= now
        ]
        for k in expired_keys:
            data.pop(k, None)
        return data

    def _save_replay_map(self, attr_name, storage_key, data):
        setattr(self, attr_name, data)
        if self._storage_available():
            try:
                self[storage_key] = dict(data)
            except Exception as e:
                self.log.debug(f"Failed to persist {storage_key}: {e}")

    def _record_answered_req_id(self, req_id):
        if not req_id:
            return
        now = time.time()
        answered = self._load_replay_map('_answered_req_ids', 'answered_req_ids', now)
        answered[str(req_id)] = now + self._get_replay_window('Rep')
        self._save_replay_map('_answered_req_ids', 'answered_req_ids', answered)

    def _load_pending_requests(self, now=None):
        """Load and prune locally-created request routing records."""
        now = time.time() if now is None else now
        pending = getattr(self, '_pending_requests', None)
        if pending is None:
            pending = {}
            if self._storage_available():
                try:
                    stored = self.get('pending_requests')
                    if isinstance(stored, dict):
                        pending = dict(stored)
                except Exception:
                    pending = {}

        expired = [
            req_id for req_id, record in pending.items()
            if (
                not isinstance(record, dict)
                or not isinstance(record.get('expires_at'), (int, float))
                or record['expires_at'] <= now
                or not isinstance(record.get('recipient'), str)
                or not record['recipient']
            )
        ]
        for req_id in expired:
            pending.pop(req_id, None)
        self._save_pending_requests(pending)
        return pending

    def _save_pending_requests(self, pending):
        self._pending_requests = pending
        if self._storage_available():
            try:
                self['pending_requests'] = dict(pending)
            except Exception as e:
                self.log.debug(f"Failed to persist pending_requests: {e}")

    def _register_pending_request(self, req_id, recipient, peer_id=None):
        if not req_id or not recipient:
            return False
        now = time.time()
        pending = self._load_pending_requests(now)
        pending[str(req_id)] = {
            'recipient': str(recipient),
            'peer_id': str(peer_id) if peer_id else '',
            'created_at': now,
            'expires_at': now + self._get_replay_window('Rep'),
        }
        self._save_pending_requests(pending)
        return True

    def _get_pending_request(self, req_id):
        if not req_id:
            return None
        pending = self._load_pending_requests()
        record = pending.get(str(req_id))
        return dict(record) if isinstance(record, dict) else None

    def _remove_pending_request(self, req_id):
        if not req_id:
            return
        pending = self._load_pending_requests()
        if str(req_id) in pending:
            pending.pop(str(req_id), None)
            self._save_pending_requests(pending)

    def _check_replay(self, payload, msg_type, enforce_freshness=True, ttl_sec=None):
        """Validate timestamp freshness and single-use nonce for signed messages."""
        if not isinstance(payload, dict):
            return False, 'invalid_payload'

        ts = payload.get('ts')
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            return False, 'invalid_timestamp'

        now = time.time()
        window = self._get_replay_window(msg_type)
        if enforce_freshness:
            if abs(now - ts) > window:
                return False, 'stale_timestamp'
        elif ts - now > window:
            return False, 'future_timestamp'

        nonce = payload.get('nonce')
        if not isinstance(nonce, str) or not nonce.strip():
            return False, 'missing_nonce'

        sender = self._normalize_sender(payload.get('sender') or '')
        seen = self._load_replay_map('_seen_nonces', 'seen_nonces', now)
        cache_key = f"{sender}:{nonce}"
        if cache_key in seen:
            return False, 'duplicate_nonce'

        expiry_window = float(ttl_sec) if ttl_sec else window
        seen[cache_key] = now + expiry_window
        self._save_replay_map('_seen_nonces', 'seen_nonces', seen)
        return True, None

    def _handle_expired_own_command(self, msg_e, msg):
        """Delete an expired command sent by this bot and notify the requester once."""
        post_id_key = getattr(self, 'id_post', 'ts')
        if isinstance(msg, dict) and post_id_key in msg:
            try:
                self._sc_call('deletePostId', msg[post_id_key])
            except Exception as e:
                self.log.error(f"Failed to delete expired command post: {e}")

        now = time.time()
        sender = msg_e.get('sender') or ''
        nonce = msg_e.get('nonce') or ''
        req_id = msg_e.get('req_id')

        answered = self._load_replay_map('_answered_req_ids', 'answered_req_ids', now)
        already_answered = bool(req_id and str(req_id) in answered)

        seen = self._load_replay_map('_seen_nonces', 'seen_nonces', now)
        expired_key = f"expired:{sender}:{nonce}" if nonce else None
        already_notified = bool(expired_key and expired_key in seen)

        if not already_answered and not already_notified:
            if expired_key:
                seen[expired_key] = now + self._get_replay_window('Rep')
                self._save_replay_map('_seen_nonces', 'seen_nonces', seen)

            pending = self._get_pending_request(req_id)
            recipient = (
                pending.get('recipient')
                if pending
                else msg_e.get('reply_to') or msg_e.get('frm')
            )
            msg_to = None
            if recipient and recipient != '-':
                try:
                    msg_to = self._bot.build_identifier(recipient)
                except Exception:
                    msg_to = None

            if msg_to:
                cmd = msg_e.get('cmd', '')
                try:
                    self.send(msg_to, f"Forwarded command '{cmd}' timed out without a response.")
                except Exception as e:
                    self.log.error(f"Failed to send timeout notice: {e}")

        self._remove_pending_request(req_id)
        self._log_security_event(
            'expired_command_cleaned',
            command=msg_e.get('cmd'),
            sender=sender,
            post_id=msg.get(post_id_key) if isinstance(msg, dict) else None,
        )

    def manage_posts(self):
        self.log.info("Start manage posts")
        post_id_key = getattr(self, 'id_post', 'ts')

        # Skip processing if plugin is not fully configured
        if not hasattr(self, 'sc') or not self.sc:
            return None
        if not self.config and not self.channel:
            return None

        posts = []
        try:
            lock = getattr(self, '_sc_lock', None)
            if lock is None:
                lock = threading.RLock()
                self._sc_lock = lock
            with lock:
                self.sc.setPosts()
                posts = self.sc.getPosts() or []
        except Exception as e:
            self.log.error(f"Failed to fetch posts: {e}")
            posts = []

        for msg in posts:
            raw_text = msg.get('text') if isinstance(msg, dict) else None
            self.log.info(f"Raw: {raw_text}")
            payload = None
            verified = False
            is_signed = False
            if raw_text:
                payload, verified, is_signed = self._try_verify_envelope(raw_text)

            msg_e = None
            if verified:
                # Envelope signature verified
                if payload.get('typ') == 'KeyAnnounce':
                    sender = payload.get('sender')
                    pubkey = payload.get('pubkey')
                    if sender == self._get_bot_id():
                        self.log.debug("Skipping our own key announcement")
                        continue
                    self.log.debug(f"Sender: {sender} PubKey: {pubkey}")
                    if sender and pubkey:
                        keys = self._load_peer_keys()
                        existing_key = keys.get(sender)
                        security_level = self._get_security_level()
                        post_id = msg.get(post_id_key) if isinstance(msg, dict) else None
                        if existing_key == pubkey:
                            self.log.debug(
                                f"Ignoring duplicate key announcement for {sender}"
                            )
                        elif existing_key is None:
                            if security_level == 'strict':
                                self._log_security_event(
                                    'key_announce_rejected',
                                    sender=sender,
                                    reason='unknown_sender',
                                )
                            elif security_level == 'enrollment':
                                candidates = self._load_peer_key_candidates()
                                if self._candidate_pubkey(candidates.get(sender)) == pubkey:
                                    self.log.debug(
                                        f"Ignoring already-staged key candidate for {sender}"
                                    )
                                    continue
                                if not self._check_key_announce_replay(
                                    payload, sender, enforce_freshness=False, post_id=post_id
                                ):
                                    continue
                                candidates[sender] = pubkey
                                self._save_peer_key_candidates(candidates)
                                self.log.info(
                                    f"Stored untrusted peer key candidate for {sender} "
                                    f"(fingerprint={self._key_fingerprint(pubkey)})"
                                )
                            else:
                                if not self._check_key_announce_replay(
                                    payload, sender, enforce_freshness=True, post_id=post_id
                                ):
                                    continue
                                keys[sender] = pubkey
                                self._save_peer_keys(keys)
                                self.log.info(f"Stored peer public key for {sender}")
                        elif security_level == 'permissive':
                            if not self._check_key_announce_replay(
                                payload, sender, enforce_freshness=True, post_id=post_id
                            ):
                                continue
                            keys[sender] = pubkey
                            self._save_peer_keys(keys)
                            self._log_security_event(
                                'key_announce_replaced',
                                sender=sender,
                                reason='permissive_security_level',
                            )
                        else:
                            self._log_security_event(
                                'key_announce_rejected',
                                sender=sender,
                                reason='key_change_requires_approval',
                            )
                    continue  # Key announcement handled
                msg_e = payload
            else:
                self._capture_key_announce_candidate(raw_text)
                if is_signed:
                    self.log.warning("Dropping unverifiable signed message")
                else:
                    self.log.warning("Dropping unsigned message")
                continue

            # Normalize userHost in the payload to strip Slack markup
            if isinstance(msg_e, dict) and msg_e.get('userHost'):
                msg_e['userHost'] = self._normalize_user_host(msg_e['userHost'])

            # Determine message type and dispatch
            msg_type = msg_e.get('typ') or msg_e.get('type')
            if msg_type == 'Cmd':
                route_ok, route_reason = self._validate_forward_route(msg_e)
                if not route_ok:
                    self._log_security_event(
                        'forwarding_rejected',
                        reason=route_reason,
                        sender=msg_e.get('sender'),
                        command=msg_e.get('cmd'),
                        post_id=msg.get(post_id_key) if isinstance(msg, dict) else None,
                    )
                    continue
            if msg_type in ('Cmd', 'Rep'):
                replay_ok, replay_reason = self._check_replay(msg_e, msg_type)
                if not replay_ok:
                    ts = msg_e.get('ts')
                    is_own_expired_cmd = (
                        msg_type == 'Cmd'
                        and replay_reason == 'stale_timestamp'
                        and msg_e.get('sender') == self._get_bot_id()
                        and isinstance(ts, (int, float))
                        and not isinstance(ts, bool)
                        and (time.time() - ts) > self._get_replay_window('Cmd')
                    )
                    if is_own_expired_cmd:
                        self._handle_expired_own_command(msg_e, msg)
                    else:
                        self._log_security_event(
                            'replay_rejected',
                            reason=replay_reason,
                            typ=msg_type,
                            sender=msg_e.get('sender'),
                            command=msg_e.get('cmd'),
                            post_id=msg.get(post_id_key) if isinstance(msg, dict) else None,
                        )
                    continue

            if msg_type == 'Cmd':
                try:
                    self.manage_command(msg_e, msg)
                except Exception as e:
                    self.log.exception(f"Error handling Cmd post: {e}")
            elif msg_type == 'Rep':
                try:
                    self.manage_reply(msg_e, msg)
                except Exception as e:
                    self.log.exception(f"Error handling Rep post: {e}")
        return None

    def forward_command(self, mess, args):
        sender = getattr(mess, 'frm', 'unknown')
        self.log.info(f"Begin forward {mess} from {sender}")

        result = ""
        if not hasattr(self, 'sc') or not self.sc:
            result = "ErrForward is not configured. Please configure the plugin first."
        else:
            args_str = args.strip() if args else ""
            if not args_str:
                result = "Usage: forward <command> [args]"
            else:
                if ' ' in args_str:
                    cmd, _, new_args = args_str.partition(' ')
                else:
                    cmd = args_str
                    new_args = ""

                chan = self._sc_call('getChannel')
                if cmd.startswith('*'):
                    new_cmd = cmd[1:]
                    msg = {
                        'mess': mess,
                        'typ': 'Cmd',
                        'cmd': new_cmd,
                        'args': new_args,
                    }
                    self.broadcast_command(msg, new_cmd)
                    self.log.info(f"End forward broadcast for {mess}")
                    result = f"Broadcasted '{new_cmd}' to all bots on channel {chan}."
                else:
                    reply_to = str(
                        getattr(mess, 'reply_to', None)
                        or getattr(mess, 'frm', '')
                    )
                    route = self._forward_route(mess)
                    if route is None:
                        return "Forwarding hop limit reached; command was not forwarded."
                    payload = self._build_message(
                        frm=reply_to,
                        typ='Cmd',
                        cmd=cmd,
                        args=new_args,
                    )
                    payload['ttl'], payload['trace'] = route
                    payload['reply_to'] = reply_to
                    payload['exec_as'] = 'guest'
                    payload['req_id'] = uuid.uuid4().hex
                    self._register_pending_request(
                        payload['req_id'],
                        reply_to,
                    )
                    try:
                        msg_e = self._prepare_peer_message(payload)
                        self._sc_call('publishPost', msg_e, '', chan)
                        self.log.info(f"End forward {mess}")
                        result = f"Forwarded '{cmd}' to channel {chan}."
                    except Exception as e:
                        self._remove_pending_request(payload['req_id'])
                        self.log.error(f"Failed to forward command: {e}")
                        result = f"Failed to forward command: {e}"
        return result


    @botcmd
    def forward(self, mess, args):
        """
        Command forwarding to another bot
        """
        return self.forward_command(mess, args)

    @botcmd
    def fw(self, mess, args):
        """
        Command forwarding to another bot (abrv)
        """
        return self.forward_command(mess, args)

    def getBots(self):
        # FIXME: this does not belong here
        if not getattr(self, 'sc', None):
            return []

        lock = getattr(self, '_sc_lock', None)
        if lock is None:
            lock = threading.RLock()
            self._sc_lock = lock
        with lock:
            if not getattr(self.sc, 'posts', None):
                self.sc.setPosts()
            posts = self.sc.getPosts() or []

        bots = {}
        for msg in posts:
            text = msg.get('text', '') if isinstance(msg, dict) else ''
            if not isinstance(text, str):
                continue

            if text.lstrip().startswith('{'):
                try:
                    envelope = json.loads(text)
                except ValueError:
                    envelope = None
                if isinstance(envelope, dict):
                    msg_type = envelope.get('typ') or envelope.get('type')
                    if msg_type and msg_type != 'Msg':
                        continue
                    args = envelope.get('args', '')
                    if isinstance(args, str):
                        text = args

            match = re.search(
                r"Bot\s+'([^']+)'\s+online\..*?Commands\s+\[([^\]]+)\]",
                text,
            )
            if not match:
                continue

            name = match.group(1)
            command = match.group(2)[:1]
            if name and command and name not in bots:
                bots[name] = command

        return [f"[{command}] {name}" for name, command in bots.items()]

    @botcmd(name='listB', template='monospace')
    def list_bots_cmd(self, mess, args):
        """
        List bots connected to the Slack channel
        """
        if not hasattr(self, 'sc') or not self.sc:
            res = "ErrForward is not configured."
        else:
            try:
                bots = self.getBots() or []
                res = '\n'.join(bots)
            except Exception as e:
                res = f"Error listing bots: {e}"
        yield res

    def errforward_listb(self, mess, args):
        """Legacy Python API wrapper; not registered as a second bot command."""
        return '\n'.join(self.list_bots_cmd(mess, args))

    # Legacy CamelCase aliases for backwards compatibility
    prepareMessage = prepare_message
    extractArgs = extract_args
    broadcastCommand = broadcast_command
    manageCommand = manage_command
    manageReply = manage_reply
    managePosts = manage_posts
    forwardCommand = forward_command
    getMyIP = get_my_ip
