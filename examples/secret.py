import locker


if __name__ == '__main__':
    locker.access_key = "test_access_key"
    # List secrets
    secrets = locker.Secret.list()
    print(secrets)

    # Get a secret
    secret_value = locker.Secret.get_secret("TEST_SECRET", None)
    print(secret_value)
