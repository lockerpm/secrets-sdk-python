import locker


if __name__ == '__main__':
    # List environments
    environments = locker.Environment.list()
    for environment in environments:
        print(environment)

    # Retrieve an environment
    environment = locker.Environment.retrieve(id="test_environment_id")
    print(environment)
