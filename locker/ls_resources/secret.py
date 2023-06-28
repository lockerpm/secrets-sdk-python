from __future__ import absolute_import, division, print_function

from six.moves.urllib.parse import quote_plus

from locker.ls_resources.abstract import ListableAPIResource, CreateableAPIResource, UpdateableAPIResource, \
    DeletableAPIResource, DetailableAPIResource


class Secret(ListableAPIResource, DetailableAPIResource,
             CreateableAPIResource, UpdateableAPIResource, DeletableAPIResource):
    OBJECT_NAME = "secret"

    @classmethod
    def get_secret(cls, key, default_value=None, access_key=None, api_base=None, api_version=None, **params):
        base = cls.class_cli()
        cli_ = "%s get --id name:%s" % (base, key)
        instance = cls(None, access_key, **params)
        instance._call_and_refresh(
            cli_, access_key=access_key, api_base=api_base, api_version=api_version, params=params
        )
        try:
            return instance.data.value
        except AttributeError:
            return default_value

    @classmethod
    def modify(cls, sid=None, **params):
        if sid:
            cli = "%s update --id id:%s" % (cls.class_cli(), quote_plus(sid))
        else:
            # Update by name
            key = params.get("key")
            cli = "%s update --id name:%s" % (cls.class_cli(), quote_plus(key))
        return cls._static_call(cli, params=params)
