# Change Log

All notable changes to this project will be documented in this file.


---

## [1.0.1b1] - 2024-04-22

### Added
- Add `locker.client.Locker.export()` function to export secrets

### Changed

- Update the generated code:
  - Update binary version to 1.0.86
  - Replace the binary params: Replace the `--data` param by specific params.

- Update unit tests:
  - Update locker client unit tests
  - Add python 3.11 and 3.12 in envlist of the tox ini

- Update `README.md`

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
