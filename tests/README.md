# Tests

Two tiers (`conftest.py`): the default tier needs no hardware (synthetic
streams, the captures of `data/`, a pty for the port, a fake web UI on
127.0.0.1); the `adecwatts` tier (`--run-adecwatts`, plus
`ADECWATTS_TEST_CONFIG=<the host's TOML>`) needs a real MV2 over USB.

```sh
uv run pytest -q            # default tier
uv run ruff check .
```

Expected values come from the specs in `docs/` and from the audit's
independent decoder (`data/README.md`), never from the driver itself.
Basenames are unique across monitoring's test paths (`test_adecwatts_*`,
`adecwatts_streams.py`); there is no `__init__.py`.

One module per subject, `test_adecwatts_<subject>.py`; its docstring says what it
covers. `adecwatts_streams.py` holds the synthetic streams and shared helpers,
`data/` the capture excerpts, web answers and audit reference with their
provenance (`data/README.md`), and `test_adecwatts_hardware.py` the `adecwatts`
tier.
