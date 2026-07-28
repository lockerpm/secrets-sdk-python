from __future__ import absolute_import, division, print_function

from abc import abstractmethod

from locker.ls_resources.abstract.api_resource import APIResource


class SingletonAPIResource(APIResource):
    """Abstract compatibility contract for singleton resource subclasses."""

    @classmethod
    def retrieve(cls, **params):  # type: ignore[override]
        return super().retrieve(None, **params)

    @classmethod
    @abstractmethod
    def class_cli(cls):
        """Return the versioned CLI namespace for a concrete singleton."""

        # Namespaces are separated in object names with periods (.) and in URLs
        # with forward slashes (/), so replace the former with the latter.
        base = cls.OBJECT_NAME.replace(".", "/")
        return "/v1/%s" % (base,)

    def instance_cli(self):
        return self.class_cli()
