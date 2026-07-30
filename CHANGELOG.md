# Change Log

Major release-line changes are documented in this file. Exact 2.x patch
release summaries are generated from each accepted merge commit title and
published with the matching GitLab Release.


---

## [2.0 release line]

### Added

- Add the stable Locker SDK JSON-RPC protocol v1 transport through
  `locker sdk`.
- Add deterministic, retry-safe releases for every protected `main` merge,
  including automatic PyPI publication and a matching `vMAJOR.MINOR.PATCH`
  GitLab release tag.
- Derive installed and source-tag versions through `setuptools-scm`, and
  normalize wheel and source archives for byte-identical pipeline retries.
- Add capability negotiation, typed numeric protocol errors, explicit
  `binary_path` support, `Locker.from_env()`, and `Locker.get_required()`.
- Negotiate the `typed-v1` error contract explicitly so newly added domain
  codes remain backward-compatible with already released protocol-v1 SDKs.
- Add stable conflict, already-exists, validation, and integrity exception
  types while preserving protocol code, kind, retryability, and request IDs.
- Add immutable typed `SecretPage` and `EnvironmentPage` results for bounded
  secret and environment pagination.
- Add offline protocol conformance, process-boundary, installer, and public
  client tests.

### Changed

- Set the next breaking SDK release version to `2.0.0`.
- Send credentials, custom headers, and secret mutation values only through
  the JSON request body on stdin.
- Keep imports and client construction side-effect free, then check the signed
  Locker CLI latest channel on first managed use and every six hours after a
  successful check. Explicit `binary_path` and `LOCKER_CLI_PATH` bypass the
  updater only when they are absolute regular non-link paths; bare and
  relative values are rejected.
- Store verified CLI versions in immutable `releases/2.0.N` directories and
  switch an atomic current pointer only after complete verification.
- Remove stale package-pinned manifest v1 metadata and use the embedded
  Ed25519 release public key as the sole update-channel trust root.
- Align credential migration aliases and precedence with the other SDKs,
  including the historical `ACCESS_KEY_SECRET` name.
- Remove the obsolete `six` runtime dependency now that the SDK requires
  Python 3.10 or newer.
- Return `default_value` only for the protocol's resource-not-found error.
- Modernize Python packaging and support Python 3.10 through 3.14. Python 3.9
  is no longer supported in version 2.
- License the SDK under the Apache License 2.0.
- Use canonical PEP 440 `MAJOR.MINOR.PATCH` package versions and matching
  SemVer `vMAJOR.MINOR.PATCH` source tags.

### Fixed

- Reject missing or malformed UUIDv4/Base64 credentials locally with a typed
  `AuthenticationError` before resolving or launching the CLI, instead of
  exposing the generic `OperationError` returned by older CLI releases.
- Prevent credentials and secret values from appearing in process arguments,
  debug logs, and transport exceptions.
- Fix platform detection, duplicate log handlers, error construction,
  object copying/pickling, resource ID encoding, and falsy secret updates.
- Preserve values supplied through the legacy `options` mapping when the
  corresponding constructor keyword is omitted, and reject misspelled
  options instead of silently ignoring them.
- Verify signed latest and manifest envelopes, manifest binding, artifact
  SHA-256/size/raw Ed25519 signature, executable headers, rollback state, and
  protocol compatibility against the shared update-channel v2 contract.
- Enforce the CLI-advertised response/depth limits, reject non-scalar Unicode
  JSON strings, and reject non-canonical numeric SemVer prerelease identifiers.
- Validate every required secret/environment response field and reject
  internal hash fields while continuing to allow additive protocol fields.
- Invalidate cached binary/capability state when the resolved CLI file
  identity changes so a modified managed binary is verified again.
- Stop serializing legacy resource credentials into pickle payloads.
- Define the retained legacy resource base classes as explicit abstract
  contracts instead of runtime `NotImplementedError` placeholders.
- Interpret naive datetimes as UTC so request timestamps do not depend on the
  host timezone.
- Make the hash-pinned Linux CI lock complete across Python 3.10 through 3.14.

---

## [1.0.6] - 2026-01-22

### Fixed
- Fix an issue where the home directory already exists

### Changed

- Unsupported python 3.6 and python 3.7
- Update `README.md` file

---

## [1.0.5] - 2025-12-30

### Added
- Support python 3.13 and python 3.14

### Changed

- Update the generated code:
  - Update binary version to 1.0.106
  - Update tox version and the `tox.ini` file
  - Add python 3.13 and 3.14 in envlist of the tox ini

- Announce the planned deprecation of Python 3.6 and Python 3.7.

- Update `README.md` file

---


## [1.0.4] - 2025-04-15

### Fixed
- Fix home dir issue
- Thread-safe implementation for making binary calls in Python using locks to prevent race conditions

### Changed

- Update the generated code:
  - Update binary version to 1.0.101

---

## [1.0.3] - 2024-11-08

### Fixed
- Fix the binary in Linux ARM64 issue

### Changed
- Rename to `lockersm`: The old package `lockerpm` is deprecated.

---
## [1.0.2] - 2024-09-18

### Added
- Support Linux ARM 64

### Changed

- Update the generated code:
  - Update binary version to 1.0.98

### Fixed
- Fix `None` issue when call the `.get()` function

---

## [1.0.1] - 2024-07-05

### Added
- Add `locker.client.Locker.export()` function to export secrets

### Changed

- Update the generated code:
  - Update binary version to 1.0.94
  - Replace the binary params: Replace the `--data` param by specific params.
- Update unit tests:
  - Update locker client unit tests
  - Add python 3.11 and 3.12 in envlist of the tox ini

- Update `README.md`

### Fixed

- Fix `.get()` function when getting the value of the secret associated with a specific environment
- Fix `.retrieve()` func when retrieving a secret associated with a specific environment
- Fix downloading issue: check the checksum when downloading the binary

---

## [1.0.0] - 2024-04-17

### Changed

- Update the generated code
  - Change `locker.binary_adapter.BinaryAdapter` object: Add `resttime` and `fetch` parameters
  - Update `locker.binary_adapter.BinaryAdapter.specific_cli_error` function: Re-build error code
  - Change `locker.client.Locker` client: Add `resttime` and `fetch` options

- Update `README.md`

### Fixed

- Fix the logging issue

---

## [Pre-1.0 development] - 2023-06
 
### Added

- Base structure of the Python SDK
- Use `BinaryAdapter` to integrate with the CLI binary

### Changed

### Fixed
