import os
import re
import sys
import subprocess

from setuptools import setup, find_packages, Command
from setuptools.command.test import test as TestCommand


__version__ = ''
with open('locker/__about__.py', 'r') as fd:
    reg = re.compile(r'__version__ = [\'"]([^\'"]*)[\'"]')
    for line in fd:
        m = reg.match(line)
        if m:
            __version__ = m.group(1)
            break


def _requirements():
    with open('requirements.txt', 'r') as f:
        return [name.strip() for name in f.readlines()]


def _requirements_test():
    with open('requirements-test.txt', 'r') as f:
        return [name.strip() for name in f.readlines()]


class PyTest(TestCommand):
    def finalize_options(self):
        TestCommand.finalize_options(self)
        self.test_args = []
        self.test_suite = True

    def run_tests(self):
        # import here, cause outside the eggs aren't loaded
        import pytest
        errno = pytest.main(self.test_args)
        sys.exit(errno)


with open('README.md', 'r') as f:
    long_description = f.read()

setup(
    name="locker",
    version=__version__,
    author="CyStack",
    author_email="contact@cystack.net",
    url="https://locker.io",
    description="Locker Secret Python SDK",
    long_description=long_description,
    long_description_content_type="text/markdown",
    keywords=[
        "django",
        "vault management",
        "security"
    ],
    # license = BSD-3-Clause  # Example license
    include_package_data=True,
    packages=find_packages(
        exclude=[
            "tests",
            "tests.*",
            "venv",
            "projectenv",
            "*.sqlite3"
        ]
    ),
    python_requires=">=3.6",
    install_requires=_requirements(),
    tests_require=_requirements_test(),
    cmdclass={
        'test': PyTest,
    },
    classifiers=[
        "Environment :: Beta",
        "Intended Audience :: Developers",
        "License :: OSI Approved :: BSD License",
        "Operating System :: OS Independent",
        "Programming Language :: Python",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3 :: Only",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.9",
        "Programming Language :: Python :: 3.8",
        "Programming Language :: Python :: 3.7",
        "Programming Language :: Python :: 3.6",
        "Topic :: Software Development :: Libraries :: Application Frameworks",
        "Topic :: Software Development :: Libraries :: Python Modules",
    ]
)