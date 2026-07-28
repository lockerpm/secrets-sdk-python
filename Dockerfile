FROM python:3.12-slim@sha256:57cd7c3a7a273101a6485ba99423ee568157882804b1124b4dd04266317710de

WORKDIR /app

COPY requirements.txt requirements-test.txt requirements-ci.in requirements-ci.lock ./
RUN python -m pip install --disable-pip-version-check \
        --require-hashes -r requirements-ci.lock

COPY . .
RUN python scripts/verify_ci_supply_chain.py \
    && python -m pip install --disable-pip-version-check \
        --no-deps --no-build-isolation . \
    && python -m build --no-isolation

CMD ["python", "-m", "pytest", "-m", "not integration"]
