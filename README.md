# Locker Secrets Python SDK

<p align="center">
  <img src="https://cystack.net/images/logo-black.svg" alt="CyStack" width="50%"/>
</p>

 
---

The Locker Secrets Python SDK provides convenient access to Locker Secrets from applications written in the
Python language. It includes a pre-defined set of classes for API resources that initialize themselves dynamically 
from protocol responses while preserving compatibility with existing resource objects.


## The Developer - CyStack

The Locker Secrets Python SDK is developed by CyStack, one of the leading cybersecurity companies in Vietnam.
CyStack is a member of Vietnam Information Security Association (VNISA) and Vietnam Association of CyberSecurity 
Product Development. CyStack is a partner providing security solutions and services for many large domestic and 
international enterprises.

CyStack’s research has been featured at the world’s top security events such as BlackHat USA (USA), 
BlackHat Asia (Singapore), T2Fi (Finland), XCon - XFocus (China)... CyStack experts have been honored by global 
corporations such as Microsoft, Dell, Deloitte, D-link...


## Documentation

This README is the SDK usage and migration guide. The machine boundary is the
stable `locker.sdk` JSON-RPC protocol v1 exposed by `locker sdk`; applications
must use this library rather than parsing human-facing CLI output.

## Requirements

- Python 3.10+
- A supported Locker CLI release with SDK protocol v1

## Migrating to 2.0

Version 2 replaces the legacy human-CLI boundary with protocol v1 and a
signed, provenance-verified CLI update channel. It also
raises the minimum Python version to 3.10; Python 3.9 is no longer supported.
Applications should use
`Locker.from_env()` plus `get_required()` for required configuration and
configure `binary_path`/`LOCKER_CLI_PATH` when their deployment owns the CLI.

## Installation

Install from PyPI:

```
pip install --upgrade lockersm
```

An explicit absolute, regular, non-link `binary_path` or `LOCKER_CLI_PATH`
bypasses managed updates. Bare and relative values are rejected rather than
searched through ambient `PATH`. The SDK embeds the reviewed production trust
root and otherwise checks
`https://files.locker.io/cli/releases/latest.json` on first managed use and after each
successful six-hour check interval. A missing or invalid bundled trust root
fails closed; the SDK never executes an ambient `locker` from `PATH`.
On POSIX, every managed cache ancestor must be owned by the effective user and
is revalidated at mode `0700` before updater state is used.
Importing `locker` creates no cache, performs no network I/O, and starts no
process. Network access starts only when the CLI is first resolved for an SDK
operation or `install_cli()` is called. To use a CLI supplied by your build or
CI system, set it explicitly:

```python
locker = Locker(binary_path="/opt/locker/bin/locker")
```

`LOCKER_CLI_PATH` is also supported for deployment configuration. The SDK
communicates with the binary only through the versioned `locker sdk` JSON-RPC
protocol over stdin/stdout. Credentials and secret values are never placed in
the CLI argument list.

Force an immediate latest check through the explicit lifecycle operation:

```python
locker = Locker()
installed_path = locker.install_cli()
```

The SDK embeds only the Locker Ed25519 public trust root. It verifies the
signed latest envelope, the latest-bound signed manifest, artifact size and
SHA-256, the raw detached Ed25519 signature over the final natively signed
binary, and the executable OS/architecture header. Releases live in immutable
`~/.locker/sdk-cli/python/bin/releases/2.x.y/` directories; an atomic pointer selects the
current verified release. Rollbacks and same-version mutation fail closed.
Only a transport failure may reuse a previously fully reverified cache.

Install from source with:

```
python -m pip install .
```

## Usage


### Configuration access key

The SDK needs to be configured with your access key id and your secret access key, which is available in your 
Locker Secrets Dashboard. These keys must not be disclosed. If you reveal these keys, you need to revoke
them immediately. Environment variables are a good solution and they are easy to consume in most programming languages.

**Set up credentials on Linux/MacOS**
```
export LOCKER_ACCESS_KEY_ID=<YOUR_ACCESS_KEY_ID>
export LOCKER_SECRET_ACCESS_KEY=<YOUR_SECRET_ACCESS_KEY>
```

**Set up credentials on Windows**

Powershell
```
$Env:LOCKER_ACCESS_KEY_ID = '<YOUR_ACCESS_KEY_ID>'
$Env:LOCKER_SECRET_ACCESS_KEY = '<SECRET_ACCESS_KEY>'
```

Command Prompt
```
set LOCKER_ACCESS_KEY_ID=<YOUR_ACCESS_KEY_ID>
set LOCKER_SECRET_ACCESS_KEY=<YOUR_SECRET_ACCESS_KEY>
```

The default API endpoint is `https://api.locker.io/locker_secrets`.
`LOCKER_API_BASE`, the `api_base` argument, and custom gateway headers through
`options={"headers": ...}` are available for self-hosted or proxied setups.
For the standard service:

```python
from locker import Locker

locker = Locker.from_env()
```

`Locker.from_env()` requires the canonical `LOCKER_ACCESS_KEY_ID` and
`LOCKER_SECRET_ACCESS_KEY` variables. For migration, credential lookup uses
this fixed precedence: `LOCKER_ACCESS_KEY_ID` then `ACCESS_KEY_ID`, and
`LOCKER_SECRET_ACCESS_KEY` then `SECRET_ACCESS_KEY`, then
`LOCKER_ACCESS_KEY_SECRET`, then `ACCESS_KEY_SECRET`. Do not hard-code
credentials in source code. Credentials are removed from the child process
environment and sent to `locker sdk` only in the JSON request on stdin.

```python
locker = Locker(
    access_key_id=your_secret_provider["LOCKER_ACCESS_KEY_ID"],
    secret_access_key=your_secret_provider["LOCKER_SECRET_ACCESS_KEY"],
    api_base="https://locker-gateway.example.com/locker_secrets",
    options={"headers": load_gateway_headers()},
)
```


### List secrets

Use `.list()` to get all the secrets in your project. 

```
secrets = locker.list()
for secret in secrets:
    # Secret values should not be printed or logged.
    print(secret.id, secret.key, secret.environment_name)
```

### Get a secret value
`get()` retrieves a secret by key. A `default_value` is returned only when
Locker reports that the resource does not exist. Authentication, permission,
network, storage, protocol, and server errors are always raised.

```
secret_value = locker.get("REDIS_CONNECTION", default_value="TheDefaultValue")
# Pass secret_value directly to the component that needs it.
```

You could get a secret value by secret key and specific environment name by the `environment_name` parameter. 
If the key does not exist, the SDK will return the default_value.

```
secret_value = locker.get("REDIS_CONNECTION", environment_name="staging", default_value="TheDefaultValue")
# Do not print or log secret_value.
```

Use `get_required()` when a missing secret must also raise an exception. This
is the recommended form for application configuration and scanner-generated
fixes:

```python
database_password = locker.get_required(
    "DATABASE_PASSWORD",
    environment_name="production",
)
```


### Retrieve a secret

Use `.retrieve()` function to retrieve the secret object.
```
secret = locker.retrieve("REDIS_CONNECTION", environment_name="staging")
print(secret.id, secret.key, secret.environment_name)
```


### Create new secret

Use `.create()` function to create a new secret.

```python
from getpass import getpass

secret = locker.create(
    key="YOUR_NEW_SECRET_KEY",
    value=getpass("New secret value: "),
)
```

Create a new secret with a specific environment.

```python
secret = locker.create(
    key="YOUR_NEW_SECRET_KEY",
    value=getpass("New secret value: "),
    environment_name="staging",
)
```

### Update a secret

Use `.modify()` function to update the value of the secret.

```python
secret = locker.modify(
    key="YOUR_NEW_SECRET_KEY",
    value=getpass("Updated secret value: "),
)
print(secret.key, secret.environment_name)
```

Update a secret value by the secret key and the specific environment name.

```python
secret = locker.modify(
    key="YOUR_NEW_SECRET_KEY",
    value=getpass("Updated secret value: "),
    environment_name="staging",
)
print(secret.key, secret.environment_name)
```

### Paginate large collections

Use the typed page methods for bounded-memory iteration. Continue until
`next_cursor` is `None`:

```python
cursor = None
while True:
    page = locker.list_page(
        page_size=100,
        cursor=cursor,
        environment_name="production",
    )
    for secret in page.items:
        use_secret(secret)
    cursor = page.next_cursor
    if cursor is None:
        break
```

`list_environments_page()` follows the same `page_size`/`cursor` contract.


### List environments

Use `.list_environments()` to get all environments in your project.

```
environments = locker.list_environments()
for env in environments:
    print(env.name, env.external_url)
```

### Retrieve an environment

To retrieve an environment by name, use `.retrieve_environment()`.

Note:
You also use `.get_environment()` but this function will be deprecated in the future.

```
prod_env = locker.retrieve_environment("prod")
print(prod_env.name, prod_env.external_url)
```

### Create new environment

To create a new environment, use `.create_environment()`.

```
new_environment = locker.create_environment(
    name="staging",
    external_url="https://staging.example.com",
)
print(new_environment.name, new_environment.external_url)
```

### Update an environment

To update the `external_url` of an environment by name, use
`.modify_environment()`.

```
environment = locker.modify_environment(
    name="staging",
    external_url="https://new-staging.example.com",
)
```


### Error Handling

Locker Secrets SDK offers typed errors for external failures such as invalid credentials and network
interruptions, or code problems, like invalid API calls.

If an immediate problem prevents a function from continuing, the SDK raises an exception. It’s a best practice to catch 
and handle exceptions. To catch an exception, use Python’s `try/except` syntax. Catch `locker.error.LockerError` or 
its subclasses to handle Locker-specific exceptions only. Each subclass represents a different kind of exception. 
When you catch an exception, you can use its class to choose a response.

Example:

```python
from getpass import getpass

from locker import Locker
from locker.error import LockerError


locker = Locker.from_env()
try:
    new_secret = locker.create(
        key="GOOGLE_API",
        value=getpass("New Google API secret: "),
        environment_name="staging",
    )
    print("Created", new_secret.key)
except LockerError as e:
    # Safe metadata for routing and correlation; do not log response bodies.
    print(type(e).__name__, e.code, e.kind, e.request_id)
```

In the SDK, error objects belong to `locker.error.LockerError` and its subclasses. Use the documentation for each class 
for advice about how to respond.

| RPC code | Class | Meaning |
| ---: | --- | --- |
| `-32001` | `locker.error.AuthenticationError` | Authentication failed |
| `-32003` | `locker.error.PermissionDeniedError` | Permission denied |
| `-32004` | `locker.error.ResourceNotFoundError` | Resource not found |
| `-32029` | `locker.error.RateLimitError` | Rate limited |
| `-32050` | `locker.error.APIConnectionError` | Network failure |
| `-32051` | `locker.error.APIServerError` | Locker server failure |
| `-32060` | `locker.error.LocalStorageError` | Local storage failure |
| `-32700..-32600` | `locker.error.ProtocolError` | JSON-RPC protocol failure |

Every exception retains the numeric `code`, `kind`, `retryable`, and
`request_id` metadata supplied by protocol v1.



### Logging

The library can be configured to emit logging that will give you better insight into what it's doing. 
There are some levels: `debug`, `info`, `warning`, `error`.

The `info` logging level is usually most appropriate for production use, 
but `debug` is also available for more verbosity.

Logs contain only safe protocol metadata such as the method, request ID,
duration, and exit status. Request bodies, response bodies, credentials,
headers, and secret values are never logged.

There are a few options for enabling it:

1. Set the environment variable `LOCKER_LOG` to the value `debug`, `info`, `warning` or `error`

```sh
$ export LOCKER_LOG=debug
```

2. Set `log` when initializing the Locker object:

```python
from locker import Locker

locker = Locker(log="debug")
```
or 
```python
from locker import Locker

locker = Locker()
locker.log = "debug"
```


## Examples

See the [examples folder](examples).

## Development

First install for development.
```
pip install -r requirements-dev.txt
```

### Run tests

Test by using tox. We test against the following versions.
- 3.10
- 3.11
- 3.12
- 3.13
- 3.14

To run all tests against all versions, use:
```
tox
```

Run all tests for a specific Python version:
```
tox -e py310
```

Run all tests in a single file:
```
tox -e py310 -- tests/test_util.py
```

Integration tests are isolated from the unit suite. Setting only
`LOCKER_TEST_CLI_PATH` enables the credential-free real-CLI protocol
handshake. Live vault tests additionally require:

```text
LOCKER_RUN_INTEGRATION=1
LOCKER_TEST_CLI_PATH=/path/to/locker
LOCKER_TEST_ACCESS_KEY_ID=<test-access-key>
LOCKER_TEST_SECRET_ACCESS_KEY=<test-secret-key>
```

Run them explicitly with `tox -e integration`.

The GitLab matrix and development Dockerfile use immutable official Python
image digests. CI installs only `requirements-ci.lock` with pip hash checking
and disables PEP 517 build isolation, so package builds cannot resolve a
different toolchain. Regenerate that lock only from `requirements-ci.in` with
the pinned `pip-tools==7.6.0` command recorded at the top of that file, review
the dependency diff, then run:

```text
python scripts/verify_ci_supply_chain.py
```

Tagged publication is fail-closed. The embedded
`locker/locker-cli-release.json` key must be nonempty and match the independent
protected `LOCKER_CLI_RELEASE_PUBLIC_KEY` CI variable. Release verification
also requires the package's `Apache-2.0` metadata to match the bundled
Apache License 2.0 text.

## Troubleshooting

This section provides solutions to problems you might encounter when using the SDK. 

### Using with gunicorn

Constructing `Locker` is side-effect free, so it may be done either while the
application module loads or inside each worker. Every vault operation starts
an isolated `locker sdk` process. Do not begin a vault operation in the parent
process while Gunicorn is forking workers.

<!--
### Using in multiple-thread

When using Locker in multi-threading, you should place the Locker declaration in a mutex lock to prevent 
race conditions

Example:

```
from threading import Lock

# create a lock
lock = Lock()
# acquire the lock
lock.acquire()
# Declare Locker object Here
locker = Locker(
    access_key_id=access_key_id, 
    secret_access_key=secret_access_key
)
locker.get(YOUR_SECRET_KEY)
# release the lock
lock.release()
```
-->

<!-- ### Upgrading the version -->



## Reporting security issues

We take the security and our users' trust very seriously. If you found a security issue in Locker SDK Python, please 
report the issue by contacting us at <contact@locker.io>. Do not file an issue on the tracker. 


## Contributing

Please check [CONTRIBUTING](CONTRIBUTING.md) before making a contribution.


## Help and media

- FAQ: https://support.locker.io

- Community Q&A: https://forum.locker.io

- News: https://locker.io/blog


## License

Copyright CyStack. This project is licensed under the
[Apache License 2.0](LICENSE).
