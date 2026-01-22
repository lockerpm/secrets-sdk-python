# Change Log

All notable changes to this project will be documented in this file.


---

## [1.0.7b1] - 2026-01-22

### Changed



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

- TODO: Python 3.6 and python 3.7 will be deprecated.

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

## [Unreleased] - 2023-06
 
### Added

- Base structure of the Python SDK
- Use `BinaryAdapter` to integrate with the CLI binary

### Changed

### Fixed
