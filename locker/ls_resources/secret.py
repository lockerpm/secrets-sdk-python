from __future__ import absolute_import, division, print_function

from locker.error import (
    InvalidRequestError,
    ProtocolError,
    ResourceNotFoundError,
)
from locker.ls_resources.abstract import (
    CreateableAPIResource,
    DeletableAPIResource,
    ListableAPIResource,
    UpdateableAPIResource,
)


class Secret(
    ListableAPIResource, CreateableAPIResource, UpdateableAPIResource, DeletableAPIResource
):
    OBJECT_NAME = "secret"

    @classmethod
    def class_cli(cls):
        """Implement the legacy resource contract for secrets."""

        return super().class_cli()

    @classmethod
    def get_secret(
        cls,
        key,
        environment_name=None,
        default_value=None,
        access_key_id=None,
        secret_access_key=None,
        api_base=None,
        api_version=None,
        **params,
    ):
        base = cls.class_cli()
        cli_ = [base, "get", "--key", f"{key}"]
        if environment_name:
            cli_ += ["--environment", f"{environment_name}"]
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
            return default_value
        try:
            return instance.value
        except AttributeError as response_error:
            raise ProtocolError("Locker CLI returned a secret without a value") from response_error

    @classmethod
    def retrieve_secret(
        cls,
        key,
        environment_name=None,
        access_key_id=None,
        secret_access_key=None,
        api_base=None,
        api_version=None,
        **params,
    ):
        base = cls.class_cli()
        cli_ = [base, "get", "--key", f"{key}"]
        if environment_name:
            cli_ += ["--environment", f"{environment_name}"]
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

    @classmethod
    def export(
        cls,
        environment_name=None,
        output_format="dotenv",
        access_key_id=None,
        secret_access_key=None,
        api_base=None,
        api_version=None,
        **params,
    ):
        if output_format not in {"dotenv", "json"}:
            raise InvalidRequestError(
                "output_format must be dotenv or json",
                "output_format",
            )
        cli = [f"{cls.class_cli()}", "list", "--output"]
        if environment_name:
            cli += ["--environment", f"{environment_name}"]
        return cls._static_call(
            cli,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            api_base=api_base,
            api_version=api_version,
            asjson=False,
            output_format=output_format,
            params=params,
        )
