from __future__ import absolute_import, division, print_function

from locker.ls_resources.abstract.api_resource import APIResource


class CreateableAPIResource(APIResource):
    @classmethod
    def create(cls, access_key=None, api_base=None, api_version=None, **params):
        return cls._static_call(
            cls.class_cli(),
            access_key,
            api_base=api_base,
            api_version=api_version,
            params=params,
        )
