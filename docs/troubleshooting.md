# Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `not_found` error | wrong port path, device not mapped into the container | use the `/dev/serial/by-id/` path; map it with the same path in Docker |
| `permission` error | user not in dialout; device mapped read-only | `usermod -aG dialout <user>` and log in again; `group_add: [dialout]`, map read-write |
| `busy` error | another reader holds the port | `fuser -v <port>`; stop it |
| no valid frame at start | master unpowered, wrong port, CP2102 stuck | check the master's power; if the USB device does not enumerate: master off, replug USB, master on |
| "the device sends N blocks, the config declares M" | a 6I was not found at boot, or the config is wrong | power-cycle the master with USB connected; check with `adecwatts check --web` |
| `check --web` reports missing or shifted modules after `check` passes, or a channel shows another load | a 6I did not answer at the master's boot and the later modules moved up a block. The config has the right block count and the wrong module identities. | keep the config for the full chain and power-cycle the master (USB connected, no cable touched) until `check --web` matches that chain |
| `module_count_mismatch` in mid-run | the frame's block count changed | check the RJ chain; restart the master the safe way |
| `module_invalid` | a module was cut off (its block reads NaN) | check its RJ cable (never hot-plug) |
| `port_silent` | no byte for 0.1 s: power cut, master off | the run continues; check the master's supply |
| exit 1 `port_lost` | USB unplugged | replug the safe way, start a new run |
| a second reader opens the port, then fails: "device reports readiness to read but returned no data"; or frames lost | a privileged container (root) bypasses TIOCEXCL and shares no flock with the host | run the MV2 container unprivileged |
| `device_not_found` in monitoring's long-running container after a USB replug | the port came back under another tty number; a static device mapping still points to the old node | `docker compose up -d --force-recreate` |
| rows reach a consumer of monitor.py's stdout seconds late, in bursts | monitor.py's stdout is block-buffered (8 KiB) when it is a pipe | read monitoring's data endpoint (the service), or the driver's own `read` |

See [Hardware testing](hardware-testing.md) for the topology and port checks.
