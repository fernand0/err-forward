import base64
from collections.abc import Mapping
import difflib
import hashlib
import importlib
import inspect
import json
import math

import os
import pwd
import socket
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

# Maximum message length for platforms like Slack
MAX_MESSAGE_LENGTH = 3800  # Slightly less than 4000 to allow for JSON overhead

# Default replay-protection windows and key-request cooldown (seconds)
DEFAULT_REPLAY_WINDOW_SEC = 300
DEFAULT_REPLY_REPLAY_WINDOW_SEC = 3600
DEFAULT_KEY_REQUEST_COOLDOWN_SEC = 300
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

    channel = None
    sc = None
    id_post = 'ts'
    idPost = 'ts'
    user_name = None
    user_host = None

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
        # Restore normalized sender, target and userHost so payload matches what was signed
        if sender:
            payload['sender'] = sender
        if isinstance(payload.get('target'), str) and payload['target']:
            payload['target'] = self._normalize_sender(payload['target'])
        if payload.get('userHost'):
            payload['userHost'] = self._normalize_user_host(payload['userHost'])
        return payload, sender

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
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            return False
        except Exception as e:
            self.log.debug(f"Failed to validate key candidate: {type(e).__name__}: {e}")
            return False

        candidates = self._load_peer_key_candidates()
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
                    if (
                        payload.get('typ') == 'KeyAnnounce'
                        and payload.get('pubkey')
                        and (
                            security_level == 'permissive'
                            or (security_level == 'enrollment' and sender not in peer_keys)
                        )
                    ):
                        pub_b64 = payload.get('pubkey')
                    elif sender == own_bot_id:
                        pub_b64 = self._get_own_public_key_b64() or peer_keys.get(sender)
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


    def _cleanup_own_startup_posts(self, types=('Msg', 'KeyAnnounce'), posts=None):
        """Delete previous startup posts of the given types from this bot."""
        deleted = 0
        if hasattr(self, 'sc') and self.sc:
            if posts is None:
                try:
                    self.sc.setPosts()
                    posts = self.sc.getPosts() or []
                except Exception as e:
                    self.log.error(f"Failed to fetch posts for startup cleanup: {e}")
                    posts = []

            bot_id = self._normalize_sender(self._get_bot_id() or '')
            for msg in posts:
                if not isinstance(msg, dict) or self.id_post not in msg:
                    continue
                raw_text = msg.get('text')
                if not raw_text:
                    continue

                payload, _, is_signed = self._try_verify_envelope(raw_text)
                msg_e = payload if is_signed else self.extract_args(msg)
                if not isinstance(msg_e, dict):
                    continue

                msg_type = msg_e.get('typ') or msg_e.get('type')
                if msg_type not in types:
                    continue

                sender = self._normalize_sender(msg_e.get('sender') or '')
                user_host = self._normalize_user_host(msg_e['userHost']) if msg_e.get('userHost') else ''
                is_own_sender = bool(bot_id and sender == bot_id)
                is_own_identity = bool(
                    not sender
                    and self.user_name
                    and self.user_host
                    and msg_e.get('userName') == self.user_name
                    and user_host == self.user_host
                )

                if is_own_sender or is_own_identity:
                    try:
                        self.sc.deletePostId(msg[self.id_post])
                        deleted += 1
                    except Exception as e:
                        self.log.error(f"Failed to delete startup post {msg[self.id_post]}: {e}")

            if deleted:
                self.log.info(f"Cleaned up {deleted} previous startup post(s)")
        return deleted

    def _build_key_announce(self):
        """Build a signed KeyAnnounce JSON envelope, including prev_sig when rotating."""
        private_key = self._load_private_key()
        pub_bytes = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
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
            key_announce_payload['sig'] = self._sign_payload_with_key(
                dict(key_announce_payload),
                private_key,
            )
            key_announce = json.dumps(key_announce_payload)
        return key_announce

    def _resolve_channel(self, chan=None):
        """Safely resolve the target channel without letting getChannel() raise."""
        def _valid_channel(value):
            if isinstance(value, bool) or value is None:
                return None
            if isinstance(value, str):
                return value if value.strip() else None
            return str(value) if value else None

        resolved = _valid_channel(chan)
        if resolved:
            return resolved

        if hasattr(self, 'sc') and self.sc:
            try:
                resolved = _valid_channel(self.sc.getChannel())
                if resolved:
                    return resolved
            except Exception as e:
                self.log.error(f"Failed to resolve channel from client: {e}")

        resolved = _valid_channel(self.channel)
        if resolved:
            return resolved

        if isinstance(self.config, Mapping):
            resolved = _valid_channel(self.config.get('channel'))
            if resolved:
                return resolved

        return None

    @staticmethod
    def _is_publish_failure(result):
        """Return True when a socialModules publishPost() result indicates failure."""
        if result is False:
            return True
        if isinstance(result, Mapping):
            if result.get('success') is False or result.get('ok') is False:
                return True
        if isinstance(result, str) and result.strip().lower().startswith('fail'):
            return True
        return False

    def _publish_key_announce(self, chan=None, cleanup_posts=None, cleanup_existing=False):
        """Publish this bot's signed KeyAnnounce message to the channel."""
        if not hasattr(self, 'sc') or not self.sc:
            return False
        target_chan = self._resolve_channel(chan)
        if not target_chan:
            self.log.error("Failed to publish key announcement: unable to resolve channel")
            return False
        try:
            key_announce = self._build_key_announce()
        except Exception as e:
            self.log.error(f"Failed to build key announcement: {e}")
            return False

        prior_posts = None
        if cleanup_posts is not None:
            prior_posts = list(cleanup_posts)
        elif cleanup_existing:
            try:
                self.sc.setPosts()
                prior_posts = list(self.sc.getPosts() or [])
            except Exception as e:
                self.log.error(
                    f"Failed to fetch posts for key announcement cleanup: {e}"
                )
                prior_posts = []

        try:
            publish_result = self.sc.publishPost(key_announce, '', target_chan)
        except Exception as e:
            self.log.error(f"Failed to publish key announcement: {e}")
            return False

        if self._is_publish_failure(publish_result):
            self.log.error(f"Failed to publish key announcement: {publish_result}")
            return False

        if prior_posts:
            try:
                self._cleanup_own_startup_posts(
                    types=('KeyAnnounce',),
                    posts=prior_posts,
                )
            except Exception as e:
                self.log.error(f"Failed to clean up previous key announcements: {e}")

        return True

    def _publish_startup_posts(self, chan):
        """Publish signed activation (Hello!) and KeyAnnounce posts to the channel."""
        bot_prefix = getattr(self._bot.bot_config, 'BOT_PREFIX', '!')
        bot_identifier = self._get_bot_id()
        ip_info = (
            f" IP: {self.get_my_ip()}."
            if self.config.get('announce_ip', False)
            else ""
        )

        hello_payload = self._build_message(
            typ='Msg',
            args=f"Bot '{bot_identifier}' online.{ip_info} Commands [{bot_prefix}].",
        )
        try:
            self.sc.publishPost(self._sign_envelope(hello_payload), '', chan)
        except Exception as e:
            self.log.error(f"Failed to publish activation message: {e}")
        self._publish_key_announce(chan)
        return None

    def activate(self):
        """
        Triggers on plugin activation
        """
        self.log.info("Super activation")
        super().activate()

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
                self.sc.setChannel(chan)
                self._cleanup_own_startup_posts()
                self._publish_startup_posts(chan)

                self.start_poller(60, self.manage_posts)
                self.log.info("ErrForward has been activated")
                self.log.info(f"chanAct {self.sc.getChannel()}")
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
            'key_request_cooldown_sec': DEFAULT_KEY_REQUEST_COOLDOWN_SEC,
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

        for window_key in ('replay_window_sec', 'reply_replay_window_sec', 'key_request_cooldown_sec'):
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

    @botcmd(name='request_key', admin_only=True)
    def request_key(self, mess, args):
        """Request a peer's public key (or broadcast) in the common channel."""
        if not hasattr(self, 'sc') or not self.sc:
            yield "ErrForward is not configured. Please configure the plugin first."
            return

        parts = args if isinstance(args, (list, tuple)) else str(args or '').split()
        if len(parts) > 1:
            yield "Usage: !request_key [bot_id]"
            return

        target = self._normalize_sender(str(parts[0]).strip()) if parts else ''
        own_bot_id = self._normalize_sender(self._get_bot_id() or '')
        if target and own_bot_id and target == own_bot_id:
            yield "Refusing to request our own public key."
            return

        chan = self._resolve_channel()
        if not chan:
            yield "Failed to publish key request: unable to resolve channel."
            return
        sent = self._publish_key_request(
            target=target or None,
            chan=chan,
            enforce_cooldown=False,
        )
        if not sent:
            yield "Failed to publish key request."
        elif target:
            yield f"Requested public key for '{target}' on channel {chan}."
        else:
            yield f"Broadcasted public key request on channel {chan}."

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
            chan = self.sc.getChannel()
            try:
                list_bots = self.getBots(chan) or []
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
                    payload['reply_to'] = reply_to
                    payload['exec_as'] = 'guest'
                    payload['req_id'] = uuid.uuid4().hex
                    msg_j = self._prepare_peer_message(payload)
                    self.sc.publishPost(msg_j, '', chan)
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
            chan = self._resolve_channel()
        else:
            return None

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
            if msg_e.get('exec_as'):
                sender = self._build_forward_proxy()
            else:
                sender_str = msg_e.get('frm')
                try:
                    sender = (
                        self._bot.build_identifier(sender_str)
                        if sender_str and sender_str != '-'
                        else None
                    )
                except Exception:
                    sender = None

            if sender is None:
                self._log_security_event(
                    'command_sender_substituted',
                    reason='missing_or_invalid_sender',
                    command=cmd_name,
                    post_id=msg.get(self.id_post) if isinstance(msg, dict) else None,
                    execution_identity='none',
                )

            try:
                if isinstance(msg, dict) and self.id_post in msg:
                    self.sc.deletePostId(msg[self.id_post])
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

                    # Split long replies into chunks
                    txt_chunks = self._split_message(txt_r)
                    publish_chan = self._resolve_channel(chan)
                    if not publish_chan:
                        self.log.error(
                            f"Failed to reply to command {cmd_name}: unable to resolve channel"
                        )
                        return None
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
                        self.sc.publishPost(reply_msg, '', publish_chan)
                except Exception as e:
                    self.log.error(f"Error executing or replying to command {cmd_name}: {e}")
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
            target_chan = self._resolve_channel(chan)
            if not target_chan:
                self.log.error("Failed to publish command denial: unable to resolve channel")
                return
            self.sc.publishPost(
                self._sign_envelope(reply_payload),
                '',
                target_chan,
            )
        except Exception as e:
            self.log.error(f"Failed to publish command denial: {e}")

    def manage_reply(self, *args):
        if len(args) == 3:
            chan, msg_e, msg = args
        elif len(args) == 2:
            msg_e, msg = args
            chan = self._resolve_channel()
        else:
            return None

        self.log.info(f"Start manage reply ({msg})")
        if isinstance(msg_e, dict):
            if msg_e.get('userHost'):
                msg_e['userHost'] = self._normalize_user_host(msg_e['userHost'])

            target_name = msg_e.get('userName')
            target_host = msg_e.get('userHost')
            legacy_bot_id = self._get_bot_id()
            is_current_target = (
                target_name == self.user_name and target_host == self.user_host
            )
            is_legacy_target = (
                target_name == legacy_bot_id and target_host == 'err-forward'
            )
            self.log.info(f"Username: {self.user_name} Userhost: {self.user_host}"
                          f" Target: {target_name} Target host: {target_host}"
                          f" Legacy: {legacy_bot_id}")

            # Versions using bot_id addressed replies as <bot_id>@err-forward.
            if is_current_target or is_legacy_target:
                self.log.info(f"It's for me ({self.user_name}@{self.user_host})")
                raw_args = msg_e.get('args', '')
                replies = urllib.parse.unquote(raw_args) if raw_args else ""

                frm = msg_e.get('reply_to') or msg_e.get('frm')
                # Determine the requested recipient without administrator fallback.
                msg_to = None
                if frm and frm != '-':
                    try:
                        msg_to = self._bot.build_identifier(frm)
                    except Exception:
                        msg_to = None

                if not msg_to:
                    self._log_security_event(
                        'reply_rejected',
                        reason='missing_or_invalid_recipient',
                        post_id=msg.get(self.id_post) if isinstance(msg, dict) else None,
                        target=target_name,
                    )

                try:
                    if isinstance(msg, dict) and self.id_post in msg:
                        self.sc.deletePostId(msg[self.id_post])
                except Exception as e:
                    self.log.error(f"Failed to delete reply post: {e}")

                # Safe markdown escaping without Python 3.12 syntax warning
                replies = replies.replace('_', r'\_')

                if msg_to and replies:
                    self.send(msg_to, replies)
                else:
                    self.log.warning(f"No recipient found for reply: {replies}")

                req_id = msg_e.get('req_id')
                if req_id:
                    self._record_answered_req_id(req_id)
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

    def _get_key_request_cooldown(self):
        """Return the cooldown window in seconds for KeyRequest throttling."""
        configured = self.config.get('key_request_cooldown_sec') if self.config else None
        if (
            isinstance(configured, (int, float))
            and not isinstance(configured, bool)
            and configured > 0
        ):
            return float(configured)
        return float(DEFAULT_KEY_REQUEST_COOLDOWN_SEC)

    def _is_key_request_payload(self, raw_or_payload):
        """Return True if raw JSON text or a parsed dict represents a KeyRequest."""
        envelope = None
        if isinstance(raw_or_payload, dict):
            envelope = raw_or_payload
        elif isinstance(raw_or_payload, str):
            try:
                parsed = json.loads(raw_or_payload)
                if isinstance(parsed, dict):
                    envelope = parsed
            except (json.JSONDecodeError, TypeError, ValueError):
                return False
        return bool(isinstance(envelope, dict) and envelope.get('typ') == 'KeyRequest')

    def _is_fresh_timestamp(self, ts, msg_type, now=None):
        """Validate that an envelope timestamp is finite and within its replay window."""
        if (
            not isinstance(ts, (int, float))
            or isinstance(ts, bool)
            or not math.isfinite(ts)
        ):
            return False, 'invalid_timestamp'
        current = time.time() if now is None else now
        window = self._get_replay_window(msg_type)
        if abs(current - ts) > window:
            return False, 'stale_timestamp'
        return True, None

    def _publish_key_request(self, target=None, chan=None, enforce_cooldown=True):
        """Publish a KeyRequest (targeted or broadcast) subject to per-target cooldown."""
        if not hasattr(self, 'sc') or not self.sc:
            return False

        target_id = (
            self._normalize_sender(str(target).strip())
            if isinstance(target, str) and target.strip()
            else ''
        )
        own_bot_id = self._normalize_sender(self._get_bot_id() or '')
        if target_id and own_bot_id and target_id == own_bot_id:
            return False

        now = time.time()
        cooldown = self._get_key_request_cooldown()
        cooldowns = getattr(self, '_last_key_request_ts', None)
        if not isinstance(cooldowns, dict):
            cooldowns = {}
            self._last_key_request_ts = cooldowns

        expired_targets = [
            key for key, ts in cooldowns.items()
            if not isinstance(ts, (int, float)) or (now - ts) >= cooldown or now < ts
        ]
        for key in expired_targets:
            cooldowns.pop(key, None)

        target_key = target_id or '*'
        if enforce_cooldown:
            last_ts = cooldowns.get(target_key)
            if isinstance(last_ts, (int, float)) and 0 <= (now - last_ts) < cooldown:
                self.log.debug(
                    f"Skipping KeyRequest for '{target_key}' due to cooldown"
                )
                return False

        target_chan = self._resolve_channel(chan)
        if not target_chan:
            self.log.error(
                f"Failed to publish key request for '{target_key}': unable to resolve channel"
            )
            return False

        try:
            payload = self._build_message(typ='KeyRequest')
            payload.update({
                'ver': 1,
                'ts': int(now),
                'nonce': uuid.uuid4().hex,
                'sender': own_bot_id,
            })
            if target_id:
                payload['target'] = target_id
            post_body = self._prepare_peer_message(payload)
            publish_result = self.sc.publishPost(post_body, '', target_chan)
        except Exception as e:
            self.log.error(f"Failed to publish key request for '{target_key}': {e}")
            return False

        if self._is_publish_failure(publish_result):
            self.log.error(
                f"Failed to publish key request for '{target_key}': {publish_result}"
            )
            return False

        cooldowns[target_key] = now
        self.log.info(
            f"Published KeyRequest for '{target_key}' on channel {target_chan}"
        )
        return True

    def _maybe_request_peer_key(self, payload):
        """Request a peer's public key when a fresh unverifiable signed message arrives."""
        if not isinstance(payload, dict):
            return False
        msg_type = payload.get('typ') or payload.get('type')
        if msg_type in ('KeyAnnounce', 'KeyRequest'):
            return False
        raw_sender = payload.get('sender')
        if not isinstance(raw_sender, str):
            return False
        sender = self._normalize_sender(raw_sender).strip()
        own_bot_id = self._normalize_sender(self._get_bot_id() or '')
        if not sender or (own_bot_id and sender == own_bot_id):
            return False
        ts_ok, ts_reason = self._is_fresh_timestamp(payload.get('ts'), msg_type)
        if not ts_ok:
            self.log.debug(
                f"Skipping KeyRequest for '{sender}' due to {ts_reason} on "
                f"{msg_type or 'unknown'} message"
            )
            return False
        return self._publish_key_request(target=sender)

    def _handle_key_request(self, raw_or_payload, msg=None, posts=None):
        """Handle a KeyRequest addressed to this bot or broadcast to the channel."""
        envelope = None
        if isinstance(raw_or_payload, dict):
            envelope = raw_or_payload
        elif isinstance(raw_or_payload, str):
            try:
                parsed = json.loads(raw_or_payload)
                if isinstance(parsed, dict):
                    envelope = parsed
            except (json.JSONDecodeError, TypeError, ValueError):
                return False
        if not isinstance(envelope, dict) or envelope.get('typ') != 'KeyRequest':
            return False

        raw_sender = envelope.get('sender')
        if not isinstance(raw_sender, str):
            self._log_security_event('key_request_rejected', reason='missing_sender')
            return False
        sender = self._normalize_sender(raw_sender).strip()
        if not sender:
            self._log_security_event('key_request_rejected', reason='missing_sender')
            return False

        own_bot_id = self._normalize_sender(self._get_bot_id() or '')
        if own_bot_id and sender == own_bot_id:
            self.log.debug("Ignoring our own KeyRequest")
            return False

        raw_target = envelope.get('target')
        if raw_target is not None:
            if not isinstance(raw_target, str):
                self._log_security_event(
                    'key_request_rejected',
                    sender=sender,
                    reason='invalid_target',
                )
                return False
            target = self._normalize_sender(raw_target).strip()
        else:
            target = ''

        if target and own_bot_id and target != own_bot_id:
            self.log.debug(f"Ignoring KeyRequest targeted at '{target}'")
            return False

        now = time.time()
        window = self._get_replay_window('KeyRequest')
        ts = envelope.get('ts')
        ts_ok, ts_reason = self._is_fresh_timestamp(ts, 'KeyRequest', now=now)
        if not ts_ok:
            self._log_security_event(
                'key_request_rejected',
                sender=sender,
                reason=ts_reason,
            )
            return False

        nonce = envelope.get('nonce')
        if isinstance(nonce, str) and nonce.strip():
            dedup_key = f"{sender}:{nonce.strip()}"
        elif isinstance(msg, dict) and self.id_post in msg and msg[self.id_post] is not None:
            dedup_key = f"post:{msg[self.id_post]}"
        else:
            dedup_key = None

        seen = self._load_replay_map('_seen_key_requests', 'seen_key_requests', now)
        if dedup_key and dedup_key in seen:
            self.log.debug(f"Ignoring already-processed KeyRequest from '{sender}'")
            return False

        cooldown = self._get_key_request_cooldown()
        dedup_exp = max(now + max(cooldown, window), ts + window + 1)
        last_ts = getattr(self, '_last_key_announce_ts', None)
        if isinstance(last_ts, (int, float)) and 0 <= (now - last_ts) < cooldown:
            self.log.debug(
                f"Throttling KeyAnnounce response to KeyRequest from '{sender}'"
            )
            if dedup_key:
                seen[dedup_key] = dedup_exp
                self._save_replay_map('_seen_key_requests', 'seen_key_requests', seen)
            return False

        if not hasattr(self, 'sc') or not self.sc:
            return False
        chan = self._resolve_channel()
        if not chan:
            self.log.error(
                f"Failed to respond to KeyRequest from '{sender}': unable to resolve channel"
            )
            return False
        published = self._publish_key_announce(
            chan=chan,
            cleanup_posts=posts,
            cleanup_existing=True,
        )
        if not published:
            return False

        self._last_key_announce_ts = now
        if dedup_key:
            seen[dedup_key] = dedup_exp
            self._save_replay_map('_seen_key_requests', 'seen_key_requests', seen)
        self.log.info(
            f"Published KeyAnnounce in response to KeyRequest from '{sender}'"
        )
        return True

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

    def _check_replay(self, payload, msg_type):
        """Validate timestamp freshness and single-use nonce for Cmd/Rep messages."""
        if not isinstance(payload, dict):
            return False, 'invalid_payload'

        ts = payload.get('ts')
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            return False, 'invalid_timestamp'

        now = time.time()
        window = self._get_replay_window(msg_type)
        if abs(now - ts) > window:
            return False, 'stale_timestamp'

        nonce = payload.get('nonce')
        if not isinstance(nonce, str) or not nonce.strip():
            return False, 'missing_nonce'

        sender = payload.get('sender') or ''
        seen = self._load_replay_map('_seen_nonces', 'seen_nonces', now)
        cache_key = f"{sender}:{nonce}"
        if cache_key in seen:
            return False, 'duplicate_nonce'

        seen[cache_key] = now + window
        self._save_replay_map('_seen_nonces', 'seen_nonces', seen)
        return True, None

    def _handle_expired_own_command(self, msg_e, msg):
        """Delete an expired command sent by this bot and notify the requester once."""
        if isinstance(msg, dict) and self.id_post in msg:
            try:
                self.sc.deletePostId(msg[self.id_post])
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

            recipient = msg_e.get('reply_to') or msg_e.get('frm')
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

        self._log_security_event(
            'expired_command_cleaned',
            command=msg_e.get('cmd'),
            sender=sender,
            post_id=msg.get(self.id_post) if isinstance(msg, dict) else None,
        )

    def manage_posts(self):
        self.log.info("Start manage posts")

        # Skip processing if plugin is not fully configured
        if not hasattr(self, 'sc') or not self.sc:
            return None
        if not self.config and not self.channel:
            return None

        posts = []
        try:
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
                        if existing_key is None:
                            if self._get_security_level() == 'strict':
                                self._log_security_event(
                                    'key_announce_rejected',
                                    sender=sender,
                                    reason='unknown_sender',
                                )
                                continue
                            if self._get_security_level() == 'enrollment':
                                candidates = self._load_peer_key_candidates()
                                candidates[sender] = pubkey
                                self._save_peer_key_candidates(candidates)
                                self.log.info(
                                    f"Stored untrusted peer key candidate for {sender} "
                                    f"(fingerprint={self._key_fingerprint(pubkey)})"
                                )
                            else:
                                keys[sender] = pubkey
                                self._save_peer_keys(keys)
                                self.log.info(f"Stored peer public key for {sender}")
                        elif existing_key == pubkey:
                            self.log.debug(
                                f"Ignoring duplicate key announcement for {sender}"
                            )
                        elif self._get_security_level() == 'permissive':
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
                if payload.get('typ') == 'KeyRequest':
                    try:
                        self._handle_key_request(payload, msg, posts=posts)
                    except Exception as e:
                        self.log.exception(f"Error handling KeyRequest post: {e}")
                    continue
                msg_e = payload
            else:
                try:
                    self._capture_key_announce_candidate(raw_text)
                except Exception as e:
                    self.log.exception(f"Error capturing KeyAnnounce candidate: {e}")
                key_request_input = payload if payload is not None else raw_text
                if self._is_key_request_payload(key_request_input):
                    try:
                        self._handle_key_request(key_request_input, msg, posts=posts)
                    except Exception as e:
                        self.log.exception(f"Error handling KeyRequest post: {e}")
                elif is_signed:
                    self.log.warning("Dropping unverifiable signed message")
                    try:
                        self._maybe_request_peer_key(payload)
                    except Exception as e:
                        self.log.exception(f"Error requesting peer key: {e}")
                else:
                    self.log.warning("Dropping unsigned message")
                continue

            # Normalize userHost in the payload to strip Slack markup
            if isinstance(msg_e, dict) and msg_e.get('userHost'):
                msg_e['userHost'] = self._normalize_user_host(msg_e['userHost'])

            # Determine message type and dispatch
            msg_type = msg_e.get('typ') or msg_e.get('type')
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
                            post_id=msg.get(self.id_post) if isinstance(msg, dict) else None,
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

                chan = self.sc.getChannel()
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
                    payload = self._build_message(
                        frm=reply_to,
                        typ='Cmd',
                        cmd=cmd,
                        args=new_args,
                    )
                    payload['reply_to'] = reply_to
                    payload['exec_as'] = 'guest'
                    payload['req_id'] = uuid.uuid4().hex
                    msg_e = self._prepare_peer_message(payload)
                    try:
                        self.sc.publishPost(msg_e, '', chan)
                        self.log.info(f"End forward {mess}")
                        result = f"Forwarded '{cmd}' to channel {chan}."
                    except Exception as e:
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

    def getBots(self, channel="tavern-of-the-bots"):
        # FIXME: this does not belong here
        if not self.sc.posts:
            oldChan = self.sc.getChannel()
            self.sc.setChannel(channel)
            self.sc.setPosts()
            self.sc.channel = oldChan
        msgs = {}
        theBots = []
        for msg in self.sc.getPosts():
            if msg["text"].find("Bot") >= 0:
                posN = msg["text"].find("Bot ") + 4
                posFN = msg["text"].find("'", posN+1)
                name = msg["text"][posN + 1 : posFN]
                posC = msg["text"].find("[")
                command = msg["text"][posC + 1 : posC + 2]
                # posN = msg["text"].find("Name:") + 6
                # posFN = msg["text"].find('"', posN)
                # posI = msg["text"].find("IP:") + 4
                # posFI = msg["text"].find(" ", posI + 1) - 1
                # posC = msg["text"].find("[")
                # name = msg["text"][posN:posFN]
                # ip = msg["text"][posI:posFI]
                # command = msg["text"][posC + 1 : posC + 2]
                # if name not in msgs:
                #     theTime = "%d-%d-%d" % time.localtime(float(msg["ts"]))[:3]
                #     msgs[name] = (ip, command, theTime)
                theBots.append(f"[{command}] {name}")
        #for name in msgs:
        #    a, b, c = msgs[name]
        #    theBots.append("{2} [{1}] {0} {3}".format(a, b, c, name))

        return theBots


    @botcmd(name='listB', template='monospace')
    def list_bots_cmd(self, mess, args):
        """
        List bots connected to the Slack channel
        """
        res = None
        self.log.info(f"1.")
        chan = self.sc.getChannel() if hasattr(self, 'sc') and self.sc else None
        self.log.info(f"2.")
        if not hasattr(self, 'sc') or not self.sc:
            res = "ErrForward is not configured."
        else:
            bots = None
            try:
                bots = self.getBots(chan) or []
                res = '\n'.join(bots)
            except Exception as e:
                res = f"Error listing bots: {e}"
        yield res

    def errforward_listb(self, mess, args):
        """Legacy Python API wrapper; not registered as a second bot command."""
        res = self.list_bots_cmd(mess, args)
        yield res['text']

    # Legacy CamelCase aliases for backwards compatibility
    prepareMessage = prepare_message
    extractArgs = extract_args
    broadcastCommand = broadcast_command
    manageCommand = manage_command
    manageReply = manage_reply
    managePosts = manage_posts
    forwardCommand = forward_command
    getMyIP = get_my_ip
