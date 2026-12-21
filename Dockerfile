FROM docker.io/library/python:3.13-slim-bookworm@sha256:281d39ff02e3b389401586134ff9e6572954687822a58055ec07a60ded4e0b7f AS base
WORKDIR /service
ENV DATA_DIR=/state PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN mkdir /state && chown 10001:10001 /state

FROM base AS test
COPY requirements-test.lock ./
RUN pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: --require-hashes -r requirements-test.lock
COPY app/ app/
COPY ui/ ui/
COPY tests/ tests/
USER 10001:10001
RUN python -m unittest discover -s tests -v

FROM base AS runtime
ENV HOME=/tmp
RUN apt-get update && apt-get install --no-install-recommends -y chromium-headless-shell fonts-liberation libatomic1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock ./
RUN pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: --require-hashes -r requirements.lock
COPY app/ app/
COPY ui/ ui/
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=4s --start-period=10s CMD ["python","-c","import urllib.request as u; u.urlopen('http://127.0.0.1:8080/api/health', timeout=3).read()"]
CMD ["python","-m","uvicorn","app.main:app","--host","0.0.0.0","--port","8080","--no-access-log","--no-proxy-headers"]
