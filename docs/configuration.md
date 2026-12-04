# Configuration

The driver reads one TOML file. The stream carries no module serial number and
no channel settings, so the file declares the channel mapping. Every field is
documented in [examples/adecwatts.example.toml](../examples/adecwatts.example.toml).

## Structure

```toml
[[device]]                      # one or more
name = "site-a"
serial_number = "02001109"      # the master module's serial number
port = "/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0"
mains_hz = 50                   # optional, default 50; only 50 is accepted
web_url = "http://192.0.2.10"    # optional, read-only check only

  [[device.module]]             # block 0: the master
  id = 0
  serial_number = "02001109"
  kind = "master-tri"
  channels = [
    { index = 1, name = "monitor A (master)", phase = 1 },
    { index = 2, name = "monitor B (master)", phase = 1, enabled = false },
  ]

  [[device.module]]             # block 1: the 6I with the lowest serial number
  id = 1
  serial_number = "04001121"
  kind = "6I"
  channels = [
    { index = 1, name = "monitor A (6I)", group = "desk", tags = ["screen"] },
  ]
```

## Rules

Every error names its location, for example
`adecwatts.toml: device[0].module[2].channels[1].index: 7 is out of range 1..6 for a 6I module`.
The CLI exits with status 2 on any of them.

| Location | Rule |
|---|---|
| file | readable UTF-8, valid TOML (a syntax error reports tomllib's line and column) |
| any table | an unknown key is refused, naming the allowed keys |
| `device` | at least one `[[device]]` table |
| `device[i].name` | required, `[A-Za-z0-9._-]+`, 1..64 characters, unique across devices; used in series ids |
| `device[i].serial_number` | required string of 1..16 digits; must equal the master module's serial number; unique across devices |
| `device[i].port` | required, printable, 1..4096 bytes in UTF-8 (prefer a `/dev/serial/by-id/` path) |
| `device[i].mains_hz` | optional integer, default 50. 60 is refused: "60 Hz is not validated: the divisor and the sampleCount band at 60 Hz are unknown"; any other value is refused |
| `device[i].web_url` | optional, printable, 1..4096 bytes in UTF-8, `http://` or `https://`; used only by `check --web` |
| `device[i].module` | 1..9 modules (master + up to 8 6I) |
| `module[b]` order | `module[0]` is the master (`kind = "master-tri"`); every later module is a `6I`; the 6I modules are listed in strictly ascending serial number |
| `module[b].id` | required integer: 0 for the master, 1..999 for a 6I; unique within the device. It names channels (`m<id>.ch<index>`) and need not equal the block |
| `module[b].serial_number` | required string of 1..16 digits, unique within the device |
| `module[b].kind` | `master-tri` or `6I`. `master-mono` is refused (block 0 layout untested) |
| `module[b].channels` | optional array of inline tables, default empty. A module without channels still counts for the block order |
| `channels[k].index` | required integer, 1..3 on a tri master, 1..6 on a 6I; unique within the module |
| `channels[k].name` | required, printable, 1..64 bytes in UTF-8; unique within the device |
| `channels[k].phase` | optional 1, 2 or 3 (default 1): the voltage the current is measured against, as set in the web UI |
| `channels[k].enabled` | optional boolean, default true: selected when no `--channels` is given |
| `channels[k].group` | optional, printable, 1..64 bytes in UTF-8; informational (run record) |
| `channels[k].tags` | optional array of at most 8 unique strings, printable, 1..32 bytes in UTF-8 each; informational |

Why the order rule: the master numbers the modules it finds at boot in serial
number order, whatever their position on the RJ chain, and block b of a frame
is the module with web `DeviceID` b. Listing the 6I modules in ascending serial
number makes the list order equal to the block order. Check it after any
hardware change with `adecwatts check --web`.

## Devices

A file may declare several devices. A run reads one: `--device SN` selects it by
its serial number, and may be left out only when the file declares exactly one
device. Several devices need several processes (one owner per port).

## Selection

Channel ids are `m<module id>.ch<index>`, for example `m1.ch2`.

- Without `--channels`: every enabled channel. The legacy format needs exactly
  one; with any other count it refuses to start and asks for `--channels`.
- With `--channels m0.ch1,m1.ch2`: those channels. Each must be declared and
  enabled; a duplicate, an unknown id or a malformed id is refused. The legacy
  format takes exactly one.
- Output order is always the configuration order, whatever the order given.
- The rich format adds the voltage of every phase the selected channels use.

`adecwatts channels --config FILE` lists the ids, phases, states and names.
