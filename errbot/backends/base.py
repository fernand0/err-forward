"""Base classes for errbot stubs used in tests.
Message: simple container with frm and body attributes.
Identifier: placeholder class.
"""

class Identifier:
    pass

class Message:
    def __init__(self, frm=None, body=""):
        self.frm = frm
        self.body = body
    def __repr__(self):
        return f"Message(frm={self.frm!r}, body={self.body!r})"
