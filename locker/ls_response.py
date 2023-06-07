from __future__ import absolute_import, division, print_function

import json
from collections import OrderedDict


class LSResponseBase(object):
    def __init__(self, code, headers):
        self.code = code
        self.headers = headers

    @property
    def request_id(self):
        try:
            return self.headers["request-id"]
        except KeyError:
            return None


class LSResponse(LSResponseBase):
    def __init__(self, body, code, headers):
        super().__init__(code, headers)
        self.body = body
        self.data = json.loads(body, object_pairs_hook=OrderedDict)
