from __future__ import absolute_import, division, print_function

import json
import os
import sys
import subprocess

import locker
from locker.error import CliRunError


class BinaryAdapter(object):
    def __init__(self, access_key=None, api_base=None, api_version=None):
        self.access_key = access_key
        self.api_base = api_base or locker.api_base
        self.api_version = api_version or locker.api_version

    @classmethod
    def get_binary_file(cls):
        # TODO: Checking the os system, returns the corresponding binary
        system_platform = sys.platform
        # OS X
        if system_platform == "darwin":
            return os.path.join(locker.ROOT_PATH, "bin", "locker_secret_mac")
        # Windows
        elif system_platform == "win32":
            return os.path.join(locker.ROOT_PATH, "bin", "locker_secret.exe")
        # Default is linux
        else:
            return os.path.join(locker.ROOT_PATH, "bin", "locker_secret_linux")

    def call(
        self,
        cli,
        input_data=None,
        asjson=True,
        load=False,
        shell=True,
        timeout=30
    ):
        # TODO: Mock data
        # mock_data = [{
        #     "object": "secret",
        #     "id": "c904f695-b985-4eda-be2f-70e980f1cba1",
        #     "data": {
        #         "key": "TEST_SECRET",
        #         "value": "MOCK_SECRET",
        #         "description": None
        #     },
        #     "creation_date": 1686109221.0,
        #     "revision_date": 1686109221.0,
        #     "updated_date": 1686109221.0,
        #     "deleted_date": None,
        #     "last_use_date": None,
        #     "project_id": 1,
        #     "environment_id": None
        # }]
        # return mock_data

        binary_file = self.get_binary_file()
        default_user_agent = f"Python{sys.version_info[0]}"
        command = f'{binary_file} {cli} -k "{self.access_key}" -l {default_user_agent}'
        print(command)
        try:
            raw = subprocess.check_output(
                command,
                stderr=subprocess.STDOUT, shell=shell, universal_newlines=True, timeout=timeout
            )
        except subprocess.TimeoutExpired as e:
            exc = CliRunError(e.stdout)
            exc.process = e
            raise exc
        except subprocess.CalledProcessError as e:
            signs = ['"success": false', '"success": true']
            if any(s in e.output for s in signs):
                raw = e.output
            elif str(e.output).strip() == 'Killed' or 'returned non-zero exit status 1' in str(e):
                exc = CliRunError(e.stdout)
                exc.process = e
                raise exc
            else:
                print(f"[!] subprocess.CalledProcessError: {e} {e.output}. The command is: {command}")
                exc = CliRunError(e.stdout)
                exc.process = e
                raise exc
        # try:
        #     return json.loads(raw)
        # except json.decoder.JSONDecodeError:
        #     return

        if asjson:
            try:
                return json.loads(raw)
            except json.decoder.JSONDecodeError:
                exc = CliRunError(f"is not json\n {raw.decode()}")
                exc.process = raw
                raise exc
            # if load:
            #     if isinstance(raw, (list, tuple)):
            #         ret = type(raw)(
            #             [
            #                 BWFactory.construct(r, client=self, vaultier=vaultier)
            #                 for r in ret
            #             ]
            #         )
            #     elif isinstance(ret, dict):
            #         ret = BWFactory.construct(ret, client=self, vaultier=vaultier)
        return raw

