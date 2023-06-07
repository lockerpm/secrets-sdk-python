from __future__ import absolute_import, division, print_function

import six
import datetime
import json
from copy import deepcopy

from locker import util, binary_adapter


class LSObject(dict):
    def __init__(self, id=None, access_key=None, api_base=None, api_version=None, last_response=None, **params):
        super().__init__()

        self._unsaved_values = set()
        self._transient_values = set()
        self._last_response = last_response

        self._retrieve_params = params
        self._previous = None

        object.__setattr__(self, "access_key", access_key)
        object.__setattr__(self, "api_base", api_base)
        object.__setattr__(self, "api_version", api_version)

        if id:
            self["id"] = id

    @property
    def last_response(self):
        return self._last_response

    def update(self, update_dict):
        for k in update_dict:
            self._unsaved_values.add(k)

        return super().update(update_dict)

    def __setattr__(self, k, v):
        if k[0] == "_" or k in self.__dict__:
            return super().__setattr__(k, v)
        self[k] = v
        return None

    def __getattr__(self, k):
        if k[0] == "_":
            raise AttributeError(k)
        try:
            return self[k]
        except KeyError as err:
            raise AttributeError(*err.args)

    def __delattr__(self, k):
        if k[0] == "_" or k in self.__dict__:
            return super().__delattr__(k)
        else:
            del self[k]

    def __setitem__(self, k, v):
        if v == "":
            raise ValueError(
                "You cannot set %s to an empty string on this object. "
                "The empty string is treated specially in our requests. "
                "If you'd like to delete the property using the save() method on this object, you may set %s.%s=None. "
                "Alternatively, you can pass %s='' to delete the property when "
                "using a resource method such as modify()." % (k, str(self), k, k)
            )
        # Allows for unpickling in Python 3.x
        if not hasattr(self, "_unsaved_values"):
            self._unsaved_values = set()
        self._unsaved_values.add(k)
        super(self).__setitem__(k, v)

    def __getitem__(self, k):
        try:
            return super(self).__getitem__(k)
        except KeyError as err:
            if k in self._transient_values:
                raise KeyError(
                    "%r.  HINT: The %r attribute was set in the past."
                    "It was then wiped when refreshing the object with "
                    "the result returned by Stripe's API, probably as a "
                    "result of a save().  The attributes currently "
                    "available on this object are: %s"
                    % (k, k, ", ".join(list(self.keys())))
                )
            else:
                raise err

    def __delitem__(self, k):
        super(self).__delitem__(k)

        # Allows for unpickling in Python 3.x
        if hasattr(self, "_unsaved_values") and k in self._unsaved_values:
            self._unsaved_values.remove(k)

    # Custom unpickling method that uses `update` to update the dictionary
    # without calling __setitem__, which would fail if any value is an empty
    # string
    def __setstate__(self, state):
        self.update(state)

    # Custom pickling method to ensure the instance is pickled as a custom
    # class and not as a dict, otherwise __setstate__ would not be called when
    # unpickling.
    def __reduce__(self):
        reduce_value = (
            type(self),  # callable
            (   # args
                self.get("id", None),
                self.access_key,
                self.api_base,
                self.api_version,
            ),
            dict(self),  # state
        )
        return reduce_value

    @classmethod
    def construct_from(cls, values, access_key, api_base=None, api_version=None, last_response=None):
        instance = cls(
            values.get("id"),
            access_key=access_key,
            api_base=api_base,
            api_version=api_version,
            last_response=last_response,
        )
        instance.refresh_from(
            values,
            access_key=access_key,
            api_base=api_base,
            api_version=api_version,
            last_response=last_response,
        )
        return instance

    def refresh_from(self, values, access_key=None, partial=False, api_base=None, api_version=None, last_response=None):
        self.access_key = access_key or getattr(values, "access_key", None)
        self.api_base = api_base or getattr(values, "api_base", None)
        self.api_version = api_version or getattr(values, "api_version", None)
        self._last_response = last_response or getattr(values, "_last_response", None)

        # Wipe old state before setting new.  This is useful for e.g.
        # updating a customer, where there is no persistent card
        # parameter.  Mark those values which don't persist as transient
        if partial:
            self._unsaved_values = self._unsaved_values - set(values)
        else:
            removed = set(self.keys()) - set(values)
            self._transient_values = self._transient_values | removed
            self._unsaved_values = set()
            self.clear()

        self._transient_values = self._transient_values - set(values)

        for k, v in six.iteritems(values):
            super(self).__setitem__(
                k,
                util.convert_to_ls_object(
                    v, access_key, api_base, api_version
                ),
            )

        self._previous = values

    @classmethod
    def api_base(cls):
        return None

    def call(self, cli, asjson=True, load=False, shell=True, timeout=30):
        pass

    # The 'cli_' is suffixed with an underscore to avoid conflicting with request parameters in `params`
    def _call(self, cli_, access_key=None, api_base=None, api_version=None, asjson=True, load=False, shell=True,
              timeout=30, params=None):
        params = None if params is None else params.copy()

        access_key = util.read_special_variable(params, "access_key", access_key)
        api_base = util.read_special_variable(params, "api_base", api_base)
        api_version = util.read_special_variable(params, "api_version", api_version)

        access_key = access_key or self.access_key
        api_base = api_base or self.api_base
        api_version = api_version or self.api_version
        params = params or self._retrieve_params

        binary_executor = binary_adapter.BinaryAdapter(
            access_key=access_key,
            api_base=api_base,
            api_version=api_version
        )
        res_data = binary_executor.call(cli=cli_, asjson=asjson, load=load, shell=shell, timeout=timeout)
        return util.convert_to_ls_object(
            res_data, access_key, api_base, api_version, params
        )

    def to_dict(self):
        return dict(self)

    @property
    def locker_id(self):
        return self.id
