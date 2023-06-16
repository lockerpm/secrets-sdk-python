from __future__ import absolute_import, division, print_function

from locker.ls_resources.abstract import ListableAPIResource, CreateableAPIResource, UpdateableAPIResource, \
    DeletableAPIResource, DetailableAPIResource


class Secret(ListableAPIResource, DetailableAPIResource,
             CreateableAPIResource, UpdateableAPIResource, DeletableAPIResource):
    OBJECT_NAME = "secret"

    @classmethod
    def get_secret(cls, key, default_value=None, access_key=None, api_base=None, api_version=None, **params):
        # TODO: Cache the list secrets object
        secrets = cls.list(access_key=access_key, api_base=api_base, api_version=api_version, **params)
        for secret in secrets:
            if secret.data.key == key:
                try:
                    return secret.data.value
                except AttributeError:
                    return default_value
        return default_value
