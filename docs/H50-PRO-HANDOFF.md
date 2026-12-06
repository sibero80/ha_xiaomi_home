# Xiaomi H50 Pro (`xiaomi.vacuum.ov42gl`) — work handoff

State of the fork at the time of writing, what was proven on real hardware,
what is unverified, and exactly what to do next. Written 2026-12-05.

Everything below was measured against a live robot, not inferred from docs.
Where something is a guess it is marked **UNVERIFIED**.

---

## 1. The device

| | |
|---|---|
| Model | `xiaomi.vacuum.ov42gl` (H50 Pro) |
| Spec urn | `urn:miot-spec-v2:device:vacuum:0000A006:xiaomi-ov42gl:2` |
| did | `1194873182` |
| IP | `192.168.1.248` (DHCP) |
| MAC | `CC:61:46:03:64:12` |
| Serial | `69966/B2AE7F6UA03652` |
| Firmware | `4.5.8_0087` (stock, unmodified) |
| SoC / OS | SigmaStar SSU9222D, Linux 5.10.117, `everest-server` |
| Token | 32 hex chars, stored on the capture host at `/root/xiaomi/miio.token` (0600) |

Firmware image `ov42gl_4.5.8_0087.bin`, 45,161,985 B,
md5 `e0e89425de7cfd50ff482fc9797c2325`. Unpacked and analysed; root password is
`3irobotix`, `sshd`/`adbd` are gated on `/userdata/debug_ssh` and
`/userdata/debug_adb`. **No image was flashed and nothing on the rootfs was
modified** — the entire approach is stock firmware + local protocol.

## 2. Protocol: OT, not classic miIO

The vacuum listens on UDP 54321 and speaks Xiaomi's **OT** framing. Classic
miIO framing (what `python-miio` implements, and therefore what HA core's
`xiaomi_miio` integration uses) does **not** work for commands.

### Framing

```
struct.pack('>HHQI16s', 0x2131, total_len, did, offset, token)
body   = AES-128-CBC(PKCS7) of the RPC JSON
key    = md5(token)
iv     = md5(key + token)
bytes[16:32] = md5(packet[0:total_len])      # checksum lives *inside* the header
offset = int(time.time()) - device.offset    # device.offset from the keepalive
```

There is **no trailing checksum**, and the token is not transmitted. Payload is
MIoT RPC: `get_properties`, `set_properties`, `action` with `siid`/`piid`/`aiid`.

### Discovery / keepalive (32 B)

```
b'!1\x00\x20' + b'\xff' * 12 + b'MDID' + struct.pack('>Q', did) + b'\x00' * 4
```

The device replies with a 32-byte keepalive carrying its did and its **uptime**
clock. Derive `device.offset = now - uptime` from it; every later request must
express `offset` on the device's clock, otherwise the packet is silently
dropped.

### Why classic miIO looks like it works but does not

Bytes 0–11 are **byte-identical** between the two formats (`21 31`, length,
`00000000`, then the 32-bit did). They diverge at 12–32:

| | 0–12 | 12–16 | 16–32 | 32… | tail |
|---|---|---|---|---|---|
| miIO | magic+len+`0`+did | `ts` | **token** | encrypted | **md5 (16 B)** |
| OT | magic+len+did(u64) | `offset` | **md5 (16 B)** | encrypted | none |

Measured consequences:

- python-miio's discovery packet (`21310020` + 28×`FF`) **is answered** — 32 B
  back, correct did. So `miio discover` will *list* this robot, and
  `send_handshake()` succeeds. Do not read that as support.
- Legacy-framed `get_properties`, `miIO.info` and `get_prop` get **zero
  replies**: six packets from the same socket right after a successful
  handshake, timestamp both device-clock+1 and zeroed. The identical
  `get_properties` payload over OT framing returns `code 0`.
- python-miio also assumes header `ts` is Unix time
  (`send_ts = self._device_ts + timedelta(seconds=1)`); this device reports
  uptime (e.g. `8865`), so it would transmit 1970 timestamps even if framing
  worked.

**Conclusion:** HA core `xiaomi_miio` cannot drive this robot. Do not spend
time there. The `ha_xiaomi_home` fork is the only viable vehicle, because
`miot/miot_lan.py` already implements OT completely.

## 3. Read-only baseline (proven)

A full sweep of siid 2 + siid 3 was performed: **all 101 readable properties
answered `code 0`**. Snapshot: `/root/xiaomi/lan-baseline.json`, packet capture
`/root/xiaomi/lan-ot-proof.pcap`.

Reduced fields that matter for entities:

- `2/1` — firmware info (empty in the local reply; do not identify via siid 1)
- `2/2` — `status` (important enum, see below)
- `2/3` — battery
- `2/4` — `sweep-mop-type`
- `2/5` — `sweep-type` (clean type; **not** suction)
- `2/9` — `mode` (**this is suction**: 1 Silent, 2 Basic, 3 Strong, 4 Full Speed)
- `2/12` — zone ids (empty until a map exists)
- `2/16` — room information: `{"rooms": [], "map_uid": 0}` on a fresh robot

Actions (64 on the device): `start-sweep`=1, `stop-sweeping`=2,
`stop-and-gocharge`=3, `pause-sweeping`=7, `continue-sweep`=8,
`get-room-configs`=11 (service 2), `start-vacuum-room-sweep`=16 (service 2,
`in=[15]` `vacuum-room-ids`), `start-build-map`=17, `stop-working`=51; `identify`
on siid 6, `start-charge` on siid 3.

Room payload format is a single comma-separated string, e.g. `"4"` or `"4,7"`
(verified on the robot 2026-08-08).

## 4. What this branch changes

### 4.1 LAN gating bug (`miot/miot_client.py`, `miot/miot_cloud.py`)

**This is the change that makes local control possible at all.**

`miot_cloud.py` stored the cloud `pid` field as-is under `connect_type`.
For this account the field arrives as the **string** `"0"`, while
`miot_client.py` filtered candidates with
`info['connect_type'] in [0, 8, 12, 23]`. A string never matches an int, so the
LAN candidate dict was always empty and every device stayed on the cloud path —
without any error in the log.

Changes:

- `miot_cloud.py`: `_pid_as_int()` coerces `pid` to `int` when possible.
- `miot_client.py`: both filter sites (initial connect and device-list refresh)
  now call one shared `_lan_candidate_devices()` instead of duplicating the
  comprehension. It coerces `connect_type`, skips non-LAN values with a
  `_LOGGER.debug`, and logs `lan candidate list, ...` at INFO.

**The diagnosis has since been confirmed against the live account**, without
Home Assistant: `/root/xiaomi/tools/check_lan_gating.py` lifts `_pid_as_int`
and `_lan_candidate_devices` straight out of the source with `ast` (so the code
that runs is the code that ships), feeds them the real cloud device list, and
prints both the fixed and the pre-fix result. Run it with
`cd /root/xiaomi && .venv/bin/python tools/check_lan_gating.py`; exit 0 is pass:

```
LAN 1194873182  pid='0' type=0  xiaomi.vacuum.ov42gl
LAN 320482329   pid='0' type=0  roborock.vacuum.s5e
LAN 994217844   pid='0' type=0  xiaomi.fan.p70
candidates: 3 of 3 (expected 3)
--- before the fix (raw pid, no int()) ---
devices dropped by `pid in (0, 8, 12, 23)` on a string: 3
ok: fix recovers all 3 device(s)
RESULT: PASS
```

All three account devices report `pid` as the string `"0"`, so before the fix
the candidate list was empty for the whole account — not just the vacuum.
Password login is refused on this account (2FA), so the script reuses the
session tokens in `/root/xiaomi/session.env` (`extract_session.sh`).

What this still does **not** prove: that Home Assistant actually connects over
OT once the list is non-empty. That needs the runtime check in §6 step 1.

### 4.2 Suction level (`miot/specs/spec_modify.yaml`)

`vacuum.py` binds fan speed to a property literally named `fan-level`; this
device calls it `mode`. Rather than special-casing a model in Python, the
override is data-only:

```yaml
urn:miot-spec-v2:device:vacuum:0000A006:xiaomi-ov42gl:2:
  prop.2.9:
    name: fan-level
```

This keeps `mode` semantics intact for every other vacuum model, which matters:
`mode` means suction on this device but cleaning mode on others.

### 4.3 Raw actions (`vacuum.py`)

- `SEND_COMMAND` is now advertised whenever `_action_map` is non-empty, with
  `async_send_command()` taking an action name from any service on
  `spec_instance` (`start-vacuum-room-sweep`, `start-sweep`, `stop-working`,
  …) and formatting params as `[{'piid': ..., 'value': ...}]` for
  `miot_client.action_async`. Unknown names raise with the list of valid ones.
- `_run_action()` handles both spec actions and `_RawAction(siid, aiid)` pairs,
  for actions that exist on the device but are not in the vacuum device map.
- `async_stop()` falls back to `stop-working` (`2/51`, resolved from
  `spec_instance` actions) when `stop-sweeping` is absent, and `STOP` is
  advertised accordingly. `stop-sweeping` (2/2) does exist here, so the
  fallback is defensive rather than active.
- `VacuumActivity` status mapping in `Vacuum.__init__` covers all 24 `status`
  (`2/2`) values on `ov42gl` (including `MultiTaskStationWorking`,
  `MultiTaskRecharge`, `MappingPause`, `GoChargeBuildingMap`, `WashBreak`,
  `Remote`, `StationAssistingCleaning`, `StationAssistingCleaned`,
  `GoChargeInStationAssistingCleaning`).

### 4.4 Room cleaning / `CLEAN_AREA` (`vacuum.py`)

Implemented but **UNVERIFIED — it cannot be tested until the robot has a saved
map**. Gated on `ROOM_CLEAN_MODELS = {'xiaomi.vacuum.ov42gl'}` and on the core
version having `VacuumEntityFeature.CLEAN_AREA` (2025.6+; imported defensively,
so older cores just don't get the feature).

- `async_get_segments()` reads `2/16` via `miot_client.get_prop_async` and maps
  it through `_parse_rooms()`.
- `async_clean_segments()` checks `status`: if the robot is not docked, it
  runs `stop-working` (`2/51`) and waits 4 seconds (guard against the paused-job
  whole-house fallback), then calls `2/16` (`start-vacuum-room-sweep`) with
  `in_list=[{'piid': 15, 'value': '4,7'}]`.
- `_parse_rooms()` accepts `rooms` / `room_list`, and the keys
  `id|room_id|roomId|roomID` and `name|room_name|roomName|description`.
  The robot currently answers `{"rooms": [], "map_uid": 0}` because no full
  map has ever been built. Any unknown shape returns `[]` rather than raising,
  so the entity stays healthy.

### 4.5 LAN-first property reads (`miot/miot_client.py`)

`get_prop_async()` and `__refresh_props_handler()` now prefer Gateway / LAN when
`CtrlMode.AUTO` is active and the device is online locally, falling back to the
cloud HTTP endpoint when local is unavailable or fails. `__refresh_props_from_lan`
also preserves non-LAN items in `_refresh_props_list` instead of dropping them.

## 5. What is still broken or unproven

1. **Write path unverified.** Every test so far was read-only by design: no
   `set_properties`, no `action`, and the robot was never made to move or leave
   the dock. `miot_lan.py`'s write path is unexercised.
2. **No saved map**, therefore no room list. Until then `CLEAN_AREA` is dead
   code and `2/12` stays empty.
3. **LAN prerequisites in HA.** `MIoTLan` only starts when `net_interfaces` is
   configured in **Configure → Update LAN control config**, and local push
   (`miIO.sub`) requires `enable_subscribe` enabled in the same screen.
4. **Map is not available locally.** siid 10 values are object-store names, so
   the map has to be fetched separately; there is no local map entity here.
5. **Never add this model to `profile_models.yaml`.** That file gates the
   Xiaomi cloud *spec* fetch; the spec is already cached and the whole point is
   to work without cloud dependence.
6. **Firmware update pending**: cloud reports `4.5.8_0085`, the image on disk is
   `0087`. SigmaStar secure-boot fuse state is still unknown, so no
   modified image has been flashed.
7. `image.py`-style entities, `identify`, and cleaning history were not
   reviewed — out of scope for this pass.

## 6. Next steps, in order

1. **Verify the gating fix and LAN reads in a running HA.**
   - In HA **Configure → Update entity conversion rules** (so `spec_modify.yaml`
     takes effect) and **Update LAN control config** (select the LAN interface
     and enable `enable_subscribe`).
   - Enable debug for `custom_components.xiaomi_home.miot.miot_client`,
     `custom_components.xiaomi_home.miot.miot_lan`, and
     `custom_components.xiaomi_home.vacuum`, reload the integration, and confirm
     `lan candidate list, ... selected ['1194873182']`, `subscribe success`,
     and `lan get prop`.
2. **Prove the write path with something inert.** `identify` (siid 6) is the
   safest first write: it beeps, moves nothing. Only after that, try
   `set_properties` on `2/9` while docked.
3. **Build a map once** (full run, unavoidable). Then dump `2/16` and `2/12`
   with the OT probe and verify `_parse_rooms()` + `CLEAN_AREA` against real data.
4. **Confirm the fan-speed ladder** in the UI: Silent / Basic / Strong /
   Full Speed from `2/9`.
5. Consider `stop-working` vs `stop-sweeping` behaviour: both exist, and
   `async_stop` currently prefers `stop-sweeping`.

## 7. Tooling on the capture host

- `/root/xiaomi/tools/ot_probe.py` — subcommands `probe`, `listen`,
  `get SIID PIID`, `getmany SIID:PIID ...`. Derives the clock offset from the
  device's own keepalive. This is the fastest way to inspect any property.
- `/root/xiaomi/lan-baseline.json` — 101-property snapshot.
- `/root/xiaomi/lan-ot-proof.pcap` — probe + encrypted RPC, packet level.
- `/root/xiaomi/h50-repo-assessment.md` — assessment of all five candidate
  repos (this fork, HA core `xiaomi_miio`, Valetudo, and two community
  add-ons), including why the others were rejected.
- `/tmp/xiaomi.vacuum.ov42gl.json` — the MIoT spec (regenerate from the cloud if
  lost; it is also embedded in the firmware image).

## 8. Verifying changes

Home Assistant is **not installed** on the capture host, so code-level checks run
here while live runtime checks run on the HA host (`192.168.1.140`, HA `2026.11.3`).

| Check | Result |
|---|---|
| `python3 -m py_compile` on `vacuum.py`, `miot_client.py`, `miot_cloud.py` | pass |
| `pytest -v -m github ./test/check_rule_format.py` | pass (9 passed) |
| `tools/check_lan_gating.py` — shipped code + live device list | pass, 3/3 candidates |
| Standalone unit tests (`vacuum.py` + LAN-first `miot_client.py`) | pass |
| `tools/ot_probe.py sub --wait 5` (silent `miIO.sub` / `miIO.unsub`) | pass (`code: 0` / `code: 0`) |
| HA `2026.11.3` live runtime (`MIoTLan` on `enp6s18`) | **pass (read-only + push sub)** |
| HA write path (`set_properties`, `action`) & mapping/`CLEAN_AREA` run | **not run yet** (deferred until daytime/mapping) |

Live HA `2026.11.3` verification observed (2026-12-06):
- `miot lan init, {'enp6s18'}` and `created socket, enp6s18, 49454`
- `lan candidate list, ['1194873182', '320482329', '994217844'], selected ['1194873182', '320482329', '994217844']`
- `change online, 1194873182, True` and `subscribe success, enp6s18, 1194873182`
- `lan device state changed, 1194873182, {'online': True, 'push_available': True}` and `device sub changed, 1194873182, from None to lan`
- `275` entities registered for `ov42gl`; `vacuum.xiaomi_de_1194873182_ov42gl` state `'docked'`, `fan_speed='Standard'`, `fan_speed_list=['Silent', 'Standard', 'Strong', 'Turbo']`, `supported_features=29500` (`PAUSE`, `STOP`, `RETURN_HOME`, `FAN_SPEED`, `SEND_COMMAND`, `LOCATE`, `STATE`, `START`, `CLEAN_AREA`).

Useful when a runtime check fails: `tools/ot_probe.py` talks to the robot
directly with the same OT framing HA uses (`probe`, `listen`, `sub`, `get SIID PIID`,
`getmany SIID:PIID ...`), which separates "protocol is wrong" from "the
integration is wrong".

---

## 9. Getting this branch onto GitHub

**Done.** The fork exists and the branch is pushed:

| | |
|---|---|
| Fork | https://github.com/sibero80/ha_xiaomi_home |
| Branch | `h50-pro-support` |
| Remote | `fork` (`git@github.com:sibero80/ha_xiaomi_home.git`) |
| Open PR against upstream | https://github.com/xiaomi/ha_xiaomi_home/compare/main...sibero80:h50-pro-support |

`origin` is still `xiaomi/ha_xiaomi_home` so upstream stays clean; the fork is
remote `fork` (`git@github.com:sibero80/ha_xiaomi_home.git`). Auth on the capture
host is an ed25519 key in `/root/.ssh/` that GitHub resolves as user `sibero80`
(`ssh -T git@github.com`). No `gh` CLI login and no token are needed — plain
`git push fork h50-pro-support` works.

`/root/xiaomi/push-fork.sh` is now superseded and can be ignored; it only ever
wrapped a `gh repo fork` that is no longer needed. Later commits are pushed
the same way: `git push fork h50-pro-support`.
