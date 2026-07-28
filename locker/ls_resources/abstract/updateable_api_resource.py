from __future__ import absolute_import, division, print_function

from locker import error
from locker.ls_resources.abstract.api_resource import APIResource


class UpdateableAPIResource(APIResource):
    @classmethod
    def modify(cls, **params):
        del params
        raise error.InvalidRequestError(
            "generic resource updates are not supported by protocol v1",
            "operation",
        )
