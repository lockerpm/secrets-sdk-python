import os

from dotenv import load_dotenv

import locker


load_dotenv()
access_key = os.getenv("ACCESS_KEY_TEST")
locker.access_key = access_key

# List secrets
secrets = locker.Secret.list()
print(secrets)

# Get a secret
secret_value = locker.Secret.get_secret("TEST_SECRET", None)
print(secret_value)
