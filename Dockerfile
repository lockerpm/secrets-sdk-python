FROM python:3.10

WORKDIR /app

RUN apt update && apt-get install -y twine

COPY . .

RUN python setup.py sdist

ARG TWINE_USERNAME

ARG TWINE_PASSWORD

RUN twine upload dist/*