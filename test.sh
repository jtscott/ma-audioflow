#!/bin/sh
# Run the tests against a version of the Music Assistant server: SERVER=beta ./test.sh
# Without SERVER it is the one in Dockerfile.test. Arguments go to pytest.
cd "$(dirname "$0")" || exit 1
image=ma-audioflow-test${SERVER:+-$SERVER}
docker build -q -f Dockerfile.test ${SERVER:+--build-arg "SERVER=$SERVER"} -t "$image" . >/dev/null || exit 1
exec docker run --rm -v "$PWD":/work -e PYTHONDONTWRITEBYTECODE=1 "$image" \
  /app/venv/bin/python -m pytest -p no:cacheprovider -q "$@"
