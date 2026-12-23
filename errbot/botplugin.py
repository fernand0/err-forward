"""Minimal test shim for errbot.botplugin."""

import re
import time

class BotPlugin:
    """Simple base class for plugins used in tests."""
    def __init__(self, bot=None):
        self._bot = bot
        self.config = {}
        self.log = self._get_logger()

    @property
    def bot_config(self):
        return getattr(self._bot, 'bot_config', None)

    def __getitem__(self, key):
        return getattr(self, key, None)

    def __setitem__(self, key, value):
        setattr(self, key, value)

    def _get_logger(self):
        import logging
        logger = logging.getLogger(self.__class__.__name__)
        if not logger.handlers:
            handler = logging.StreamHandler()
            formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
            handler.setFormatter(formatter)
            logger.addHandler(handler)
            logger.setLevel(logging.DEBUG)
        return logger

    # Stub methods referenced in plugin
    def start_poller(self, interval, callback):
        # No-op for testing
        pass

    def activate(self):
        pass

    def configure(self, configuration):
        self.config = configuration

    def get_configuration_template(self):
        return {}

    def check_configuration(self, configuration):
        return None

    def getBots(self, channel="tavern-of-the-bots"):
        """Return bot announcements from the configured social channel."""
        if not self.sc:
            return []

        old_channel = getattr(self.sc, 'channel', None)
        try:
            if not getattr(self.sc, 'getPosts', lambda: [])():
                self.sc.setChannel(channel)
                self.sc.setPosts()
            posts = self.sc.getPosts() or []
        finally:
            if old_channel is not None:
                self.sc.channel = old_channel

        bots = {}
        for post in posts:
            text = post.get('text', '') if isinstance(post, dict) else ''
            if 'Hello' not in text:
                continue

            name_match = re.search(r'Name:\s*"([^"]+)', text)
            ip_match = re.search(r'IP:\s*(\S+)', text)
            command_match = re.search(r'\[([^\]]*)\]', text)
            if not (name_match and ip_match and command_match):
                continue

            name = name_match.group(1)
            command = command_match.group(1)[:1]
            date = self._bot_announcement_date(post)
            if date is not None and name not in bots:
                bots[name] = (ip_match.group(1).rstrip('.,;'), command, date)

        return [
            f"{date} [{command}] {ip} {name}"
            for name, (ip, command, date) in bots.items()
        ]

    def _bot_announcement_date(self, post):
        if 'sent' in post:
            return str(post['sent'])[:10]
        try:
            date = time.localtime(float(post['ts']))
            return f"{date.tm_year}-{date.tm_mon}-{date.tm_mday}"
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            return None

    get_bots = getBots


def botcmd(
    func=None,
    *,
    name=None,
    template=None,
    split_args_with="",
    admin_only=False,
):
    """Decorator stub that mirrors the real errbot botcmd signature."""
    def decorator(f):
        f._err_command_split_args_with = split_args_with
        f._err_command_template = template
        f._err_command_name = name or f.__name__
        f._err_command_flow_only = False
        f._err_command_admin_only = admin_only
        return f

    return decorator(func) if func is not None else decorator
