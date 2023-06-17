import os

from dotenv import load_dotenv

import locker


load_dotenv()
access_key = os.getenv("ACCESS_KEY_TEST")
locker.access_key = access_key

# List secrets
secrets = locker.Secret.list()
for secret in secrets:
    print(secret.id, secret.data.key, secret.data.value)

# Get a secret by id
secret = locker.Secret.retrieve("d76b10a4-3cfc-485f-b285-876cdeb4c6a5")
print(type(secret), secret.id, secret.data.key, secret.data.value)

# Get a secret value by secret key
secret_value = locker.Secret.get_secret("KEY_1", None)
print(secret_value)
