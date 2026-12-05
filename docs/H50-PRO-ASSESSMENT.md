# H50 Pro (`xiaomi.vacuum.ov42gl`) — repo assessment and local-protocol action plan

Analysis only. No repository was modified. Commits examined (all cloned shallow into
`/root/xiaomi/src/`):

| repo | HEAD | date |
|---|---|---|
| hypfer/valetudo | `08162e5` | 2026-11-21 |
| xiaomi/ha_xiaomi_home | `75b3acb` | 2026-09-28 |
| MacSiem/ha-vacuum-water-monitor | `f56e793` | 2026-12-05 |
| vanessa/ha-xiaomi-vacuum-rooms | `de5e41f` | 2026-08-08 |
| home-assistant/core (sparse: `xiaomi_miio`) | `0e386697` | 2026-12-05 |

---

## 1. Bottom line

**None of the five implements the H50 Pro's own protocol.** But one of them already
contains a complete, working implementation of it — for other devices — and silently
skips nothing for our model. That repository is **`xiaomi/ha_xiaomi_home`**, and it is
the correct place to build.

The single most important finding contradicts the Phase 1 conclusion that the local
protocol is dead:

> `miot_lan.py` in ha_xiaomi_home implements the real device-side local transport
> (MIoT-OT over UDP/54321) including key derivation, packet framing and MD5 integrity.
> Our own `miio.py` probe used the *legacy* miIO hello — different magic byte order and
> a different packet layout. **We never actually spoke the protocol the device expects,**
> so "port 54321 is silent" was never a valid observation.

**Confirmed experimentally — see Phase A: the device answers, and full encrypted RPC works.**

---

## 2. Per-repo verdict

### `xiaomi/ha_xiaomi_home` — best current support. Vehicle for all further work.
- Official Xiaomi integration; `iot_class` is hybrid: cloud MQTT (MIoT-spec-v2) plus a
  real LAN stack in `custom_components/xiaomi_home/miot/miot_lan.py`.
- `vacuum.py` is generic and spec-driven — every MIoT property/action of service 2
  becomes an entity automatically. This is why the H50 Pro already works here.
- LAN is **not** user-toggleable; `miot_client.py` votes per device and
  `miot_lan.__update_devices()` decides. The exclusion list is
  `miot/lan/profile_models.yaml` (1646 lines, e.g. `roborock.vacuum.s5`, `viomi.vacuum.v10`).
  **`xiaomi.vacuum.ov42gl` and `ov42cn` are absent from it**, and the code path is:
  ```python
  if ('model' not in info or info['model'] in self._profile_models):
      _LOGGER.info('model not support local ctrl, %s, %s', did, info.get('model'))
      continue
  ```
  i.e. absent = *not* a profile device = LAN is attempted. The only other preconditions
  are `token` present and `len(token) == 32` — we have both (`/root/xiaomi/miio.token`).
- Weakness: the `vacuum` entity is thin. Only START/STOP/PAUSE/RETURN_HOME/LOCATE/FAN_SPEED,
  **no `send_command`**, no segments, no map. Actions (room sweep, room configs) surface
  as `notify` entities, which is why the rooms repo has to abuse `notify.send_message`.

### `vanessa/ha-xiaomi-vacuum-rooms` — best *working* H50 Pro experience, not a protocol.
- README: "Tested on a **Xiaomi H50 Pro** (`xiaomi.vacuum.ov42gl`)".
- Pure YAML HA scripts over `xiaomi_home`. No transport code, no Python device layer.
- Its value to us is documentary: it pins the **live exposed spec surface** for this
  chassis (service siid 2):
  | entity | siid/piid | kind |
  |---|---|---|
  | sweep-mop-type | 2/4 (select), start-only-sweep 2/4 | prop + action |
  | start-mop | 2/5 | action |
  | start-sweep-mop | 2/6 | action |
  | mode | 2/9 | prop |
  | mop-water-output-level | 2/10 | prop |
  | get-room-configs | 2/11 | action |
  | start-vacuum-room-sweep | 2/16 | action |
  | room-information | 2/16 | prop (sensor) |
  | stop-working | 2/51 | action |
- Constraint it documents: the map with named rooms must be created in the Mi Home app;
  HA cannot create it.

### `MacSiem/ha-vacuum-water-monitor` — unrelated to protocol; do not build here.
- `requirements: []`, `iot_class: local_polling`, `integration_type: service`. It is a pure
  estimator that consumes entities from *other* integrations and adds sensors + a card.
- H50 Pro support is a catalog row plus two manufacturer-declared wash volumes (180 ml
  first wash, 120 ml mid-task wash), explicitly marked **not** HA-verified, SKU/firmware
  unknown. Its own ledger still lists
  `xiaomi.vacuum.ov42gl:unresolved_public_spec` and `ha_bindings_verified: false`.
- One useful data point: `docs/coverage-report-2026-09-05.md:185` records that H50 Pro
  entities **disappeared after HA 2026.9.0** (issue #11) and attributes it to upstream
  Xiaomi MIoT availability, not to a rename. That is a symptom worth tracking.

### `home-assistant/core` → `xiaomi_miio` — structurally impossible for this model.
- Local-only via python-miio, and `const.py` imports exactly the Roborock model constants
  (`ROCKROBO_E2 … ROCKROBO_V1`) from `miio.integrations.vacuum.roborock.vacuum`.
- The whole component is keyed to the Roborock miIO method set (`app_get_*`, `miIO.*`).
  The H50 Pro's spec-v2 MIoT device has no overlap. Adding ov42gl here would mean writing
  a second, unrelated integration inside the same component. Not recommended.

**Measured on the robot (2026-12-05) — legacy miIO vs OT:**
- python-miio 0.5.12 (`miio/miioprotocol.py`) sends the 32-byte hello
  `21310020` + 28×`FF`. The robot **answers it**: 32 B back, did `1194873182`, its uptime
  clock, `FF`×16 in the checksum slot. So `miio discover` would *list* this robot.
- Legacy-framed commands get **no reply at all**: `get_properties`, `miIO.info` and
  `get_prop` were sent from the same socket immediately after a successful hello, with the
  timestamp set both to device-clock+1 and to 0 — six packets, six timeouts. The same
  `get_properties` payload over OT framing returns `code 0`.
- `miioprotocol.MiIOProtocol.send()` therefore raises `DeviceException("No response from
  the device")` on the first command, after a handshake that appeared to work.
- Second defect even if framing had worked: python-miio treats header `ts` as Unix time
  (`send_ts = self._device_ts + timedelta(seconds=1)`); this device reports uptime (`8865`
  s), so it would transmit 1970 timestamps. OT clients instead reconcile via
  `offset = now - device_ts`.
- Why the confusion is possible: bytes 0–11 are **identical** in both formats
  (`21 31` + len + `00000000` + did<2^32). They diverge at 12–32 — miIO puts `ts` then the
  **token**, with md5 appended at the end; OT puts `offset` then the **md5 in place**, with
  no trailing digest. Discovery packets are answered under either reading; commands are not.

### `hypfer/valetudo` — not supported, and not reachable soon.
- `docs/pages/general/supported-robots.md` is explicitly exhaustive: not on the list =
  not supported. No `ov42`, `H50` anywhere in docs or backend.
- `backend/lib/robots/3irobotix/` exists but contains only `ThreeIRobotixMapParser.js` —
  map parsing for CRL-200S-class robots sold as Viomi V6/SE, Conga 3290/3790, Proscenic M6
  Pro, Commodore CVR 200. Note the device's root password is literally `3irobotix` and the
  kernel was built by `robotix@robotics2`, so the OEM lineage matches — but the platform
  does not: ours is SigmaStar SSU9222D / Linux 5.10.117 / `everest-server`, theirs is the
  old 3irobotix cloud stack.
- Valetudo's model is not "add a driver": it requires root access plus emulation of the
  vendor cloud. Our secure-boot fuse state is still unknown, and universal root is
  unavailable without UART. Out of scope for this phase; revisit only after UART access.

---

## 3. The protocol finding that changes the plan

`miot_lan.py` gives us the authoritative local protocol for this device class. Details:

**Discovery probe (32 bytes, unicast to `<ip>:54321`)**
```
bytes[0:4]   = b'!1\x00\x20'                 # 0x2131 magic + len 32, BIG-endian
bytes[4:16]  = FF * 12
bytes[16:20] = b'MDID'
bytes[20:28] = struct.pack('>Q', virtual_did)  # 8-byte big-endian did
bytes[28:32] = 00 00 00 00
```
**Commands** — MIoT-OT, not legacy miIO:
```
header = struct.pack('>HHQI16s', 0x2131, total_len, did, offset, token)
body   = AES-128-CBC(PKCS7(json))  ,  key = md5(token),  iv = md5(key + token)
bytes[16:32] = md5(header_with_token + body)   # token field overwritten by digest
```
`offset` is a monotonic counter; responses are verified the same way (restore token at
[16:32], recompute md5). Payloads are MIoT RPC JSON (`get_properties`, `set_properties`,
`action`), not `miIO.*` methods.

Compare `/root/xiaomi/miio.py`:
```python
header = struct.pack("<HHI", MAGIC, 32, 0xFFFFFFFF) + struct.pack("<II", DID, ts)
```
- magic `0x2131` packed **little-endian** → `31 21`, official is `21 31` (`!1`)
- length `32` packed little-endian → `20 00`, official `00 20`
- no `MDID` cookie, no 8-byte did, md5 appended at the end instead of landing at [16:32]
- `cmd()` appends the digest after the ciphertext instead of inside the header

So every probe we sent was malformed at byte 0. **The device may well be answering the
correct protocol today.** This is the first thing to test, and it is a ~20-line change.

Caveat, stated honestly: absence from `profile_models.yaml` means the integration *tries*
LAN for this model; it does not prove the firmware answers. The `miio_client` evidence
(54321/`0xD431` present 10×, `--port` flag supported, daemon respawn every ~6 s) is
consistent with it answering.

---

## 4. Recommended action plan

Vehicle: **fork of `xiaomi/ha_xiaomi_home`**. Rationale: it is the only candidate that
already speaks to the device, already contains the correct local transport, and its
entities are generated from the device's own spec — so per-model work is data-driven, not
a rewrite. Valetudo is blocked on hardware; `xiaomi_miio` is architecturally wrong;
the water monitor and rooms repos are consumers, not providers.

### Phase A — Prove or kill LAN — **PASSED, verified 2026-12-05**
Tool: `tools/ot_probe.py` (`probe`, `listen`, `get SIID PIID`, `getmany SIID:PIID ...`).
Everything below was executed against `192.168.1.248:54321`; no actuating RPC was sent.

1. **Probe answered.** 32-byte `MDID` probe → 32-byte keepalive from `192.168.1.248:54321`:
   `21 31 00 20 00 00 00 00 47 38 51 5e | ...` — did `1194873182` matches, device clock
   7738 s, `data[16:20]=='MSUB'`, `data[24:27]=='PUB'`, sub_type 1 → wildcard subscribe
   supported. Round trip 18–35 ms.
2. **Encrypted RPC decodes.** `get_properties` siid 2 piid 2 → `{"id":1,"result":[{...,"code":0,
   "value":9}],"exe_time":10}`. MD5 integrity check passes with the stored token, so the
   token is current and the key derivation is correct.
3. **State agrees with the cloud.** Value `9` = *Charged*; battery `3/1` = 100, `3/2`
   charging-state = 1, `2/6`cleaning-area 0, `2/7` cleaning-time 0, `2/89` cleaning-progress 0.
   The robot never moved.
4. **Full read surface works.** All **101** readable properties of siid 2 and siid 3 answered
   `code 0` with no timeouts, in one sweep (`lan-baseline.json`).
5. **Captured evidence.** `lan-ot-proof.pcap` — 32 B in / 32 B out, then 128 B in / 128 B out.

Conclusions that change the plan:
- The previous "UDP 54321 is silent" reading was an artefact of the malformed legacy hello
  in `miio.py` (magic `31 21` instead of `21 31`, wrong header layout). Local control is
  **available** on stock `4.5.8_0087` — no rootfs modification is required for Phase C.
- Reads are cheap and complete. The remaining unknown is *writes* (actions/set_properties),
  which Phase C must prove one at a time, deliberately, with the robot off the dock.
- `2/16` room-information returned `{"rooms":[],"map_uid":0}` and `2/12` zone-ids is empty:
  the device has **no saved map yet**, so segment cleaning has nothing to target until a
  first full mapping run happens in Mi Home. Plan Phase C accordingly (map first, then rooms).
- Local `siid 1` identity strings (`manufacturer`, `model`, `firmware-revision`) come back
  empty; only serial-no `69966/B2AE7F6UA03652` is populated. The firmware version is in
  `2/1` as JSON and is also currently empty. Do not rely on siid 1 for device identification.
- Not yet tested: push/notify (`miIO.sub`), which HA needs for live entity state. It does
  not actuate the robot, but it does register a subscriber, so it was left for a deliberate
  run rather than folded into this read-only pass.

### Phase B — Gap analysis against the live device (1 day, needs working HA install)
1. Enable debug logging for `custom_components.xiaomi_home.miot.miot_lan` and confirm what
   the integration itself decides for did `1194873182` ("model not support local ctrl" in
   the log means our finding above is wrong — capture it verbatim).
2. Dump the full spec-v2 model for the device (`/tmp/xiaomi.vacuum.ov42gl.json` already on
   hand) and diff its services against what `vacuum.py` maps today.
3. Produce the capability table: every siid/piid × exposed-in-HA / missing / broken.

### Phase C — Close the gaps in `vacuum.py` (the actual deliverable)
Priority order, each independently shippable:
1. **`send_command` + segment cleaning.** Add `VacuumEntityFeature.SEND_COMMAND` and map
   `clean_segment`/`clean_room` to action siid 2 aiid 16 (`start-vacuum-room-sweep`) with
   room ids from 2/11 (`get-room-configs`). This removes the `notify.send_message` hack
   that the rooms repo depends on.
2. **Room list as an attribute** from the 2/16 room-information property, so scripts can
   resolve names without hardcoding ids.
3. **Mop controls**: expose 2/4 sweep-mop-type, 2/9 mode, 2/10 water output as proper
   `select` entities tied to the vacuum device (auto-generated today, but unnamed/ugly).
4. **Map**: establish whether this chassis exposes any map service over spec-v2. If not,
   state it plainly in docs — HA map support is then impossible without cloud endpoints.
5. Investigate the HA 2026.9.0 entity-disappearance regression (water-monitor issue #11).

### Phase D — Only if the goal is unclouding (separate decision)
A minimal local controller (`ot.py` + MQTT bridge) is feasible *once Phase A succeeds*,
and does not need Valetudo: the protocol is known, the token is known, no crypto is
involved beyond AES/MD5. Preconditions: a persistent host, room maps created via Mi Home,
and acceptance that OTA (4.5.8_0087 → next) may change the spec.

### Explicitly out of scope
- Flashing a modified rootfs (secure boot state unknown).
- Porting Valetudo to SigmaStar.
- Any change to `python-miio` / core `xiaomi_miio`.

---

## 5. Risks

- ~~The whole plan rests on Phase A.~~ Resolved: LAN works on stock firmware. The new
  load-bearing assumption is that the *write* path (actions, `set_properties`) is equally
  open — proven only per-command in Phase C, and it is the first thing to test.
- `profile_models.yaml` semantics are inverted from the obvious reading; a future upstream
  change to that condition would silently disable LAN for us.
- The device runs `4.5.8_0087`; the cloud's `checkversion` reported `curr 4.5.8_0085`,
  so an OTA is pending. Re-verify the spec after it.
- Token rotation exists (`_internal.token_updated`); a stale token fails silently with a
  bad-MD5 error, which is easy to misread as "protocol wrong".
