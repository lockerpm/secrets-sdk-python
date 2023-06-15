import locker


if __name__ == '__main__':
    # Get list secrets
    secrets = locker.list()
    for secret in secrets:
        print(secret.data.key, secret.data.value, secret.data.description)

    # Get a secret by key
    secret_value = locker.get("TEST_SECRET", None)
    print(secret_value)
