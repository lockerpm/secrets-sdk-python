from dotenv import load_dotenv

from locker import Locker

load_dotenv()
locker = Locker.from_env()


# List environments
environments = locker.list_environments()
for environment in environments:
    print(environment.name, environment.external_url, environment.description)


# Get an environment by name
environment = locker.get_environment("staging2")
if environment:
    print(environment.name, environment.external_url, environment.description)
else:
    print("The environment does not exist")


# Update an environment by name
environment = locker.modify_environment(name="staging", external_url="staging.demo.environment")
print(environment.name, environment.external_url, environment.description)


# Create new environment
new_environment = locker.create_environment(name="production", external_url="prod.demo.environment")
print(new_environment.name, new_environment.external_url, new_environment.description)
