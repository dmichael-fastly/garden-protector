# Spec: Radar Gating with Camera-Motion Verification and Rain Suppression

## Status: APPROVED / IMPLEMENTATION PENDING

This specification establishes a robust, highly optimized rules-engine trigger flow for the garden protector system. It bridges the gap between the physical ESP32-C3 radar node, the indoor Raspberry Pi gateway, and the Fastly Compute edge classifier.

---

## 1. Problem & Objectives

1. **Wind/False Positive Suppression**: Doppler radar sensors trigger frequently due to wind-blown vegetation or environmental movement. 
2. **Rain Suppression**: To conserve water and prevent unnecessary operations, radar activity must be disabled entirely during active rain.
3. **Optional Video Verification**: If an RTSP camera is attached, the system should allow the user to toggle video motion verification. 
4. **Alarms for Verification Failures**: When motion verification is enabled and the radar trips but the camera detects *no* motion:
   * Do **not** spray.
   * Still record an alarm in the dashboard categorized as `"false positive (no motion detected)"` so the user can audit how many wind/false triggers were successfully suppressed.
5. **Configurable Spray Duration**: The spray burst duration must be user-configurable, defaulting to `5` seconds (instead of `3` seconds).

---

## 2. Architecture & Decision Flow

```mermaid
graph TD
    subgraph ESP32-C3 Node
        Radar[Radar Signal] --> RainCheck{Is Raining?}
        RainCheck -- Yes --> SkipRadar[Ignore Radar Trigger]
        RainCheck -- No --> QueryGateway[POST /motion to Gateway]
    end

    subgraph Pi Gateway
        QueryGateway --> Precheck{Local Prechecks?}
        Precheck -- Vetoed --> ReturnVeto[Return Spray: False]
        Precheck -- Clear --> CamAttached{Camera Attached?}
        
        CamAttached -- No --> SprayDirect[Record Alarm & Return Spray: True]
        CamAttached -- Yes --> VerifyToggle{Verification Active?}
        
        VerifyToggle -- No --> PostEdgeNormal[POST /api/evidence with normal Trigger]
        VerifyToggle -- Yes --> CheckMotion{Motion Score >= Sensitivity?}
        
        CheckMotion -- No --> PostEdgeFalse[POST /api/evidence with X-Trigger: false_positive_no_motion]
        CheckMotion -- Yes --> PostEdgeNormal
    end

    subgraph Fastly Compute Edge
        PostEdgeFalse --> RecordFalseAlarm[Bypass ML Inference -> Record Alarm as 'false positive (no motion)' -> Return Spray: False]
        PostEdgeNormal --> RunML[Run Preprocessing + ML Inference]
        RunML --> AnimalFound{Is Critter?}
        AnimalFound -- Yes --> RecordTrueAlarm[Record Alarm as Critter -> Return Spray: True]
        AnimalFound -- No --> RecordNothingAlarm[Record Alarm as False Alarm -> Return Spray: False]
    end

    RecordFalseAlarm --> ReturnVeto
    RecordTrueAlarm --> GatewaySpray[Return Spray: True]
    RecordNothingAlarm --> ReturnVeto
    GatewaySpray --> NodeSpray[Actuate Sprinkler for X Seconds]
```

---

## 3. Component Specifications

### A. ESP32-C3 MicroPython Firmware (`firmware/node_c3.py`)

1. **Local Rain State**:
   * Add a `local_rain_active` global boolean variable (default `False`).
   * Update `send_heartbeat()` and `query_motion()` to extract `rain_active` from the JSON response received from the gateway and update `local_rain_active`.

2. **Gated Radar Loop**:
   * If the radar pin goes high and `local_rain_active` is `True`, immediately ignore the trigger, log `"🌧️ Radar trigger ignored: actively raining"`, and resume scanning.
   * If `local_rain_active` is `False` and `armed` is `True`, proceed to a synchronous `query_motion()` POST to the gateway's `/motion` endpoint.
   * Wait up to 3 seconds for the reply.
   * If `spray: true` is returned, actuate the sprinkler for the returned `seconds` payload.
   * If `spray: false` or network timeout, fail closed (no spray).
   * Apply `idle(REFRACTORY_S * 1000)` on any trip check (regardless of whether we sprayed or vetoed) to avoid hammering the gateway.

### B. Pi Gateway (`hardware/gateway.py`)

1. **Operating Parameters Extension**:
   * Update `GatewayState.operating_params()` to include `"rain_active"`. This allows the node to discover rain suppression status automatically on every heartbeat and motion reply.
   * Update `DEFAULT_SPRAY_SECONDS = 5` (change from 3 to 5).
   * Add `motion_verification_enabled = True` parameter to `GatewayState`.

2. **Refactored `/motion` Decision Path**:
   * Perform local pre-checks (`local_precheck`). If vetoed, return immediately.
   * Query the `camera_daemon`'s `/motion_score` endpoint.
   * If the query throws an exception, treat the camera as **not attached**.
   * If **not attached**:
     * Spray for `spray_seconds`.
     * Return `{"spray": true, "seconds": spray_seconds}`.
   * If **attached**:
     * If `motion_verification_enabled` is `True`:
       * If `score < motion_sensitivity` (no motion):
         * Fetch snapshot from camera daemon.
         * POST to edge `/api/evidence` with `X-Trigger` set to `"false_positive_no_motion"`.
         * Return `{"spray": false, "reason": "video_sensitivity"}`.
       * If `score >= motion_sensitivity` (motion detected):
         * Fetch snapshot from camera daemon.
         * POST to edge `/api/evidence` with `X-Trigger` set to `"motion_verified"`.
         * Only spray if the edge replies with `action: "mitigate"`.

### C. Fastly Compute Backend (`backend/src/main.rs`)

1. **Bypassing Inference for False Positives**:
   * Check if `HEADER_TRIGGER` (`X-Trigger`) is `"false_positive_no_motion"`.
   * If so, bypass preprocessing and machine learning model running completely.
   * Explicitly set:
     * `species = "none"`
     * `confidence = 0.0`
     * `action = "none"`
     * `reason = Some("false positive (no motion detected)")`
   * Let the rest of `handle_evidence` run normally to write the image and record the alarm in the dashboard's `alarm_log` KV store. This ensures a clean, zero-ML-cost false-alarm record.

---

## 4. Verification & Testing Strategy

1. **Unit Verification**:
   * Run the test suite via `make ci` to ensure existing properties stay green.
   * Add test cases in `tests/test_gateway.py` verifying `rain_active` is returned in operating params and the new camera-attachment state decisions.
2. **Interactive Simulation**:
   * Use `node_sim.py` to run simulated trips with scenes `"raccoon"` (triggers motion + animal) and `"empty"` (triggers false positive with low/no motion) to verify the edge logs and alarms.
3. **On-Device Flashing**:
   * Flash the ESP32-C3 node using `scripts/flash_c3.py`.
   * Walk into the field of view to verify the camera detects motion, uploads the frame, and vetoes spraying because of human classification.
   * Toss an object or hide from view during radar trips to verify wind/no-motion suppressions are successfully recorded as false alarms without spraying.
