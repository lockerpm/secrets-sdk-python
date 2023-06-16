import os

from dotenv import load_dotenv

import locker


load_dotenv()
access_key = os.getenv("ACCESS_KEY_TEST")
locker.access_key = access_key


# List environments
environments = locker.Environment.list()
for environment in environments:
    print(environment)

# Retrieve an environment
environment = locker.Environment.retrieve(id="test_environment_id")
print(environment)
