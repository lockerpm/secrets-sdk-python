from __future__ import absolute_import, division, print_function

from locker.error import ResourceNotFoundError
from locker.ls_resources.abstract import (
    CreateableAPIResource,
    DeletableAPIResource,
    DetailableAPIResource,
    ListableAPIResource,
    UpdateableAPIResource,
)


class Environment(
    ListableAPIResource,
    DetailableAPIResource,
    CreateableAPIResource,
    UpdateableAPIResource,
    DeletableAPIResource,
):
    OBJECT_NAME = "environment"

    @classmethod
    def class_cli(cls):
        """Implement the legacy resource contract for environments."""

        return super().class_cli()

    @classmethod
    def get_environment(
        cls,
        name,
        access_key_id=None,
        secret_access_key=None,
        api_base=None,
        api_version=None,
        **params,
    ):
        """
        Get Environment object by name
        :param name:
        :param access_key_id:
        :param secret_access_key:
        :param api_base:
        :param api_version:
        :param params:
        :return:
        """
        base = cls.class_cli()
        cli_ = [f"{base}", "get", "--name", f"{name}"]
        instance = cls(None, access_key_id, secret_access_key, **params)
        try:
            instance._call_and_refresh(
                cli_,
                access_key_id=access_key_id,
                secret_access_key=secret_access_key,
                api_base=api_base,
                api_version=api_version,
                params=params,
            )
        except ResourceNotFoundError:
            return None
        return instance

    @classmethod
    def retrieve_environment(
        cls,
        name,
        access_key_id=None,
        secret_access_key=None,
        api_base=None,
        api_version=None,
        **params,
    ):
        """
        Get Environment object by name
        :param name:
        :param access_key_id:
        :param secret_access_key:
        :param api_base:
        :param api_version:
        :param params:
        :return:
        """
        base = cls.class_cli()
        cli_ = [f"{base}", "get", "--name", f"{name}"]
        instance = cls(None, access_key_id, secret_access_key, **params)
        instance._call_and_refresh(
            cli_,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            api_base=api_base,
            api_version=api_version,
            params=params,
        )
        return instance

    @classmethod
    def modify(cls, **params):
        return cls._static_call(
            [f"{cls.class_cli()}", "update"],
            params=params,
        )

    @classmethod
    def create(
        cls, access_key_id=None, secret_access_key=None, api_base=None, api_version=None, **params
    ):
        return cls._static_call(
            [f"{cls.class_cli()}", "create"],
            access_key_id,
            secret_access_key,
            api_base=api_base,
            api_version=api_version,
            params=params,
        )
