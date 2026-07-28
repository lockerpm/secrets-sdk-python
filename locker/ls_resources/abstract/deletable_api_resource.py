from __future__ import absolute_import, division, print_function

from locker import error
from locker.ls_resources.abstract.api_resource import APIResource


class DeletableAPIResource(APIResource):
    @classmethod
    def _cls_delete(cls, sid, **params):
        del sid, params
        raise error.InvalidRequestError(
            "delete is not supported by Locker SDK protocol v1",
            "operation",
        )

    # @util.class_method_variant("_cls_delete")
    def delete(self, **params):
        del params
        raise error.InvalidRequestError(
            "delete is not supported by Locker SDK protocol v1",
            "operation",
        )
