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


# Retrieve a secret by id
secret = locker.retrieve("833cde6b-1aa9-49ce-ba40-b98a718bec1c")
print(secret.id, secret.data.key, secret.data.value)


# Get a secret value by secret key
secret_value = locker.get("KEY_1", None)
print(secret_value)
