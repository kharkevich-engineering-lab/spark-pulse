# A CPU stand-in for an inference engine, built in the CI job and never pushed.
# It answers /health and /v1/models, prints what it was started with, and says
# on stdout when it gets SIGTERM, which is how a run's stop is observed.
FROM python:3.13-slim
COPY server.py /opt/stub/server.py
RUN printf '#!/bin/sh\nexec python /opt/stub/server.py "$@"\n' > /usr/local/bin/stub-serve \
    && chmod 0755 /usr/local/bin/stub-serve /opt/stub/server.py
# The engine runs as the operator, whose uid is not in this image: nothing here
# may assume a user, a home or a writable working directory.
