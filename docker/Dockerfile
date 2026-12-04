# Image of the driver alone: the `adecwatts` command, run as a non-root user in
# group dialout (docs/docker.md). monitoring's own image (its docker/Dockerfile
# with DRIVERS=adecwatts) carries this driver as a submodule instead.
#
#   docker build -f docker/Dockerfile -t adecwatts-dev .
#
# The build context is the repository root. UID and GID set the user's ids, so
# that it can write to the bind-mounted output directory (default 1000:1000).

FROM ghcr.io/astral-sh/uv:0.10.9 AS uv

FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

ARG UID=1000
ARG GID=1000
RUN groupadd --gid "${GID}" adecwatts \
    && useradd --uid "${UID}" --gid "${GID}" --groups dialout \
        --no-create-home --shell /usr/sbin/nologin adecwatts

COPY --from=uv /uv /usr/local/bin/uv
COPY . /opt/adecwatts

# The locked dependencies (pyserial) and the package itself, not editable, into
# /opt/adecwatts/.venv, with the image's Python 3.12 (uv would otherwise fetch
# the newest Python). No dev group: the image carries no test tooling.
ENV UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1
RUN cd /opt/adecwatts && uv sync --frozen --no-dev --no-editable

ENV PATH="/opt/adecwatts/.venv/bin:${PATH}"
USER adecwatts
# Relative output paths (-o run.ndjson) land in the output bind mount.
WORKDIR /data

ENTRYPOINT ["/usr/bin/tini", "--", "adecwatts"]
CMD ["--help"]
