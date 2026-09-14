# Rootless two-stage image: the builder keeps the build tools, the runtime stays slim.
# EXTRA_PIP_PACKAGES adds packages at build time without touching requirements.txt, e.g.
#   docker build --build-arg EXTRA_PIP_PACKAGES=certbot-dns-route53 .

# python:3.13-slim, pinned by digest so the base cannot change under us.
ARG BASE_IMAGE=python:3.13-slim@sha256:9d2e5553305c7c7b0097999bb17187c69b921ccd6bc9d40e4bb5ebe652c00285

# ---- builder ----
FROM ${BASE_IMAGE} AS builder

RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY ./SSL_Certificate_App/requirements.txt .
ARG EXTRA_PIP_PACKAGES=""
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt ${EXTRA_PIP_PACKAGES}

# ---- runtime ----
FROM ${BASE_IMAGE}

# wget fetches the ISRG root at the start of each run.
RUN apt-get update \
 && apt-get install -y --no-install-recommends wget ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /home/appuser/certicopter
# HOME must be writable for the arbitrary UID the platform assigns.
ENV HOME=/home/appuser/certicopter

COPY --from=builder /wheels /wheels
COPY ./SSL_Certificate_App /home/appuser/certicopter
ARG EXTRA_PIP_PACKAGES=""
RUN pip install --no-cache-dir --no-index --find-links=/wheels -r requirements.txt ${EXTRA_PIP_PACKAGES} \
 && rm -rf /wheels

# Rootless platforms assign a random UID that is always in group 0, so group 0 needs
# the same permissions as the owner.
RUN mkdir -p files/logs files/certificates \
 && chgrp -R 0 /home/appuser \
 && chmod -R g=u /home/appuser

# The UID may be overridden at runtime; the GID stays 0.
USER 1001:0

CMD ["python", "app_starter.py"]
