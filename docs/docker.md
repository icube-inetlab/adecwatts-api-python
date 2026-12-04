# Docker

The driver's own image runs the `adecwatts` command (`check`, `read`,
`capture`, `replay`, `channels`) in one-shot containers. monitoring's image
(its `docker/Dockerfile` with `DRIVERS=adecwatts` and
`docker/docker-compose.adecwatts.yml`) carries this driver as a submodule and
runs the acquisition service instead; see monitoring's `docker/README.md`.

## Image

`docker/Dockerfile`, built from the repository root:

- base `python:3.12-slim`, uv 0.10.9 (the version that wrote `uv.lock`) copied
  from `ghcr.io/astral-sh/uv:0.10.9`;
- `uv sync --frozen --no-dev --no-editable`: pyserial and the package into
  `/opt/adecwatts/.venv`, with the image's Python 3.12 (uv's Python downloads
  off); no dev group, so no pytest;
- user `adecwatts`, uid and gid 1000 (build args `UID`, `GID`), member of group
  `dialout`; tini as PID 1, `ENTRYPOINT adecwatts`, default command `--help`;
  working directory `/data`;
- `.dockerignore` keeps `.git`, environments, caches, `tests/` and captures
  out of the build context.

## Compose

`docker/docker-compose.yml` needs three settings, and refuses to start without
any of them:

| Variable | Use |
|---|---|
| `ADECWATTS_PORT` | the MV2's port, a `/dev/serial/by-id/...` path, mapped at the same path inside and out, so that one TOML serves the host and the container |
| `ADECWATTS_CONFIG_DIR` | the directory of the TOML, mounted read-only at `/config` |
| `ADECWATTS_OUTPUT_DIR` | a directory writable by uid 1000 (or the `UID` built in), mounted at `/data` |

`ADECWATTS_IMAGE` names the image (default `adecwatts-dev`).

Copy `examples/adecwatts.example.toml` to `examples/adecwatts.toml` and edit
it for your MV2. Set `ADECWATTS_PORT` to the port in the TOML.

```sh
export ADECWATTS_PORT=/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0
export ADECWATTS_CONFIG_DIR=$PWD/examples ADECWATTS_OUTPUT_DIR=$HOME/adecwatts-out
docker compose -f docker/docker-compose.yml build
docker compose -f docker/docker-compose.yml run --rm -T adecwatts check --config /config/adecwatts.toml
docker compose -f docker/docker-compose.yml run --rm -T adecwatts \
    read --config /config/adecwatts.toml --seconds 60 -o run.ndjson     # ~/adecwatts-out/run.ndjson
docker compose -f docker/docker-compose.yml run --rm -T adecwatts \
    read --config /config/adecwatts.toml --format legacy --channels m1.ch1 | consumer
```

`-T` gives the container no terminal, so that stdout pipes cleanly.

Safe and explicit: the container is not privileged, sees one device and has
no network (`network_mode: none`). `check --web` needs the web UI's network:
run it on the host. The container refuses to start while the port is absent;
each one-shot run maps the port again, so a USB re-enumeration needs nothing
recreated. Containers and the image carry the label `org.icube.adecwatts-dev=1`.

## Exclusive access

The port is opened with `exclusive=True` and `TIOCEXCL`. The image's user is
not root, so `TIOCEXCL` holds: a second reader, on the host or in another
container, gets `cannot open: Device or resource busy` with a `fuser` hint, in
both directions. Root with `CAP_SYS_ADMIN` bypasses `TIOCEXCL`. A privileged
container's device nodes also have separate `flock` locks from the host's.
A second reader can open the port and then fail on its first read with
`device reports readiness to read but returned no data`. Keep one reader.
See [Hardware testing](hardware-testing.md).

## Permissions

The port must be mapped read-write (compose's default, `rwm`): pyserial opens
it for reading and writing although the driver never writes. A read-only
mapping (`--device <port>:<port>:r`) fails with `cannot open: Operation not
permitted`, and the hint names group dialout and the read-write mapping.
See [Hardware testing](hardware-testing.md).
