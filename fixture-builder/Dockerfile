FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends par2 p7zip-full python3 zip \
    && rm -rf /var/lib/apt/lists/*

COPY build_fixture.py /usr/local/bin/build-fixture
ENTRYPOINT ["python3", "/usr/local/bin/build-fixture"]
