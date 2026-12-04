# Test data

Read-only fixtures of the default tier. Never regenerate them to make a test
pass: a mismatch is a suspected bug.

## Captures and web answers

Byte-exact copies of the test data of pywatt, an unpublished port (read-only
source), copied 2026-10-27.
The captures are raw MV2 USB streams (921600 baud) recorded on the
development bench (master 02001109, 6I 04001121/22/23).

| File | sha256 | Content |
|---|---|---|
| `t1.4_head40.bin` | `51d1b1c1e2f9dd6e664f696b91a81936a7e8955d9a9708f94c38d57d5a24e294` | master only (1 block, 77 B frames), 40 frames, ids 55742..55781 |
| `t1.6_cap0_head.bin` | `7da08ab2b92a386981c9b4555b0b24720c112f00e6121327cba925eb70852a32` | master only, the head of a capture: a 64-byte partial first frame (bad CRC), then 10 frames, ids 974..983 |
| `t2.1_head40.bin` | `e8e5aa94fc423962a6dceecfd8cb44188c3c1ad9dd315c8fd34f4a3008829f40` | master + one 6I (2 blocks, 125 B), 40 frames, ids 2130..2169 |
| `bench_cut_34855.bin` | `c02043e35bc048db0dcf37e8fdabed4e92f274aa2ab2411af71c6f83cf0eedcb` | 2 blocks, a mains cut: 10 normal frames, one with sampleCount 116, then 23 with sampleCount 200 and U1 about 0.57 V; ids 34855..34888 |
| `bench_k3_lag_20690.bin` | `a349c5f6e54756e40b9361d1aa2c514068c84d3f6350ec599365ca2f71b52cbe` | master + 3 6I (4 blocks, 221 B), 190 frames, ids 20320..20509; monitor A (ch1 of every module) switched on then off: two load edges |
| `bench_k3_missing22_626000.bin` | `0f30a9302f58d8637cb266c74c8b8b1e286979c5b399281aa31dbc82a0bf69ee` | 6I 04001122 missing at boot: 3 blocks (173 B) where the bench declares 4; 40 frames, ids 16016..16055 |
| `web_infos_status_6i.json` | `d81250613a4c5a7e28f1480adf613e6399b6e2000c92369c86dcdc2d82082711` | `v1/infos_status` of the web UI, master + 6I 04001121 (2026-09-30) |
| `web_infos_status_master_only.json` | `465ba671e59b952c5d2a224dacb594dde82c8f818665c4a94d053cf1c8dc9f35` | `v1/infos_status`, the 6I not found at boot (2026-10-02) |

## `audit_decode_reference.json`

The decoding reference of `test_adecwatts_decode.py`, derived once from the
audit's independent decoder, an unpublished one-off characterization tool
(sha256 `528fec4e6530f845dee8eda7410a4df5d13e488e8af05777b52d5c5b56edb352`),
with `python3 -I` on 2026-10-27; the tests never import it (it is not
available in CI). Per capture: the frames its `scan()` accepts (count, first
offset, size, first id), its rejects, the sampleCount of every frame, the
indices where the master payload (U and block 0 sums) differs from the previous
frame, a sha256 over every frame's sums, and the sums of one frame with
sampleCount 157 (`explicit`).

The audit divides the sums by the header sampleCount (vendor behaviour); the
driver divides by 156 (docs/protocol.md). So the reference stores the sums, not
the audit's volts and amperes: I and P sums are its `raw_i` / `raw_p` (block
major), the U sums are the first 12 bytes of its `payload` field, checked
against its `u` (`sqrt(U / sampleCount)`). The digest covers, per frame in
order, `struct.pack("<HI", id, sampleCount)` then every sum as a little-endian
float32 in the order U1..U3, I (block major), P (block major).

Derivation (run from a scratch directory holding copies of the captures):

```python
import hashlib, importlib.util, json, math, struct, sys
from collections import Counter
from pathlib import Path

AUDIT = "/path/to/the/audit/decoder.py"  # unpublished; its sha256 is above
spec = importlib.util.spec_from_file_location("audit_decoder", AUDIT)
rd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rd)
out = {}
for name in [
    "t1.4_head40.bin",
    "t1.6_cap0_head.bin",
    "t2.1_head40.bin",
    "bench_cut_34855.bin",
    "bench_k3_lag_20690.bin",
    "bench_k3_missing22_626000.bin",
]:
    raw = (Path(sys.argv[1]) / name).read_bytes()
    offs, ids, scs, lens, changes, bad, skipped = [], [], [], set(), [], Counter(), 0
    digest, explicit, prev = hashlib.sha256(), None, None
    for kind, off, info in rd.scan(raw):
        if kind == "bad":
            bad[info] += 1
            continue
        if kind == "skip":
            skipped += info
            continue
        f = rd.decode(info)
        d = f["sc"] if f["sc"] else 1
        u_sums = struct.unpack("<3f", f["payload"][:12])
        for us, ua in zip(u_sums, f["u"]):
            assert math.isclose(math.sqrt(us / d), ua, rel_tol=1e-15)
        vals = [*u_sums, *f["raw_i"], *f["raw_p"]]
        digest.update(struct.pack("<HI", f["id"], f["sc"]) + struct.pack(f"<{len(vals)}f", *vals))
        if prev is not None and f["payload"][:60] != prev:
            changes.append(len(offs))
        prev = f["payload"][:60]
        offs.append(off)
        ids.append(f["id"])
        scs.append(f["sc"])
        lens.add(f["len"])
        if explicit is None and f["sc"] != 156:
            explicit = {
                "index": len(offs) - 1,
                "sample_count": f["sc"],
                "u_sums": list(u_sums),
                "i_sums": f["raw_i"],
                "p_sums": f["raw_p"],
            }
    size = 6 + lens.pop() + 1
    out[name] = {
        "bytes": len(raw),
        "first_offset": offs[0],
        "frame_size": size,
        "first_id": ids[0],
        "frames": len(offs),
        "rejected": dict(bad),
        "bytes_outside_frames": skipped,
        "sample_counts": scs,
        "master_changes": changes,
        "sums_sha256": digest.hexdigest(),
        "explicit": explicit,
    }
json.dump(out, sys.stdout)
```

(The checked-in file is the same data, one key per line.)
