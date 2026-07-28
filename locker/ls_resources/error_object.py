from __future__ import absolute_import, division, print_function

from locker.ls_object import LSObject
from locker.util import merge_dicts


class ErrorObject(LSObject):
    def refresh_from(
        self,
        values,
        access_key_id=None,
        secret_access_key=None,
        partial=False,
        api_base=None,
        api_version=None,
        last_response=None,
    ):
        # Retain the legacy nullable documentation field for callers that
        # inspect ErrorObject, even when protocol v1 omits it.
        values = merge_dicts(
            {
                "doc_url": None,
            },
            values,
        )
        return super(ErrorObject, self).refresh_from(
            values,
            access_key_id,
            secret_access_key,
            partial,
            api_base,
            api_version,
            last_response,
        )
