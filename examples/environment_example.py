import os
from dotenv import load_dotenv

import locker


load_dotenv()
access_key = os.getenv("ACCESS_KEY_TEST")
locker.access_key = access_key


# List environments
environments = locker.Environment.list()
for environment in environments:
    print(environment.id, environment.name, environment.external_url)

# Retrieve an environment
environment = locker.Environment.retrieve(id="ad2d5c24-a01d-4322-972a-659e2c666a96")
print(environment.id, environment.name, environment.external_url, environment.description)
