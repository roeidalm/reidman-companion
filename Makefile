PY := .venv/bin/python
.PHONY: setup test demo cloud
setup:
	python3 -m venv .venv
	$(PY) -m pip install --disable-pip-version-check --only-binary=:all: --require-hashes -r requirements-test.lock

test:
	$(PY) -m unittest discover -s tests -v

demo:
	ALLOW_DEMO=1 LOCAL_HTTP=1 $(PY) -m uvicorn app.main:app --host 127.0.0.1 --port 8096 --no-access-log

cloud:
	ALLOW_DEMO=1 $(PY) -m uvicorn app.main:app --host 0.0.0.0 --port 8080 --no-access-log --no-proxy-headers
