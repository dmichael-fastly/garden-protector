# Radar Gating with Video Verification Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement rain-based radar suppression on the ESP32-C3 node and camera-motion gating on the Pi gateway with ML-bypassed false-positive logging on the edge.

**Architecture:** 
1. The physical node tracks `local_rain_active` from heartbeat/motion responses, ignoring radar trips during rain.
2. The Pi gateway checks camera presence. If a camera is absent, it sprays instantly. If a camera is present and verification is enabled, it checks the motion score.
3. If camera motion score is below the threshold, it sends a zero-cost, ML-bypassed POST to the edge with `X-Trigger: false_positive_no_motion`, saving the image and logging a false-positive alarm without firing the model.

**Tech Stack:** Rust (Fastly Compute), Python (Pi Gateway & Unit Tests), MicroPython (ESP32-C3 Node).

## Global Constraints
* Fail-closed is sacred (errors, exceptions, and timeouts must resolve to no spray).
* MicroPython http_post uses a 3-second socket timeout guard to prevent locking up the firmware.
* Telemetry writes are best-effort, off the latency-critical safety path.

---

### Task 1: Fastly Compute Edge Upgrades

**Files:**
* Modify: `backend/src/main.rs:1604-1800`

**Interfaces:**
* Consumes: `HEADER_TRIGGER` header from POST to `/api/evidence`.
* Produces: Bypassed ML path returning `{"action": "none", "species": "none", "confidence": 0.0, "reason": "false_positive_no_motion"}`.

- [ ] **Step 1: Locate `handle_evidence` in `backend/src/main.rs`**
  Find lines 1604-1730 where `trigger_marker` and preprocessing/inference are defined.

- [ ] **Step 2: Implement ML bypass in `handle_evidence`**
  Modify lines 1718-1750 to inject a check for the `"false_positive_no_motion"` trigger. Replace:
  ```rust
  // Preprocess the JPEG image
  let input_tensor = match preprocess_image(image_bytes) {
  ```
  with:
  ```rust
  let is_false_positive_no_motion = trigger_marker.as_deref() == Some("false_positive_no_motion");

  let (species, confidence, action, reason) = if is_false_positive_no_motion {
      log_evt(
          trace_id,
          "evidence",
          "bypass_ml",
          "ok",
          "false_positive_no_motion -> bypass preprocessing and inference",
      );
      (
          "none".to_string(),
          0.0_f32,
          "none".to_string(),
          Some("false positive (no motion detected)".to_string()),
      )
  } else {
      // Preprocess the JPEG image
      let input_tensor = match preprocess_image(image_bytes) {
          Ok(t) => t,
          Err(e) => {
              log_evt(
                  trace_id,
                  "evidence",
                  "preprocess",
                  "error",
                  &format!("{} -> 422", e),
              );
              return Ok(Response::from_status(StatusCode::UNPROCESSABLE_ENTITY)
                  .with_body(format!("Image preprocessing failed: {}", e)));
          }
      };
      log_evt(
          trace_id,
          "evidence",
          "preprocess",
          "ok",
          "tensor [1,3,224,224]",
      );

      // Require a loaded model
      let model = match *MODEL {
          Some(ref m) => m,
          None => {
              eprintln!("[BACKEND ERROR] Inference model not loaded; returning 503.");
              log_evt(
                  trace_id,
                  "infer",
                  "model",
                  "error",
                  "model not loaded -> 503 (fail-closed)",
              );
              return Ok(Response::from_status(StatusCode::SERVICE_UNAVAILABLE)
                  .with_body("Inference model not loaded"));
          }
      };

      let infer_start = SystemTime::now();
      let results = match model.run(tvec!(input_tensor.into())) {
          Ok(r) => r,
          Err(e) => {
              eprintln!("[BACKEND ERROR] Inference failed: {}", e);
              log_evt(trace_id, "infer", "run", "error", &format!("{} -> 500", e));
              return Ok(Response::from_status(StatusCode::INTERNAL_SERVER_ERROR)
                  .with_body("Inference failed"));
          }
      };
      let infer_ms = infer_start
          .elapsed()
          .map(|d| d.as_secs_f64() * 1000.0)
          .unwrap_or(0.0);

      // Convert raw logits -> softmax probability -> critter-gated action.
      let logits_view = results[0].to_plain_array_view::<f32>()?;
      let logits: Vec<f32> = logits_view.iter().copied().collect();
      let (species, confidence, action) = classify_logits(&logits);
      log_evt(
          trace_id,
          "infer",
          "classify",
          "ok",
          &format!(
              "species={} confidence={:.4} action={} infer_ms={:.2}",
              species, confidence, action, infer_ms
          ),
      );

      // Rain veto
      let telemetry = read_latest_telemetry(gid, did);
      let (action, reason) = if rain_should_suppress(action, &telemetry, now_ms()) {
          log_evt(
              trace_id,
              "evidence",
              "rain_veto",
              "ok",
              "raining (fresh telemetry) -> suppress mitigate, action=none",
          );
          ("none", Some("rain".to_string()))
      } else {
          (action, None)
      };

      (species, confidence, action.to_string(), reason)
  };
  ```

- [ ] **Step 3: Build the edge application to ensure it compiles**
  Run: `cargo build --manifest-path backend/Cargo.toml --target wasm32-wasip1 --release`
  Expected: Successful compilation without warnings.

- [ ] **Step 4: Commit edge changes**
  ```bash
  git add backend/src/main.rs
  git commit -m "feat(edge): bypass ML inference for camera false-positives"
  ```

---

### Task 2: Raspberry Pi Gateway decision logic upgrades

**Files:**
* Modify: `hardware/gateway.py:75-85`, `hardware/gateway.py:223-350`, `hardware/gateway.py:570-662`

**Interfaces:**
* Consumes: Radar trip signal at `/motion`, `rain_active` state.
* Produces: JSON response to node with `"rain_active"`, `"spray"`, `"seconds"`.

- [ ] **Step 1: Expose `rain_active` in `operating_params` and update default burst**
  Open `hardware/gateway.py`.
  Modify default spray seconds (lines 78-85):
  ```python
  DEFAULT_SPRAY_SECONDS = 5
  ```
  Modify `operating_params()` inside `GatewayState` (lines 317-326) to include `rain_active`:
  ```python
  def operating_params(self):
      with self._lock:
          now = now_ms()
          return {
              "interval_s": self.interval_s,
              "armed": self.armed and not self.override_stop,
              "maintenance": self.maintenance,
              "rain_active": rain_active(self.latest_telemetry, now) if self.rain_suppression_enabled else False,
          }
  ```

- [ ] **Step 2: Add `motion_verification_enabled` config**
  Modify `GatewayState.__init__` to add:
  ```python
  self.motion_verification_enabled = True
  ```
  And read it inside `motion_inputs()`:
  ```python
  "motion_verification_enabled": self.motion_verification_enabled,
  ```

- [ ] **Step 3: Update `Gateway.handle_motion` gating chain**
  Modify lines 570-662 of `hardware/gateway.py` to check camera connection and implement the new gating rules. Replace the camera daemon lookup inside `handle_motion` with:
  ```python
          camera_attached = True
          score = 0.0
          if precheck is None:
              try:
                  score_resp = self.camd.motion_score(self.edge.device_id)
                  score = score_resp.get("score", 0.0)
              except Exception as e:
                  print(f"[gateway] /motion_score query failed: {e} -> camera not attached", flush=True)
                  camera_attached = False

          motion_veto_reason = None
          edge_ok, edge_action, edge_reason = True, "none", None

          if precheck is None:
              if not camera_attached:
                  # No camera attached: spray instantly! (fail-safe radar-only trigger)
                  edge_action = "mitigate"
                  edge_reason = "radar_only"
              else:
                  # Camera is attached
                  if inputs.get("motion_verification_enabled", True):
                      if not isinstance(score, (int, float)) or score < inputs["motion_sensitivity"]:
                          motion_veto_reason = "video_sensitivity"

                  if motion_veto_reason is not None:
                      # No motion detected: record false positive alarm (Step 3a)
                      jpeg = None
                      try:
                          jpeg = self.camd.snapshot(self.edge.device_id)
                      except Exception as e:
                          print(f"[gateway] /snapshot fetch failed during false positive: {e}", flush=True)
                      
                      if jpeg is not None:
                          try:
                              # Send to edge with false_positive_no_motion trigger
                              self.edge.post_evidence(jpeg, trace_id, headers={"X-Trigger": "false_positive_no_motion"})
                          except Exception as e:
                              print(f"[gateway] /motion false positive edge log failed: {e}", flush=True)
                  else:
                      # Motion detected or verification disabled: run classification/spray (Step 3b)
                      jpeg = None
                      try:
                          jpeg = self.camd.snapshot(self.edge.device_id)
                      except Exception as e:
                          print(f"[gateway] /snapshot fetch failed: {e}", flush=True)
                      
                      if jpeg is None:
                          edge_ok, edge_reason = False, "no_image"
                      else:
                          try:
                              # Normal motion verified or radar direct trigger
                              verdict = self.edge.post_evidence(jpeg, trace_id, headers={"X-Trigger": "motion_verified"})
                              edge_action = verdict.get("action", "none")
                              edge_reason = verdict.get("reason")
                          except Exception as e:
                              edge_ok = False
                              print(f"[gateway] /motion edge call failed: {e} -> fail-closed", flush=True)
  ```

- [ ] **Step 4: Check Python tests pass**
  Run: `pytest tests/test_gateway.py -v`
  Expected: Passes (we will write specific new test cases in Task 4).

- [ ] **Step 5: Commit gateway changes**
  ```bash
  git add hardware/gateway.py
  git commit -m "feat(gateway): add dynamic camera discovery, optional verification, and rain propagation"
  ```

---

### Task 3: ESP32-C3 Firmware upgrades

**Files:**
* Modify: `firmware/node_c3.py:12-25`, `firmware/node_c3.py:219-237`

**Interfaces:**
* Consumes: Gateway responses from `/heartbeat` and `/motion`.
* Produces: Gated radar actuation logic.

- [ ] **Step 1: Declare local global rain active state**
  Open `firmware/node_c3.py`. Under imports/global declarations:
  ```python
  local_rain_active = False
  ```

- [ ] **Step 2: Parse `rain_active` in responses**
  Add a helper to parse JSON bodies and update `local_rain_active`:
  ```python
  def update_rain_state(res_bytes):
      global local_rain_active
      if not res_bytes:
          return
      try:
          parts = res_bytes.decode().split("\r\n\r\n", 1)
          if len(parts) == 2:
              data = json.loads(parts[1])
              local_rain_active = data.get("rain_active", False)
      except Exception as e:
          pass
  ```
  Update `send_heartbeat()` to parse the reply:
  ```python
  res = http_post(PI_IP, GW_PORT, "/heartbeat", body)
  update_rain_state(res)
  ```

- [ ] **Step 3: Implement synchronous `/motion` querying**
  Add `query_motion()` function to `firmware/node_c3.py`:
  ```python
  def query_motion():
      body = json.dumps({
          "bed": 1,
          "ts_ms": int(time.time()) * 1000,
          "telemetry": {
              "rssi": wlan.status("rssi") if wlan.isconnected() else 0,
          }
      })
      res = http_post(PI_IP, GW_PORT, "/motion", body)
      if res:
          try:
              parts = res.decode().split("\r\n\r\n", 1)
              if len(parts) == 2:
                  data = json.loads(parts[1])
                  # Sync rain state from motion too
                  global local_rain_active
                  local_rain_active = data.get("rain_active", False)
                  return data
          except Exception as e:
              log("⚠️", "failed to parse motion response: %s" % e)
      return None
  ```

- [ ] **Step 4: Replace radar trip loop with gating logic**
  Replace lines 225-237 with:
  ```python
          level = radar.value()
          if level and not last:  # rising edge = a new motion trip
              trips += 1
              if armed:
                  if local_rain_active:
                      log("🌧️", "RADAR TRIP #%d ignored: actively raining" % trips)
                      idle(REFRACTORY_S * 1000)
                      last = radar.value()
                      continue

                  log("🚨", "RADAR TRIP #%d -> checking with gateway" % trips)
                  reply = query_motion()
                  if reply and reply.get("spray") is True:
                      sec = reply.get("seconds", BURST_S)
                      burst(sec)
                  else:
                      reason = reply.get("reason", "no ack") if reply else "timeout"
                      log("🛡️", "withheld by gateway: %s" % reason)
                  
                  # Stay blind after any check (spray OR veto)
                  idle(REFRACTORY_S * 1000)
                  last = radar.value()
                  continue
              log("💤", "RADAR TRIP #%d -> disarmed, held" % trips)
          last = level
          time.sleep_ms(20)
  ```

- [ ] **Step 5: Commit firmware changes**
  ```bash
  git add firmware/node_c3.py
  git commit -m "feat(firmware): add rain-active suppression and synchronous gateway motion checks"
  ```

---

### Task 4: Unit Testing & Verification

**Files:**
* Create/Modify: `tests/test_gateway.py`

- [ ] **Step 1: Add Gateway decision test cases**
  Open `tests/test_gateway.py`. Add tests verifying the camera attachment and verification toggle behaviors.
  ```python
  def test_gateway_motion_no_camera_sprays():
      # Prove that if the camera query fails, the gateway sprays instantly (fail-safe)
      pass # We will write the exact assertions in code
  ```

- [ ] **Step 2: Run verification suite**
  Run: `make ci`
  Expected: Zero failures.

---

## Execution Choice

Please choose how you'd like to proceed with executing this plan:

1. **Subagent-Driven (Recommended)** - I will spawn a specialized subagent for each task, review their diffs between tasks, and run the test suite to guarantee correctness.
2. **Inline Execution** - I will perform the changes in this session, checking in with you via progress updates.
