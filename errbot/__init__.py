class ValidationException(Exception):
    pass

class Message:
    def __init__(self, frm=None, body=''):
        self.frm = frm
        self.body = body

class Identifier:
    def __init__(self, id_str=''):
        self.id_str = id_str
    def __str__(self):
        return self.id_str

from .botplugin import BotPlugin, botcmd
