# Design Specification: Gateway-Edge Hybrid Rules Engine

## Status: APPROVED (OPTION B) — Rev 2, spray is round-trip gated

### Revision notes (why this differs from the first draft)
The first draft was written against an aspirational data flow, not the shipped code. A codebase pass turned up three corrections, now folded in below:
1. **The radar node fires the spray locally and instantly today**, then reports for logging only *after* the spray already happened (`firmware/node_c3.py:230`, comment: `"local deterrent FIRST (never network-gated)"`). Per explicit decision: **this changes** — the spray must now wait for the full gate chain (motion verification, rain, human filter) before firing. That means `node_c3.py` itself needs to change, which is new, higher-risk scope (real hardware, not just Pi/edge software) beyond the original draft's framing.
2. **Most of the "rules engine" already exists.** `hardware/gateway.py` has a real, tested decision core — `local_precheck()` (armed → override_stop → maintenance → irrigation → rain) and `resolve_motion()` (precheck → edge round-trip → fail-closed) — already wired up in `handle_motion()`. This spec's new settings must compose into that chain, not duplicate it.
3. **The proposed human-detection class IDs were fabricated.** `inference.rs`'s ImageNet-1k model has no literal "person" class, and the cited indices don't correspond to human-associated classes. Section E is now an open research item rather than a specified implementation.

---

## 1. Context & Motivation
Alarm triggers are currently routed two ways:
* **Real hardware:** the ESP32 radar node (`node_c3.py`) fires the spray immediately on radar trip, then calls `cap_listener.py` (`/trigger`, port 8091) to grab a camera frame and push it to `/api/evidence` with an `X-Trigger` header — purely for alarm logging, strictly *after* the spray.
* **Simulator only:** `node_sim.py` calls `gateway.py`'s `/motion` endpoint (port 8088), which runs `local_precheck()` → `resolve_motion()`, round-tripping Fastly Compute for classification *before* answering `{"spray": bool, ...}`. This is the only path today that gates the spray on anything.

The user wants a genuine pre-spray gate: reduce false alarms, cut WAN bandwidth on non-events, and add automated smart-disarm when a human is detected. That requires:
* Extending `local_precheck`/`resolve_motion` with two new checks (motion-score verification, human veto) and one new state bit (auto-disarm window).
* **Reworking `node_c3.py` to hold the spray and use the `/motion` round-trip that only the simulator uses today** — the single biggest and riskiest piece of this spec, since it touches deployed firmware on a live device rather than Pi/edge software.
* Since the radar node has no camera, the gateway must source the evidence image itself (from `camera_daemon`), not expect the node to supply one.

---

## 2. Requirements & Rules
The spray fires **only if** every check below passes, in this order, before the gate is ever energized:
1. **Radar Trigger:** Starts the decision sequence (RCWL-9196 radar interrupt on the ESP32-C3 node) — the spray no longer fires here; it only requests a decision.
2. **Video Motion Verification:** Gateway checks the local video feed for structural pixel change around the trip time, governed by a configurable **sensitivity lever**. *(New logic; camera daemon already computes the underlying score for the existing camera-motion-trigger feature — see 4B.)*
3. **Environmental Veto (Rain):** If rain is active and rain suppression is enabled, veto. *(The rain check itself already exists in `local_precheck`; this adds an enable/disable toggle around it — see 4A/4D.)*
4. **Machine Learning / Human Filter:** Fastly edge classifies the frame; if a human is detected, veto. *(Entirely new — no human class exists in `inference.rs` today; see 4E, open research item.)*
5. **Auto-Disarm Window:** If a human was detected, auto-disarm for a configurable **X minutes**; subsequent trips during that window veto without spending an edge round-trip.

---

## 3. Architecture & Data Flow

```mermaid
sequenceDiagram
    participant Node as ESP32 Node (node_c3.py)
    participant Gateway as Pi Gateway (gateway.py)
    participant CamD as Camera Daemon (camera_daemon.py)
    participant Edge as Fastly Compute (main.rs)

    Note over Node: Radar interrupt fires.<br/>Spray is HELD, not fired.
    Node->>Gateway: POST /motion (sensor readings, no image)
    Note over Gateway: local_precheck(): armed -> override_stop -><br/>maintenance -> irrigation -> rain (existing chain)<br/>+ auto_disarm_until check (new)
    alt Local veto (existing chain, or auto-disarm active)
        Gateway-->>Node: 200 OK {"spray": false, "reason": "<reason>"}
    else Local prechecks pass
        Gateway->>CamD: GET /motion_score?device=<did>
        CamD-->>Gateway: 200 OK {"score": 0.12, "ts": ...}
        alt score < motion_sensitivity, or CamD unreachable
            Gateway-->>Node: 200 OK {"spray": false, "reason": "video_sensitivity | camd_unreachable"}
        else Motion verified
            Gateway->>CamD: GET /snapshot?device=<did> (source the evidence image;<br/>the radar node itself has no camera)
            CamD-->>Gateway: 200 OK (JPEG bytes)
            Gateway->>Edge: POST /api/evidence (JPEG)
            Note over Edge: Tract ONNX classification +<br/>human filter (OPEN: model approach TBD, see 4E)
            alt Human detected
                Note over Edge: auto_disarm_until = now + human_auto_disarm_minutes
                Edge-->>Gateway: 200 OK {"action": "none", "reason": "human"}
                Gateway-->>Node: 200 OK {"spray": false, "reason": "human"}
            else Critter / all gates pass
                Edge-->>Gateway: 200 OK {"action": "mitigate"}
                Gateway-->>Node: 200 OK {"spray": true, "seconds": 3}
            end
        end
    end
    Note over Node: No ack within NET_TIMEOUT (3s, existing constant)<br/>-> FAIL CLOSED, no spray, log "no ack".
    Node->>Node: burst(seconds) only if spray:true
```

---

## 4. Components & Implementation Details

### A. Settings & State Storage (Fastly Edge & KV)
New user-configurable settings in the `garden_state` KV store (confirmed real namespace, e.g. `alarms.rs:8-9`, `archive.rs:178`):
* `g/<gid>/settings/motion_sensitivity` (float, 0.0–1.0, default `0.3`)
* `g/<gid>/settings/human_auto_disarm_minutes` (u32, default `10`)
* `g/<gid>/settings/rain_suppression_enabled` (bool, default `true`) — gates the **existing** rain check (`gateway.py`'s `rain_active()`), it does not add a new rain detector.
* `g/<gid>/state/auto_disarm_until` (u64 ms epoch, default `0`)

Returned in `StateResponse` from `GET /api/state`. New `POST /api/settings` for the admin dashboard to save them — confirmed this endpoint does not exist yet; it's net-new route wiring in `main.rs`.

### B. Camera Daemon Motion Score Exposure (`camera_daemon.py`)
Low-risk, scoped correctly — the underlying score is already computed for the shipped camera-motion-trigger feature:
1. Add a thread-safe module-level dict `_LATEST_MOTION_SCORES = {}` / `_LATEST_MOTION_SCORES_LOCK`.
2. In `_push_loop`, right after the existing `score = _motion_vs_bg(mt_bg.get(did), roi)` (`camera_daemon.py:825`), stash it:
   ```python
   with _LATEST_MOTION_SCORES_LOCK:
       _LATEST_MOTION_SCORES[did] = {"score": float(score), "ts": now}
   ```
3. Add a `/motion_score?device=<did>` route in `_Handler.do_GET` (`camera_daemon.py:868`, alongside the existing `/healthz`, `/snapshot`, `/stream`), returning `{"score": 0.084, "ts": 1782012034.12}`.

### C. Config Sync & State (`gateway.py`)
`GatewayState` (`gateway.py:200`) gains:
* `motion_sensitivity` (default `0.3`)
* `human_auto_disarm_minutes` (default `10`)
* `rain_suppression_enabled` (default `true`)
* `auto_disarm_until` (default `0`)

Synced during the existing background edge sync loop. If `motion_sensitivity` changes, write it into `pi-garden.json` via the existing `PiConfig.save_partial()` (`pi_config.py:218`) — `camera_daemon` already hot-reloads its capture/motion settings every push-loop tick, so no new reload plumbing is needed.

### D. Gateway Decision Core (`gateway.py`)
This composes into the **existing** `local_precheck()` / `resolve_motion()` / `handle_motion()` chain (`gateway.py:111-146, 433-477`) rather than adding parallel logic:

1. **Auto-Disarm Window:** add an `auto_disarm_active` input to `motion_inputs()`/`local_precheck()` (or check it immediately alongside `armed`) — `now_ms() < state.auto_disarm_until` vetoes with `"auto_disarm"`, ranked above rain but the exact priority (relative to override_stop/maintenance) is a small open call — recommend placing it right after `override_stop`, since it's a safety-driven withhold like maintenance/irrigation.
2. **Rain Suppression toggle:** `local_precheck` gates the existing `rain_active` argument by `rain_suppression_enabled` — if suppression is disabled, pass `rain_active=False` regardless of the real reading.
3. **Motion Verification (new step):** after `local_precheck` passes and before the edge round-trip, `handle_motion` queries `GET http://127.0.0.1:8090/motion_score?device={self.edge.device_id}` (1.0s timeout).
   * Request fails/times out → veto `"camd_unreachable"` (fail-closed, mirrors the existing `"no_image"` fail-closed branch at `gateway.py:456-457`).
   * `score < motion_sensitivity` → veto `"video_sensitivity"`.
4. **Evidence image sourcing (new, required — not optional):** `_extract_jpeg(body)` (`gateway.py:580`) only reads `jpeg_b64` from the POST body, which is what `node_sim.py` sends. **The real radar node has no camera and will never send one.** As written today, a real `/motion` call always falls into the existing `no_image` → fail-closed branch and can *never* spray via this path. `handle_motion` must fall back to `GET http://127.0.0.1:8090/snapshot?device={self.edge.device_id}` (confirmed real route, `camera_daemon.py:872-898`, returns raw JPEG or 404) whenever the POST body carries no embedded image, before calling `edge.post_evidence()`.
5. If everything passes, forward to `/api/evidence` as today, and apply `resolve_motion()` unchanged.

### E. Human-Veto & Auto-Disarm Logic (`main.rs` / `inference.rs`) — OPEN RESEARCH ITEM
`inference.rs` runs a real Tract/ONNX MobileNetV2 doing standard ImageNet-1k classification against a curated critter allowlist (`critter_label`, `inference.rs:103-132`) — **there is no human class today, and ImageNet-1k has no literal "person" category by design.** The specific class IDs in the first draft (537, 605, 612, 647, 834, 836) do not reliably correspond to human-associated classes and should not be implemented as-is.

Before building this section, pick one of:
* Vet the model's actual label file for plausible human-adjacent proxy classes (e.g. clothing/accessory classes) and validate empirically — likely low precision/recall, use with caution.
* Add a small dedicated person-detection model/head instead of repurposing the critter classifier.

Once a real human signal exists, the rest of the mechanism is straightforward and can be built as originally specified:
* `handle_evidence`: if classified as human, `action = "none"`, `reason = "human"`.
* Write `g/<gid>/state/auto_disarm_until = now_ms() + human_auto_disarm_minutes * 60_000` to KV.

**Sequencing recommendation:** don't let E block A–D and F. Ship those with a stubbed human check that's always `false` (never vetoes, never sets auto-disarm) so the settings/KV/auto-disarm plumbing can be built and tested end-to-end now; swap in a real detector once E's model question is resolved.

### F. Firmware: Real Node Round-Trip Gating (`node_c3.py`) — NEW, required for this spec to do anything on real hardware
Today's radar loop (`node_c3.py:225-234`) fires `burst(BURST_S)` immediately, then `trigger_capture()` (a fire-and-forget POST to `cap_listener.py`, unrelated to `gateway.py`'s `/motion`). To make the spray wait on the gate chain:
1. Replace the `burst(BURST_S); trigger_capture()` pair with a synchronous `http_post(PI_IP, GW_PORT, "/motion", <sensor readings JSON>)` — reusing the existing `http_post` helper and its existing `NET_TIMEOUT = 3` socket guard (`node_c3.py:38, 112-120`), so no new timeout plumbing is needed on the node side.
2. Parse the JSON response; call `burst(seconds)` only if `spray == true`.
3. On no-ack/timeout: fail closed — no burst, log `"no ack"` (matching the existing no-ack logging pattern already used for `send_heartbeat`/`trigger_capture`).
4. `idle(REFRACTORY_S * 1000)` should still apply after a **veto**, not just after a spray, so sustained conditions (e.g. rain, a lingering human) don't hammer the gateway with re-triggers every radar edge.
5. **Cleanup candidate, not in scope here:** once real hardware round-trips through `/motion`, `cap_listener.py`'s post-hoc `/trigger` → `/api/evidence` flow becomes redundant for the radar path (the gateway's own round-trip already produces a classified evidence record). Flag for later removal; don't fold that removal into this spec.

---

## 5. Prerequisites & Sequencing
1. Build and verify A–D entirely against `node_sim.py` first — it already speaks the real `/motion` contract, so this is the fast, low-risk iteration loop.
2. Land E's model research in parallel, off the critical path (see sequencing note in 4E).
3. Only port to real firmware (F) once A–D are verified against the simulator. This is the highest-risk step (physical device, no simulator equivalent for the fire-then-report → hold-and-wait behavior change) and should be tested standalone (e.g. bench test with Wi-Fi disabled, to confirm fail-closed-on-timeout) before field deployment.

---

## 6. Fail-Closed & Safety Paths
* **Camera Daemon Offline:** gateway can't reach `camera_daemon` for a motion score → veto `"camd_unreachable"`, no spray.
* **No evidence image available:** `/snapshot` 404s (no frame yet) → treat like `camd_unreachable`, no spray (do not silently skip classification).
* **Missing KV Store:** if the writable KV store is missing on the edge, degrade to safe defaults (not auto-disarmed, default sensitivity).
* **Node ↔ Gateway round-trip timeout/unreachable (new):** the node fails closed locally (no burst) on any non-ack within `NET_TIMEOUT`, independent of the gateway's own fail-closed logic — belt and suspenders across the network hop.
* **Known gap this spec closes:** until 4D.4 (evidence image sourcing) ships, a real node's `/motion` call always resolves `no_image` → fail-closed. That's a real hardware capability gap today, not a residual risk to accept.
