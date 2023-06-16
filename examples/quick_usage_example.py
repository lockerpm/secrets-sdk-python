import os

from dotenv import load_dotenv

import locker


load_dotenv()
access_key = os.getenv("ACCESS_KEY_TEST")
locker.access_key = access_key

# Get list secrets
secrets = locker.list()
for secret in secrets:
    print(secret.data.key, secret.data.value, secret.data.description)

# Get a secret by key
secret_value = locker.get("TEST_SECRET", None)
print(secret_value)
