from getpass import getpass

from dotenv import load_dotenv

from locker import Locker
from locker.error import AlreadyExistsError, APIError

load_dotenv()
locker = Locker.from_env()


# List secrets
secrets = locker.list()
for secret in secrets:
    # Do not print secret values or include them in logs.
    print(secret.key, secret.description, secret.environment_name)


# Use get_required for application configuration that must fail closed.
redis_connection = locker.get_required("REDIS_CONNECTION")


# Get a secret value by secret key and specific environment name.
mysql_connection = locker.get_required(
    "MYSQL_CONNECTION",
    environment_name="staging",
)


# Update a secret value by secret key
secret = locker.modify(
    key="MYSQL_CONNECTION",
    environment_name="staging",
    value=getpass("New MySQL connection secret: "),
)
print(secret.key, secret.description, secret.environment_name)


# Create new secret and handle error
try:
    new_secret = locker.create(
        key="GOOGLE_API",
        value=getpass("New Google API secret: "),
        environment_name="staging",
    )
    print(
        new_secret.key,
        new_secret.description,
        new_secret.environment_name,
    )
except AlreadyExistsError as error:
    print(
        "Secret already exists:",
        error.kind,
        error.request_id,
    )
except APIError as error:
    print(error.user_message)
