import locker


if __name__ == '__main__':
    locker.access_key = "test_access_key"
    secrets = locker.Secret.list()
    print(secrets)
