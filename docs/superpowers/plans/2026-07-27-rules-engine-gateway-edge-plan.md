# Gateway-Edge Hybrid Rules Engine (Sections A-D) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Wire the rules-engine settings (motion sensitivity, rain suppression toggle, human auto-disarm window) end-to-end through the Fastly edge KV store and the Pi gateway's existing fail-closed decision core, and make the gateway source its own evidence image so the chain works for a camera-less radar node — all verifiable against `node_sim.py`, with zero changes to real firmware or human classification.

**Architecture:** Extends the *existing* `local_precheck()`/`resolve_motion()` pure decision core in `hardware/gateway.py` (do not replace it) with two new gates — an auto-disarm window check and a camera-daemon motion-score veto — plus a rain-suppression on/off toggle around the existing rain check. The edge (`backend/src/main.rs`/`routes.rs`) gains a new `garden_state` settings namespace, read via `GET /api/state` and written via a new admin-gated `POST /api/settings`. `camera_daemon.py` gains one new read-only route (`/motion_score`) exposing a score it already computes.

**Tech Stack:** Rust (Fastly Compute, `fastly-sys` KV/Config Store, serde), Python 3 (stdlib `http.server`, `requests`, `pytest`), no new dependencies.

## Global Constraints

- Rust changes must compile both natively (`cd backend && cargo test`) and under `wasm32-wasip1` (`make build-check`) — don't introduce anything outside existing `fastly::kv_store::KVStore` / `ConfigStore` usage.
- `fastly::kv_store::KVStore` is a host-ABI type with no mock/fake in this codebase — nothing that calls `KVStore::open` is unit-tested directly. Every new decision/validation rule must be factored into a **pure function** taking already-fetched plain values (mirror `parse_flag`, `apply_control`), and that pure function is what gets a test.
- Settings defaults, exactly as approved in the design spec (`docs/superpowers/specs/2026-07-27-rules-engine-trigger-design.md`): `motion_sensitivity` = `0.3` (valid range `0.0..=1.0`), `human_auto_disarm_minutes` = `10`, `rain_suppression_enabled` = `true`, `auto_disarm_until` = `0`.
- `POST /api/settings` is **admin-only** (a valid `X-Garden-Auth` token) — mirror `alarm_is_admin` + `handle_alarm_delete`'s 401 pattern (`backend/src/routes.rs:1173-1175, 1326-1339`), NOT `handle_control`'s 403 device-token pattern.
- All new Python I/O (the gateway's calls to `camera_daemon`) must be fail-closed on any exception, mirroring `EdgeClient`'s idiom in `hardware/gateway.py`: a client class raises, the caller in `handle_motion` catches and withholds the spray.
- `hardware/gateway.py`'s `local_precheck()` and `resolve_motion()` are hot, exhaustively-tested pure functions with **positional** test call sites today (`tests/test_gateway.py`). Any signature change must update every existing call site in the SAME task — never leave a stale positional call for a later task to discover as a failure.
- **Out of scope, do not touch:** `backend/src/inference.rs`, any human-classification logic, any WRITE path for `auto_disarm_until` (that's Section E, an open research item per the approved spec — reading a KV key that nothing yet writes is fine and expected). Also out of scope: `firmware/node_c3.py` (Section F — a separate follow-up plan once this one is verified against `node_sim.py`, per the spec's own sequencing).
- After every Rust task: `cd backend && PATH="$HOME/.cargo/bin:$PATH" cargo test`. After every Python task: `python3 -m pytest -q` (repo root). After the final task: `make ci`.

---

### Task 1: Rust — expose rules-engine settings on `GET /api/state`

**Files:**
- Modify: `backend/src/main.rs:107-123` (`StateResponse` struct)
- Modify: `backend/src/main.rs` (new functions inserted immediately after `write_flags`, which ends at line 858)
- Modify: `backend/src/main.rs:1070-1101` (`build_state`)
- Modify: `backend/src/main.rs:2260+` (`#[cfg(test)] mod tests`)

**Interfaces:**
- Consumes: `key(gid, name) -> String` (contract_gen, already imported bare in main.rs), `parse_flag(Option<String>, bool) -> bool` (`main.rs:656`), `KVStore::open`, `const STATE_STORE`.
- Produces: `fn parse_settings_kv(motion_sensitivity: Option<String>, human_auto_disarm_minutes: Option<String>, rain_suppression_enabled: Option<String>, auto_disarm_until: Option<String>) -> (f32, u32, bool, u64)` and `fn read_settings(gid: &str) -> (f32, u32, bool, u64)` — both consumed by Task 2's `handle_settings` (via `read_settings`, to echo back current values) and by `build_state`.

- [ ] **Step 1: Write the failing pure-function tests**

Add to the `#[cfg(test)] mod tests` block at the end of `backend/src/main.rs`:

```rust
#[test]
fn test_parse_settings_kv_defaults_when_absent() {
    assert_eq!(parse_settings_kv(None, None, None, None), (0.3, 10, true, 0));
}

#[test]
fn test_parse_settings_kv_parses_valid_values() {
    assert_eq!(
        parse_settings_kv(
            Some("0.6".to_string()),
            Some("15".to_string()),
            Some("false".to_string()),
            Some("123456".to_string()),
        ),
        (0.6, 15, false, 123456)
    );
}

#[test]
fn test_parse_settings_kv_out_of_range_sensitivity_falls_back_to_default() {
    let (sensitivity, _, _, _) = parse_settings_kv(Some("1.5".to_string()), None, None, None);
    assert_eq!(sensitivity, 0.3);
    let (sensitivity, _, _, _) = parse_settings_kv(Some("-0.2".to_string()), None, None, None);
    assert_eq!(sensitivity, 0.3);
}

#[test]
fn test_parse_settings_kv_garbage_strings_fall_back_to_defaults() {
    assert_eq!(
        parse_settings_kv(
            Some("not-a-float".to_string()),
            Some("not-a-u32".to_string()),
            Some("maybe".to_string()),
            Some("nope".to_string()),
        ),
        (0.3, 10, true, 0)
    );
}
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd backend && PATH="$HOME/.cargo/bin:$PATH" cargo test parse_settings_kv`
Expected: FAIL to compile — `parse_settings_kv` not defined.

- [ ] **Step 3: Implement `parse_settings_kv` and `read_settings`**

Insert immediately after `write_flags` (which ends at `backend/src/main.rs:858`):

```rust
/// Pure parsing for the rules-engine settings — each arg is the raw KV lookup
/// result (`Option<String>`), already fetched by the caller. Unreadable/absent
/// values fall back to the spec's defaults. Testable without a KVStore.
fn parse_settings_kv(
    motion_sensitivity: Option<String>,
    human_auto_disarm_minutes: Option<String>,
    rain_suppression_enabled: Option<String>,
    auto_disarm_until: Option<String>,
) -> (f32, u32, bool, u64) {
    let motion_sensitivity = motion_sensitivity
        .and_then(|s| s.parse::<f32>().ok())
        .filter(|v| (0.0..=1.0).contains(v))
        .unwrap_or(0.3);
    let human_auto_disarm_minutes = human_auto_disarm_minutes
        .and_then(|s| s.parse::<u32>().ok())
        .unwrap_or(10);
    let rain_suppression_enabled = parse_flag(rain_suppression_enabled, true);
    let auto_disarm_until = auto_disarm_until
        .and_then(|s| s.parse::<u64>().ok())
        .unwrap_or(0);
    (
        motion_sensitivity,
        human_auto_disarm_minutes,
        rain_suppression_enabled,
        auto_disarm_until,
    )
}

/// Reads the rules-engine settings for garden `gid` from `garden_state`, defaulting
/// to the spec's safe values when the store or any individual key is missing.
fn read_settings(gid: &str) -> (f32, u32, bool, u64) {
    match KVStore::open(STATE_STORE) {
        Ok(Some(store)) => parse_settings_kv(
            store.lookup_str(&key(gid, "settings/motion_sensitivity")).ok().flatten(),
            store.lookup_str(&key(gid, "settings/human_auto_disarm_minutes")).ok().flatten(),
            store.lookup_str(&key(gid, "settings/rain_suppression_enabled")).ok().flatten(),
            store.lookup_str(&key(gid, "state/auto_disarm_until")).ok().flatten(),
        ),
        _ => parse_settings_kv(None, None, None, None),
    }
}
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && PATH="$HOME/.cargo/bin:$PATH" cargo test parse_settings_kv`
Expected: 4 passed.

- [ ] **Step 5: Add the fields to `StateResponse` and populate them in `build_state`**

In `backend/src/main.rs:107-123`, add 4 fields to the struct:

```rust
#[derive(Serialize)]
struct StateResponse {
    mode: &'static str,
    armed: bool,
    override_stop: bool,
    continue_mitigation: bool,
    latest_event: serde_json::Value,
    node: NodeStatus,
    last_alarm_ts: u64,
    /// Rules-engine tuning knobs (Gateway-Edge Hybrid Rules Engine, Sections A/D).
    motion_sensitivity: f32,
    human_auto_disarm_minutes: u32,
    rain_suppression_enabled: bool,
    /// 0 unless something has written it (nothing does yet — Section E, human
    /// detection, is an open research item; this field is read-ready ahead of it).
    auto_disarm_until: u64,
}
```

In `build_state` (`backend/src/main.rs:1070-1101`), add the read + field population:

```rust
fn build_state(gid: &str) -> StateResponse {
    let cfg = config_flags();
    let (armed, override_stop, latest_event, telemetry, last_alarm_ts) = match KVStore::open(STATE_STORE) {
        Ok(Some(store)) => {
            let (a, o) = flags_from(&store, cfg, gid);
            let (ev, tel) = garden_summary(&store, gid);
            let last_ts = store
                .lookup_str(&key(gid, "last_alarm_ts"))
                .ok()
                .flatten()
                .and_then(|s| s.parse::<u64>().ok())
                .unwrap_or(0);
            (a, o, ev, tel, last_ts)
        }
        _ => (
            cfg.0,
            cfg.1,
            serde_json::Value::Null,
            serde_json::Value::Null,
            0,
        ),
    };
    let (motion_sensitivity, human_auto_disarm_minutes, rain_suppression_enabled, auto_disarm_until) =
        read_settings(gid);
    StateResponse {
        mode: derive_mode(armed, override_stop).as_str(),
        armed,
        override_stop,
        continue_mitigation: continue_mitigation(armed, override_stop),
        latest_event,
        node: build_node_status(telemetry, now_ms()),
        last_alarm_ts,
        motion_sensitivity,
        human_auto_disarm_minutes,
        rain_suppression_enabled,
        auto_disarm_until,
    }
}
```

- [ ] **Step 6: Run the full Rust suite**

Run: `cd backend && PATH="$HOME/.cargo/bin:$PATH" cargo test`
Expected: all pass (existing `StateResponse`/`build_state` call sites are unaffected — every new field has a value supplied, no other code constructs `StateResponse` directly).

- [ ] **Step 7: Commit**

```bash
git add backend/src/main.rs
git commit -m "feat(edge): expose rules-engine settings on GET /api/state"
```

---

### Task 2: Rust — `POST /api/settings` (admin-gated write)

**Files:**
- Modify: `backend/src/main.rs` (new `SettingsRequest` struct + `validate_settings_body` + `write_settings`, inserted right after Task 1's `read_settings`; new tests in `mod tests`; one new line in the route dispatch table around `main.rs:1444`)
- Modify: `backend/src/routes.rs` (new `pub fn handle_settings`, and 3 new names added to the existing `use crate::{...}` import block at `routes.rs:15-22`)

**Interfaces:**
- Consumes: `read_settings(gid)` (Task 1), `alarm_is_admin(&req, gid) -> bool` (`routes.rs:1173-1175`), `GARDEN_AUTH_HEADER`, `browser_garden_id() -> String`, `resolve_safety_id(&str, &str, &str, &str) -> &str`, `log_evt(...)`, `KVStore`, `key`, `STATE_STORE` (all already imported in routes.rs per its existing `use` block).
- Produces: `fn validate_settings_body(v: &SettingsRequest) -> bool`, `fn write_settings(gid: &str, motion_sensitivity: f32, human_auto_disarm_minutes: u32, rain_suppression_enabled: bool) -> Result<(), Error>`, `pub fn handle_settings(req: Request, trace_id: &str) -> Result<Response, Error>` registered at `POST /api/settings`.

- [ ] **Step 1: Write the failing pure-function tests**

Add to `mod tests` in `backend/src/main.rs`:

```rust
#[test]
fn test_validate_settings_body_accepts_boundary_values() {
    assert!(validate_settings_body(&SettingsRequest {
        motion_sensitivity: 0.0, human_auto_disarm_minutes: 10, rain_suppression_enabled: true,
    }));
    assert!(validate_settings_body(&SettingsRequest {
        motion_sensitivity: 1.0, human_auto_disarm_minutes: 10, rain_suppression_enabled: true,
    }));
}

#[test]
fn test_validate_settings_body_rejects_out_of_range_sensitivity() {
    assert!(!validate_settings_body(&SettingsRequest {
        motion_sensitivity: 1.1, human_auto_disarm_minutes: 10, rain_suppression_enabled: true,
    }));
    assert!(!validate_settings_body(&SettingsRequest {
        motion_sensitivity: -0.1, human_auto_disarm_minutes: 10, rain_suppression_enabled: true,
    }));
}
```

- [ ] **Step 2: Run to verify failure**

Run: `cd backend && PATH="$HOME/.cargo/bin:$PATH" cargo test validate_settings_body`
Expected: FAIL to compile — `SettingsRequest`/`validate_settings_body` not defined.

- [ ] **Step 3: Implement `SettingsRequest`, `validate_settings_body`, `write_settings`**

Insert right after Task 1's `read_settings` in `backend/src/main.rs`:

```rust
/// `POST /api/settings` body.
#[derive(Deserialize)]
struct SettingsRequest {
    motion_sensitivity: f32,
    human_auto_disarm_minutes: u32,
    rain_suppression_enabled: bool,
}

/// `motion_sensitivity` must be a valid fraction (spec: 0.0-1.0). No bounds are
/// enforced on `human_auto_disarm_minutes`/`rain_suppression_enabled` — any
/// value that parses to the right type is acceptable.
fn validate_settings_body(v: &SettingsRequest) -> bool {
    (0.0..=1.0).contains(&v.motion_sensitivity)
}

/// Persists the 3 admin-configurable settings for garden `gid`. `auto_disarm_until`
/// is edge-internal state (set only by the human-detection path, Section E), not
/// admin-writable, so it has no write path here.
fn write_settings(
    gid: &str,
    motion_sensitivity: f32,
    human_auto_disarm_minutes: u32,
    rain_suppression_enabled: bool,
) -> Result<(), Error> {
    let mut store = KVStore::open(STATE_STORE)?
        .ok_or_else(|| Error::msg("KV Store 'garden_state' not found"))?;
    store.insert(
        &key(gid, "settings/motion_sensitivity"),
        &motion_sensitivity.to_string(),
    )?;
    store.insert(
        &key(gid, "settings/human_auto_disarm_minutes"),
        &human_auto_disarm_minutes.to_string(),
    )?;
    store.insert(
        &key(gid, "settings/rain_suppression_enabled"),
        if rain_suppression_enabled { "true" } else { "false" },
    )?;
    Ok(())
}
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd backend && PATH="$HOME/.cargo/bin:$PATH" cargo test validate_settings_body`
Expected: 2 passed.

- [ ] **Step 5: Add `handle_settings` to `routes.rs`**

In `backend/src/routes.rs`, extend the existing `use crate::{...}` block (`routes.rs:15-22`) to also import `SettingsRequest, validate_settings_body, write_settings` from the crate root (alongside the existing `build_state`, `browser_garden_id`, etc.).

Add near the other alarms admin-CRUD handlers (after `handle_alarm_delete`, `routes.rs:1326-1382`):

```rust
/// `POST /api/settings` — save the rules-engine tuning knobs (motion sensitivity,
/// human auto-disarm window, rain suppression toggle). ADMIN-ONLY (valid
/// `X-Garden-Auth` token), same gate as the alarms admin CRUD (`alarm_is_admin`).
/// Body: `{"motion_sensitivity":0.3,"human_auto_disarm_minutes":10,"rain_suppression_enabled":true}`.
/// Returns the saved values echoed back, or 400/401/503 on failure.
pub fn handle_settings(mut req: Request, trace_id: &str) -> Result<Response, Error> {
    let gid_owned = browser_garden_id();
    let gid = resolve_safety_id(&gid_owned, trace_id, "settings", "garden_id");
    if !alarm_is_admin(&req, gid) {
        log_evt(
            trace_id,
            "settings",
            "auth",
            "warn",
            &format!("garden={} unauthorized -> 401", gid),
        );
        return Ok(Response::from_status(StatusCode::UNAUTHORIZED)
            .with_body("Unauthorized: saving settings requires a valid X-Garden-Auth token"));
    }
    let body = req.take_body().into_bytes();
    let settings_req: SettingsRequest = match serde_json::from_slice(&body) {
        Ok(s) => s,
        Err(_) => {
            return Ok(Response::from_status(StatusCode::BAD_REQUEST).with_body(
                "Expected JSON {\"motion_sensitivity\":0.0-1.0,\"human_auto_disarm_minutes\":<u32>,\"rain_suppression_enabled\":<bool>}",
            ));
        }
    };
    if !validate_settings_body(&settings_req) {
        return Ok(Response::from_status(StatusCode::BAD_REQUEST)
            .with_body("motion_sensitivity must be between 0.0 and 1.0"));
    }
    if write_settings(
        gid,
        settings_req.motion_sensitivity,
        settings_req.human_auto_disarm_minutes,
        settings_req.rain_suppression_enabled,
    )
    .is_err()
    {
        return Ok(Response::from_status(StatusCode::SERVICE_UNAVAILABLE)
            .with_body("State store unavailable; settings not persisted"));
    }
    log_evt(
        trace_id,
        "settings",
        "write",
        "ok",
        &format!(
            "garden={} motion_sensitivity={} human_auto_disarm_minutes={} rain_suppression_enabled={}",
            gid, settings_req.motion_sensitivity, settings_req.human_auto_disarm_minutes,
            settings_req.rain_suppression_enabled
        ),
    );
    Ok(Response::from_status(StatusCode::OK).with_body_json(&serde_json::json!({
        "ok": true,
        "motion_sensitivity": settings_req.motion_sensitivity,
        "human_auto_disarm_minutes": settings_req.human_auto_disarm_minutes,
        "rain_suppression_enabled": settings_req.rain_suppression_enabled,
    }))?)
}
```

- [ ] **Step 6: Register the route**

In `backend/src/main.rs`'s dispatch table, next to `(&Method::POST, "/api/control") => handle_control(req, &trace_id),` (around line 1444), add:

```rust
(&Method::POST, "/api/settings") => routes::handle_settings(req, &trace_id),
```

- [ ] **Step 7: Run the full Rust suite and the wasm build check**

Run: `cd backend && PATH="$HOME/.cargo/bin:$PATH" cargo test`
Expected: all pass.
Run: `make build-check`
Expected: wasm artifact compiles (this is the only way to catch a wasm-only break in `routes.rs`/`main.rs` — `cargo test` alone does not).

Note: `handle_settings`/`write_settings` call live `KVStore::open` and so cannot be unit-tested directly (see Global Constraints) — their correctness beyond `validate_settings_body`'s pure logic is confirmed by the wasm build check here and by a live `curl` smoke test against `make serve` (Viceroy) as a manual follow-up, not a scripted test.

- [ ] **Step 8: Commit**

```bash
git add backend/src/main.rs backend/src/routes.rs
git commit -m "feat(edge): add admin-gated POST /api/settings"
```

---

### Task 3: Python — `camera_daemon.py` `/motion_score` route

**Files:**
- Modify: `hardware/camera_daemon.py` (`serve()` at line 941, `_push_loop` signature at line 652 and its score computation at line 825, `run()` at lines 995/1020/1028, `_Handler.do_GET` at line 868)
- Modify: `tests/test_camera_daemon.py` (new imports + 2 new tests)

**Interfaces:**
- Consumes: nothing new — the score is already computed by the existing `_motion_vs_bg` call.
- Produces: `serve(listen, buffers, stop_evt, *, stream_fps=10, controls=None, motion_scores=None)` gains a `motion_scores` kwarg, attached as `httpd.motion_scores`. `_push_loop(...)` gains `motion_scores=None, motion_scores_lock=None` kwargs. New route `GET /motion_score?device=<did>` returns `{"score": <float>, "ts": <float>}` or 404. This is what Task 5's `CamDaemonClient.motion_score(device_id)` will call over HTTP.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_camera_daemon.py` (add `import json`, `import urllib.error`, `import urllib.request` to its import block at the top, alongside the existing `os`/`threading`/`pytest`):

```python
# --- /motion_score HTTP route (serve() + _Handler) --------------------------

def test_motion_score_route_serves_latest_entry():
    stop_evt = threading.Event()
    motion_scores = {"cam1": {"score": 0.42, "ts": 1782012034.12}}
    httpd = cd.serve("127.0.0.1:0", {}, stop_evt, motion_scores=motion_scores)
    try:
        port = httpd.server_address[1]
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/motion_score?device=cam1", timeout=2
        ) as resp:
            body = json.loads(resp.read())
        assert body == {"score": 0.42, "ts": 1782012034.12}
    finally:
        stop_evt.set()
        httpd.shutdown()
        httpd.server_close()


def test_motion_score_route_404s_for_unknown_device():
    stop_evt = threading.Event()
    httpd = cd.serve("127.0.0.1:0", {}, stop_evt, motion_scores={})
    try:
        port = httpd.server_address[1]
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/motion_score?device=cam1", timeout=2
            )
        assert exc_info.value.code == 404
    finally:
        stop_evt.set()
        httpd.shutdown()
        httpd.server_close()
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m pytest tests/test_camera_daemon.py -k motion_score -v`
Expected: FAIL — `serve()` raises `TypeError: unexpected keyword argument 'motion_scores'`.

- [ ] **Step 3: Add `motion_scores` plumbing to `serve()`**

In `hardware/camera_daemon.py:941-951`:

```python
def serve(listen, buffers, stop_evt, *, stream_fps=10, controls=None, motion_scores=None):
    host, _, port = listen.partition(":")
    httpd = ThreadingHTTPServer((host or "127.0.0.1", int(port or 8090)), _Handler)
    httpd.daemon_threads = True
    httpd.buffers = buffers
    httpd.stop_evt = stop_evt
    httpd.stream_fps = stream_fps
    httpd.controls = controls or {}   # per-device CaptureControl for viewer-gated fps
    httpd.motion_scores = motion_scores if motion_scores is not None else {}
    t = threading.Thread(target=httpd.serve_forever, name="camd-http", daemon=True)
    t.start()
    return httpd
```

- [ ] **Step 4: Add the `/motion_score` route to `_Handler`**

In `hardware/camera_daemon.py:868-877`:

```python
    def do_GET(self):
        route = self.path.split("?", 1)[0]
        if route == "/healthz":
            self._healthz()
        elif route == "/snapshot":
            self._snapshot()
        elif route == "/stream":
            self._stream()
        elif route == "/motion_score":
            self._motion_score()
        else:
            self.send_error(404, "not found")
```

Add a new handler method next to `_snapshot` (`hardware/camera_daemon.py:887-899`):

```python
    def _motion_score(self):
        entry = self.server.motion_scores.get(self._device())
        if entry is None:
            self.send_error(404, "no motion score yet")
            return
        body = json.dumps(entry).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `python3 -m pytest tests/test_camera_daemon.py -k motion_score -v`
Expected: 2 passed.

- [ ] **Step 6: Wire the score into `_push_loop` and `run()`**

In `hardware/camera_daemon.py:652`, add the two new kwargs:

```python
def _push_loop(cfg, buffers, stop_evt, *, upload_quality=None, pc=None, clock=time.time,
                state_path=None, motion_scores=None, motion_scores_lock=None):
```

At the score computation (`hardware/camera_daemon.py:818-827`), store the sample right after it's computed:

```python
        score = _motion_vs_bg(mt_bg.get(did), roi)
        if motion_scores is not None and motion_scores_lock is not None:
            with motion_scores_lock:
                motion_scores[did] = {"score": float(score), "ts": now}
        # Fold this sample into the background; fast-adapt on a light jump so it re-settles.
        mt_bg[did] = _blend_bg(mt_bg.get(did), roi, 0.5 if light_jump else MOTION_BG_ALPHA)
```

In `run()` (`hardware/camera_daemon.py:994-1031`), create the shared dict + lock alongside `buffers`, and thread them through both the `serve()` call and the push-thread kwargs:

```python
    stop_evt = threading.Event()
    buffers = {}
    controls = {}
    motion_scores = {}
    motion_scores_lock = threading.Lock()
    threads = []
```

```python
    serve(listen, buffers, stop_evt, stream_fps=stream_fps, controls=controls,
          motion_scores=motion_scores)
```

```python
        push_thread = threading.Thread(
            target=_push_loop, args=(cfg, buffers, stop_evt),
            kwargs={"upload_quality": upload_quality, "pc": pc, "state_path": state_path,
                    "motion_scores": motion_scores, "motion_scores_lock": motion_scores_lock},
            name="camd-push", daemon=True)
```

- [ ] **Step 7: Run the full Python suite**

Run: `python3 -m pytest -q`
Expected: all pass (no existing caller of `serve()`/`_push_loop()` passes positional args past `stop_evt`, so the new keyword-only params are additive).

- [ ] **Step 8: Commit**

```bash
git add hardware/camera_daemon.py tests/test_camera_daemon.py
git commit -m "feat(pi): expose per-camera motion score over /motion_score"
```

---

### Task 4: Python — `gateway.py` decision-core extension (auto-disarm, rain toggle, settings sync)

**Files:**
- Modify: `hardware/gateway.py` (`local_precheck` at line 111, `resolve_motion` at line 131, `GatewayState.__init__`/`snapshot`/`motion_inputs` at lines 200-288, `Gateway.sync_once` at line 512)
- Modify: `tests/test_gateway.py` (update every existing `local_precheck`/`resolve_motion`/`motion_inputs` call site; add new tests)
- Modify: `tests/test_safety_properties.py` (hypothesis property tests over `local_precheck`/`resolve_motion` — discovered during execution review, NOT in the original file list; every `@given` test in this file calls the old signatures and must be updated in this same task, since it's the pinned safety-invariant suite referenced by its own docstring/CHARTER.md)

**Interfaces:**
- Produces: `local_precheck(armed, override_stop, auto_disarm_active, maintenance, irrigation, rain_active) -> Optional[str]` (signature changed — new 3rd positional param). `resolve_motion(precheck_reason, motion_veto_reason, edge_ok, edge_action, edge_reason, spray_seconds) -> dict` (signature changed — new 2nd positional param). `GatewayState.set_settings(motion_sensitivity, human_auto_disarm_minutes, rain_suppression_enabled, auto_disarm_until)`. `GatewayState.motion_inputs(now)` gains `"auto_disarm_active"` and `"motion_sensitivity"` keys in its returned dict. Task 5 consumes all of these directly.
- Consumes: nothing new from other tasks — this task only touches the pure core + state + sync.

- [ ] **Step 1: Write the failing pure-function tests**

In `tests/test_gateway.py`, replace the existing `local_precheck`/`resolve_motion` test bodies (they use the OLD signature and must change in this same step, not later):

```python
def test_local_precheck_proceeds_when_clear():
    assert gw.local_precheck(armed=True, override_stop=False, auto_disarm_active=False,
                             maintenance=False, irrigation=False, rain_active=False) is None


def test_local_precheck_order_of_authority():
    # disarmed outranks everything
    assert gw.local_precheck(False, True, True, True, True, True) == "disarmed"
    # stop outranks auto_disarm/maintenance/irrigation/rain
    assert gw.local_precheck(True, True, True, True, True, True) == "stop"
    # auto_disarm outranks maintenance/irrigation/rain
    assert gw.local_precheck(True, False, True, True, True, True) == "auto_disarm"
    # maintenance outranks irrigation/rain
    assert gw.local_precheck(True, False, False, True, True, True) == "maintenance"
    # irrigation outranks rain
    assert gw.local_precheck(True, False, False, False, True, True) == "irrigation"
    # rain is the last local veto
    assert gw.local_precheck(True, False, False, False, False, True) == "rain"


def test_resolve_motion_local_veto_never_sprays():
    assert gw.resolve_motion("maintenance", None, True, "mitigate", None, 3) == {
        "spray": False, "reason": "maintenance"}


def test_resolve_motion_motion_veto_never_sprays_or_hits_edge():
    assert gw.resolve_motion(None, "video_sensitivity", True, "mitigate", None, 3) == {
        "spray": False, "reason": "video_sensitivity"}


def test_resolve_motion_edge_unreachable_fails_closed():
    assert gw.resolve_motion(None, None, False, "none", None, 3) == {
        "spray": False, "reason": "edge_unreachable"}


def test_resolve_motion_mitigate_sprays_requested_seconds():
    assert gw.resolve_motion(None, None, True, "mitigate", None, 3) == {"spray": True, "seconds": 3}


def test_resolve_motion_none_surfaces_edge_reason():
    assert gw.resolve_motion(None, None, True, "none", "human", 3) == {"spray": False, "reason": "human"}
    # no explicit reason -> generic veto
    assert gw.resolve_motion(None, None, True, "none", None, 3) == {"spray": False, "reason": "veto"}
```

Also replace `test_state_motion_inputs_uses_irrigation_and_rain` (add the two new assertions) and add two new `GatewayState` tests, right after it:

```python
def test_state_motion_inputs_uses_irrigation_and_rain():
    st = gw.GatewayState(irrigation_windows=[(0, 1440)])  # all-day window
    st.set_arm_state(True, False)
    st.fold_telemetry({"raining": True}, 1_000_000)
    inp = st.motion_inputs(1_000_000)
    assert inp["armed"] is True
    assert inp["irrigation"] is True
    assert inp["rain_active"] is True
    assert inp["auto_disarm_active"] is False
    assert inp["motion_sensitivity"] == 0.3


def test_state_motion_inputs_rain_suppression_disabled_ignores_rain():
    st = gw.GatewayState()
    st.set_arm_state(True, False)
    st.set_settings(motion_sensitivity=0.3, human_auto_disarm_minutes=10,
                     rain_suppression_enabled=False, auto_disarm_until=0)
    st.fold_telemetry({"raining": True}, 1_000_000)
    assert st.motion_inputs(1_000_000)["rain_active"] is False


def test_state_motion_inputs_auto_disarm_active_before_expiry():
    st = gw.GatewayState()
    st.set_settings(motion_sensitivity=0.3, human_auto_disarm_minutes=10,
                     rain_suppression_enabled=True, auto_disarm_until=2_000_000)
    assert st.motion_inputs(1_000_000)["auto_disarm_active"] is True
    assert st.motion_inputs(2_000_001)["auto_disarm_active"] is False
```

Also add a `sync_once` settings test after `test_sync_once_pulls_arm_state_from_edge` (`tests/test_gateway.py:211-216`):

```python
def test_sync_once_pulls_new_settings_from_edge():
    class _StubEdgeWithSettings(_StubEdge):
        def get_state(self, trace_id):
            return {
                "armed": True, "override_stop": False,
                "motion_sensitivity": 0.6, "human_auto_disarm_minutes": 15,
                "rain_suppression_enabled": False, "auto_disarm_until": 123456,
            }
    edge = _StubEdgeWithSettings()
    g, st = _gateway(edge)
    assert g.sync_once() is True
    inp = st.motion_inputs(0)
    assert inp["motion_sensitivity"] == 0.6
    assert inp["rain_active"] is False  # suppression disabled short-circuits it
    assert st.human_auto_disarm_minutes == 15
    assert st.auto_disarm_until == 123456
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m pytest tests/test_gateway.py -v`
Expected: FAIL — `local_precheck()`/`resolve_motion()` raise `TypeError` on the new arg counts; `motion_inputs()` has no `auto_disarm_active`/`motion_sensitivity` keys; `set_settings` doesn't exist.

- [ ] **Step 3: Extend `local_precheck` and `resolve_motion`**

In `hardware/gateway.py:111-146`:

```python
def local_precheck(armed, override_stop, auto_disarm_active, maintenance, irrigation, rain_active):
    """Local, pre-edge veto. Returns a reason string to withhold the spray, or
    ``None`` to proceed to the edge classification.

    Order encodes authority: an emergency STOP outranks the human-triggered
    auto-disarm window, which outranks a maintenance mute, which outranks the
    irrigation window, which outranks rain. All of these are *safe* withholds —
    none can ever turn a spray on."""
    if not armed:
        return "disarmed"
    if override_stop:
        return "stop"
    if auto_disarm_active:
        return "auto_disarm"
    if maintenance:
        return "maintenance"
    if irrigation:
        return "irrigation"
    if rain_active:
        return "rain"
    return None


def resolve_motion(precheck_reason, motion_veto_reason, edge_ok, edge_action, edge_reason, spray_seconds):
    """Final spray decision for a /motion incident. FAIL-CLOSED by construction:
    every non-``mitigate`` branch returns ``spray:false``.

    * ``precheck_reason`` set       -> withheld locally (never hit camd or the edge).
    * ``motion_veto_reason`` set    -> withheld by the local camera-motion check
      (never hit the edge) — camd unreachable or the score is below sensitivity.
    * ``edge_ok`` false             -> edge timed out / errored -> stand down.
    * edge ``action == "mitigate"`` -> spray (node still caps the seconds).
    * edge ``action == "none"``     -> withheld; surface the edge's reason
      (e.g. "rain"/"human") or a generic "veto"."""
    if precheck_reason is not None:
        return {"spray": False, "reason": precheck_reason}
    if motion_veto_reason is not None:
        return {"spray": False, "reason": motion_veto_reason}
    if not edge_ok:
        return {"spray": False, "reason": "edge_unreachable"}
    if edge_action == "mitigate":
        return {"spray": True, "seconds": spray_seconds}
    return {"spray": False, "reason": edge_reason or "veto"}
```

- [ ] **Step 4: Extend `GatewayState`**

In `hardware/gateway.py`'s `GatewayState.__init__` (line 204-227), add 4 new attributes after `self.tz_offset_minutes = tz_offset_minutes`:

```python
        # Rules-engine settings, synced from the edge (Gateway-Edge Hybrid Rules
        # Engine). Safe defaults until the first successful sync.
        self.motion_sensitivity = 0.3
        self.human_auto_disarm_minutes = 10
        self.rain_suppression_enabled = True
        self.auto_disarm_until = 0
```

Add a setter next to `set_maintenance` (line 250-252):

```python
    def set_settings(self, motion_sensitivity, human_auto_disarm_minutes,
                      rain_suppression_enabled, auto_disarm_until):
        with self._lock:
            self.motion_sensitivity = float(motion_sensitivity)
            self.human_auto_disarm_minutes = int(human_auto_disarm_minutes)
            self.rain_suppression_enabled = bool(rain_suppression_enabled)
            self.auto_disarm_until = int(auto_disarm_until)
```

Add the new fields to the debug `snapshot()` (line 229-243), inside the returned dict:

```python
    def snapshot(self):
        with self._lock:
            return {
                "armed": self.armed,
                "override_stop": self.override_stop,
                "maintenance": self.maintenance,
                "node_down": self.node_down,
                "last_seen_ms": self.last_seen_ms,
                "latest_telemetry": dict(self.latest_telemetry),
                "interval_s": self.interval_s,
                "settings": {
                    "motion_sensitivity": self.motion_sensitivity,
                    "human_auto_disarm_minutes": self.human_auto_disarm_minutes,
                    "rain_suppression_enabled": self.rain_suppression_enabled,
                    "auto_disarm_until": self.auto_disarm_until,
                },
                "counters": {
                    "motions": self.motions, "sprays": self.sprays,
                    "frames": self.frames, "heartbeats": self.heartbeats,
                },
            }
```

Update `motion_inputs` (line 275-288) to compute `auto_disarm_active`, gate `rain_active` by the suppression toggle, and surface `motion_sensitivity`:

```python
    def motion_inputs(self, now):
        """Snapshot of everything `local_precheck` (+ the camera-motion check) needs
        for a /motion decision."""
        with self._lock:
            irrigation = in_irrigation_window(
                self.irrigation_windows, minutes_of_day(now / 1000.0, self.tz_offset_minutes)
            )
            return {
                "armed": self.armed,
                "override_stop": self.override_stop,
                "auto_disarm_active": now < self.auto_disarm_until,
                "maintenance": self.maintenance,
                "irrigation": irrigation,
                "rain_active": (rain_active(self.latest_telemetry, now)
                                if self.rain_suppression_enabled else False),
                "spray_seconds": self.spray_seconds,
                "motion_sensitivity": self.motion_sensitivity,
            }
```

- [ ] **Step 5: Extend `sync_once`**

In `hardware/gateway.py:512-522`:

```python
    def sync_once(self):
        """Pull the authoritative arm/override flags + rules-engine settings from the
        edge into local state. On an edge error, HOLD the last known state (the
        /motion path is independently fail-closed on its own edge call)."""
        try:
            st = self.edge.get_state(uuid.uuid4().hex[:16])
            self.state.set_arm_state(st.get("armed", False), st.get("override_stop", False))
            self.state.set_settings(
                st.get("motion_sensitivity", 0.3),
                st.get("human_auto_disarm_minutes", 10),
                st.get("rain_suppression_enabled", True),
                st.get("auto_disarm_until", 0),
            )
            return True
        except Exception as e:
            telemetry.emit("sync", "arm_state", outcome="error", detail=str(e))
            return False
```

- [ ] **Step 6: Update the pinned safety-invariant property tests (`tests/test_safety_properties.py`)**

This file (found via a repo-wide grep before starting execution — it is NOT in the original file list) holds the hypothesis property tests for CHARTER.md safety invariant #4 ("Gateway spray core never sprays on no-reply / timeout / any local veto"), and calls both changed functions directly. Update every `@given` test to the new signatures, and extend the two chain-level tests to cover the new gates so the invariant stays exhaustive over the new input space:

```python
@given(
    precheck=st.one_of(st.none(), st.text(min_size=0, max_size=12)),
    motion_veto=st.one_of(st.none(), st.text(max_size=12)),
    edge_ok=st.booleans(),
    action=st.text(min_size=0, max_size=12),
    reason=st.one_of(st.none(), st.text(max_size=12)),
    secs=st.integers(min_value=0, max_value=60),
)
def test_spray_only_via_the_sanctioned_path(precheck, motion_veto, edge_ok, action, reason, secs):
    out = gw.resolve_motion(precheck, motion_veto, edge_ok, action, reason, secs)
    if out.get("spray"):
        # The ONLY way to spray: nothing vetoed locally, the camera-motion check was
        # clear, the edge was reachable, and it explicitly said mitigate.
        assert precheck is None
        assert motion_veto is None
        assert edge_ok is True
        assert action == "mitigate"
        assert out["seconds"] == secs
    else:
        assert out["spray"] is False
        assert "reason" in out  # a withhold always explains itself


@given(precheck=st.text(min_size=0, max_size=12), motion_veto=st.one_of(st.none(), st.text(max_size=12)),
       edge_ok=st.booleans(), action=st.text(max_size=12), secs=st.integers(0, 60))
def test_any_local_precheck_blocks_spray(precheck, motion_veto, edge_ok, action, secs):
    # A non-None precheck (even an empty string) always withholds, regardless of the
    # motion-veto/edge outcome — it's checked first in resolve_motion.
    out = gw.resolve_motion(precheck, motion_veto, edge_ok, action, None, secs)
    assert out == {"spray": False, "reason": precheck}


@given(motion_veto=st.text(min_size=0, max_size=12), edge_ok=st.booleans(),
       action=st.text(max_size=12), secs=st.integers(0, 60))
def test_any_motion_veto_blocks_spray_when_no_precheck(motion_veto, edge_ok, action, secs):
    # A non-None motion_veto (even an empty string) withholds whenever there's no
    # local-precheck veto, regardless of the edge outcome — it's checked second.
    out = gw.resolve_motion(None, motion_veto, edge_ok, action, None, secs)
    assert out == {"spray": False, "reason": motion_veto}


@given(action=st.text(max_size=12), reason=st.one_of(st.none(), st.text(max_size=12)), secs=st.integers(0, 60))
def test_edge_unreachable_always_fails_closed(action, reason, secs):
    assert gw.resolve_motion(None, None, False, action, reason, secs) == {
        "spray": False, "reason": "edge_unreachable"}


# --- gateway.local_precheck: clear iff every veto is clear ------------------

@given(st.booleans(), st.booleans(), st.booleans(), st.booleans(), st.booleans(), st.booleans())
def test_precheck_clear_iff_fully_clear(armed, stop, auto_disarm, maint, irr, rain):
    r = gw.local_precheck(armed, stop, auto_disarm, maint, irr, rain)
    fully_clear = armed and not stop and not auto_disarm and not maint and not irr and not rain
    assert (r is None) == fully_clear


# --- full chain: local_precheck -> resolve_motion ---------------------------

@given(
    armed=st.booleans(), stop=st.booleans(), auto_disarm=st.booleans(), maint=st.booleans(),
    irr=st.booleans(), rain=st.booleans(),
    motion_veto=st.one_of(st.none(), st.text(max_size=12)),
    edge_ok=st.booleans(),
    action=st.sampled_from(["mitigate", "none", "", "spray", "MITIGATE"]),
    secs=st.integers(min_value=0, max_value=60),
)
def test_full_chain_spray_implies_every_gate_open(
    armed, stop, auto_disarm, maint, irr, rain, motion_veto, edge_ok, action, secs
):
    # Compose the two gateway stages exactly as gateway.py does and assert the ONLY
    # path to a real spray: every local veto clear, the camera-motion check clear, AND
    # the edge reachable AND the edge explicitly said "mitigate".
    precheck = gw.local_precheck(armed, stop, auto_disarm, maint, irr, rain)
    out = gw.resolve_motion(precheck, motion_veto, edge_ok, action, None, secs)
    if out.get("spray"):
        assert armed and not stop and not auto_disarm and not maint and not irr and not rain, "a veto was active"
        assert precheck is None
        assert motion_veto is None, "the camera-motion check was not clear"
        assert edge_ok is True, "edge was unreachable"
        assert action == "mitigate", f"edge did not say mitigate (said {action!r})"
        assert out["seconds"] == secs
    else:
        assert out["spray"] is False
        assert "reason" in out  # a withhold always explains itself
```

Leave the node-hard-cap tests (`test_cap_seconds_is_bounded`, `test_actuate_never_overshoots_and_failscloses`, `test_actuate_ignores_malformed_replies`) untouched — they don't call the changed functions.

- [ ] **Step 7: Run tests to verify they pass**

Run: `python3 -m pytest tests/test_gateway.py tests/test_safety_properties.py -v`
Expected: all pass. Note `handle_motion`'s own tests in `tests/test_gateway.py` (e.g. `test_handle_motion_armed_mitigate_sprays`) are UNCHANGED in this task's diff — they still call the OLD `local_precheck`/`resolve_motion` positionally *inside* `handle_motion` itself, which this task has not touched yet. **This step is expected to show `handle_motion`-related failures** (its internal calls now mismatch the new signatures) — that's fine, Task 5 fixes `handle_motion` itself. Confirm specifically that every test in this step's diff (`test_local_precheck_*`, `test_resolve_motion_*`, `test_state_*`, `test_sync_once_pulls_new_settings_from_edge`, and everything in `test_safety_properties.py`) passes; `handle_motion`-related tests failing here is the expected, temporary state before Task 5.

- [ ] **Step 8: Commit**

```bash
git add hardware/gateway.py tests/test_gateway.py tests/test_safety_properties.py
git commit -m "feat(pi): extend the gateway decision core with auto-disarm + rain-toggle + settings sync"
```

---

### Task 5: Python — `gateway.py` `handle_motion` wiring (motion-score veto, snapshot fallback, CLI)

**Files:**
- Modify: `hardware/gateway.py` (new `CamDaemonClient` class near `EdgeClient`, `Gateway.__init__` at line 423, `handle_motion` at line 433, `build_gateway` at line 713, `main()` argparse at line 772)
- Modify: `tests/test_gateway.py` (`_gateway()` helper, new `_StubCamd`, new `handle_motion` tests)

**Interfaces:**
- Consumes: `local_precheck`, `resolve_motion`, `GatewayState.motion_inputs` (Task 4); the real `GET /motion_score?device=<did>` / `GET /snapshot?device=<did>` routes (Task 3, exercised only in a live/manual run — the unit tests here use a stub).
- Produces: `class CamDaemonClient` with `.motion_score(device_id) -> dict` and `.snapshot(device_id) -> bytes`, raising on any failure (fail-closed contract, like `EdgeClient`). `Gateway.__init__` gains a `camd=None` kwarg. `handle_motion` now performs the motion-score veto and evidence-image fallback before the edge round-trip.

- [ ] **Step 1: Write the failing tests**

In `tests/test_gateway.py`, add a `_StubCamd` next to `_StubEdge` (after line 148), and update `_gateway()` (line 159-161) to accept it:

```python
class _StubCamd:
    def __init__(self, score=1.0, raise_on_score=False, snapshot_bytes=None, raise_on_snapshot=False):
        self.score, self.raise_on_score = score, raise_on_score
        self.snapshot_bytes, self.raise_on_snapshot = snapshot_bytes, raise_on_snapshot
        self.score_calls = 0
        self.snapshot_calls = 0

    def motion_score(self, device_id):
        self.score_calls += 1
        if self.raise_on_score:
            raise RuntimeError("camd down")
        return {"score": self.score, "ts": 1_782_000_000.0}

    def snapshot(self, device_id):
        self.snapshot_calls += 1
        if self.raise_on_snapshot:
            raise RuntimeError("camd down")
        return self.snapshot_bytes


def _gateway(edge, *, camd=None, **state_kw):
    st = gw.GatewayState(**state_kw)
    return gw.Gateway(st, edge, gw.Alerter(), camd=camd or _StubCamd()), st
```

`_StubCamd()`'s default (`score=1.0`) clears the default `motion_sensitivity` (`0.3`), so every EXISTING `test_handle_motion_*` test (`tests/test_gateway.py:164-206`) keeps passing unmodified — only the helper changes. Add these new tests after `test_handle_motion_human_veto_from_edge` (line 206):

```python
def test_handle_motion_camd_unreachable_fails_closed():
    edge = _StubEdge(action="mitigate")
    camd = _StubCamd(raise_on_score=True)
    g, st = _gateway(edge, camd=camd)
    st.set_arm_state(True, False)
    out = g.handle_motion(_motion_body())
    assert out == {"spray": False, "reason": "camd_unreachable"}
    assert edge.evidence_calls == 0


def test_handle_motion_below_sensitivity_vetoes_locally():
    edge = _StubEdge(action="mitigate")
    camd = _StubCamd(score=0.1)  # below the default 0.3 sensitivity
    g, st = _gateway(edge, camd=camd)
    st.set_arm_state(True, False)
    out = g.handle_motion(_motion_body())
    assert out == {"spray": False, "reason": "video_sensitivity"}
    assert edge.evidence_calls == 0


def test_handle_motion_auto_disarm_active_short_circuits_before_camd():
    edge = _StubEdge(action="mitigate")
    camd = _StubCamd()
    g, st = _gateway(edge, camd=camd)
    st.set_arm_state(True, False)
    st.set_settings(motion_sensitivity=0.3, human_auto_disarm_minutes=10,
                     rain_suppression_enabled=True, auto_disarm_until=99_999_999_999_999)
    out = g.handle_motion(_motion_body())
    assert out == {"spray": False, "reason": "auto_disarm"}
    assert camd.score_calls == 0  # never spent a camd call
    assert edge.evidence_calls == 0


def test_handle_motion_sources_snapshot_when_body_has_no_image():
    edge = _StubEdge(action="mitigate")
    camd = _StubCamd(score=1.0, snapshot_bytes=b"fetched-jpeg-bytes")
    g, st = _gateway(edge, camd=camd)
    st.set_arm_state(True, False)
    body = {"bed": 1, "telemetry": {"raining": False}}  # no jpeg_b64 — real radar-node shape
    out = g.handle_motion(body)
    assert out == {"spray": True, "seconds": st.spray_seconds}
    assert camd.snapshot_calls == 1
    assert edge.evidence_calls == 1


def test_handle_motion_no_image_anywhere_fails_closed():
    edge = _StubEdge(action="mitigate")
    camd = _StubCamd(score=1.0, snapshot_bytes=None)  # camd has no frame yet either
    g, st = _gateway(edge, camd=camd)
    st.set_arm_state(True, False)
    body = {"bed": 1, "telemetry": {"raining": False}}
    out = g.handle_motion(body)
    assert out == {"spray": False, "reason": "edge_unreachable"}
    assert edge.evidence_calls == 0
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m pytest tests/test_gateway.py -v`
Expected: FAIL — `Gateway(...)` raises `TypeError: unexpected keyword argument 'camd'`, and every `handle_motion` test also fails (from Task 4's step 6, `handle_motion` still calls the old signatures internally).

- [ ] **Step 3: Add `CamDaemonClient`**

In `hardware/gateway.py`, add a new class right after `EdgeClient` (which ends around line 360, before `post_telemetry`'s neighbors) — mirror `EdgeClient`'s fail-closed idiom: the client raises, callers catch.

```python
class CamDaemonClient:
    """Local HTTP client to camera_daemon (127.0.0.1:8090 by default) for the
    gateway's pre-edge motion verification + evidence-image sourcing. Mirrors
    EdgeClient's idiom: any failure raises, and the caller (handle_motion) treats
    that as fail-closed."""

    def __init__(self, base_url="http://127.0.0.1:8090", *, timeout=1.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def motion_score(self, device_id):
        r = requests.get(f"{self.base_url}/motion_score",
                         params={"device": device_id}, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def snapshot(self, device_id):
        r = requests.get(f"{self.base_url}/snapshot",
                         params={"device": device_id}, timeout=self.timeout)
        r.raise_for_status()
        return r.content
```

- [ ] **Step 4: Wire `camd` into `Gateway.__init__`**

In `hardware/gateway.py:423-431`:

```python
class Gateway:
    """Wires state + edge client + camd client + alerter together and owns the
    HTTP server and background threads."""

    def __init__(self, state, edge, alerter, *, camd=None, sync_interval=5.0, watchdog_interval=10.0):
        self.state = state
        self.edge = edge
        self.alerter = alerter
        self.camd = camd or CamDaemonClient()
        self.sync_interval = sync_interval
        self.watchdog_interval = watchdog_interval
        self._stop = threading.Event()
        self._threads = []
```

- [ ] **Step 5: Rewrite `handle_motion`**

In `hardware/gateway.py:433-477`:

```python
    def handle_motion(self, body):
        """Apply the local precheck, the camera-motion verification, round-trip the
        edge if needed, and return the spray directive. Mints a per-incident 16-hex
        trace id, like the Pi client."""
        trace_id = uuid.uuid4().hex[:16]
        telemetry.set_cid(trace_id)
        with self.state._lock:
            self.state.motions += 1

        now = now_ms()
        if isinstance(body.get("telemetry"), dict):
            self.state.fold_telemetry(body["telemetry"], now)

        inputs = self.state.motion_inputs(now)
        precheck = local_precheck(inputs["armed"], inputs["override_stop"],
                                  inputs["auto_disarm_active"], inputs["maintenance"],
                                  inputs["irrigation"], inputs["rain_active"])

        motion_veto_reason = None
        edge_ok, edge_action, edge_reason = True, "none", None
        if precheck is None:
            try:
                score = self.camd.motion_score(self.edge.device_id).get("score")
            except Exception as e:
                print(f"[gateway] /motion_score query failed: {e} -> fail-closed (no spray)", flush=True)
                motion_veto_reason = "camd_unreachable"
            else:
                if not isinstance(score, (int, float)) or score < inputs["motion_sensitivity"]:
                    motion_veto_reason = "video_sensitivity"

            if motion_veto_reason is None:
                jpeg = _extract_jpeg(body)
                if jpeg is None:
                    # The real radar node has no camera of its own — source the
                    # incident frame from camera_daemon instead.
                    try:
                        jpeg = self.camd.snapshot(self.edge.device_id)
                    except Exception as e:
                        print(f"[gateway] /snapshot fetch failed: {e}", flush=True)
                        jpeg = None
                if jpeg is None:
                    edge_ok, edge_reason = False, "no_image"
                else:
                    try:
                        verdict = self.edge.post_evidence(jpeg, trace_id)
                        edge_action = verdict.get("action", "none")
                        edge_reason = verdict.get("reason")
                    except Exception as e:
                        edge_ok = False
                        print(f"[gateway] /motion edge call failed: {e} -> fail-closed (no spray)", flush=True)

        decision = resolve_motion(precheck, motion_veto_reason, edge_ok, edge_action,
                                  edge_reason, inputs["spray_seconds"])
        if decision.get("spray"):
            with self.state._lock:
                self.state.sprays += 1
        telemetry.emit("motion", "decide", cid=trace_id, args={
            "precheck": precheck, "motion_veto_reason": motion_veto_reason,
            "edge_ok": edge_ok, "edge_action": edge_action, "spray": decision.get("spray"),
        }, detail=decision.get("reason"))
        telemetry.set_cid(None)
        return decision
```

- [ ] **Step 6: Wire `camd` into `build_gateway` and add a `--camd-url` CLI flag**

In `hardware/gateway.py:713-725`:

```python
def build_gateway(args):
    state = GatewayState(
        spray_seconds=args.spray_seconds,
        interval_s=args.interval_s,
        irrigation_windows=_parse_windows(args.irrigation_window),
        tz_offset_minutes=args.tz_offset_minutes,
    )
    edge = EdgeClient(args.edge, garden_id=args.garden_id, device_id=args.device_id,
                      node_id=args.node_id, token=args.garden_token, timeout=args.edge_timeout)
    camd = CamDaemonClient(args.camd_url)
    alerter = Alerter(webhook_url=args.alert_webhook)
    gw = Gateway(state, edge, alerter, camd=camd)
    gw._archive_dir = args.archive_dir
    return gw
```

In `main()` (`hardware/gateway.py:772-797`), add one new argument next to `--edge-timeout`:

```python
    parser.add_argument("--camd-url", default=os.environ.get("GP_CAMD_URL", "http://127.0.0.1:8090"),
                        help="camera_daemon base URL for motion-score + snapshot queries (env GP_CAMD_URL)")
```

- [ ] **Step 7: Run the full Python suite**

Run: `python3 -m pytest -q`
Expected: all pass.

- [ ] **Step 8: Run the full CI gate**

Run: `make ci`
Expected: `gen-check`, `css-check`, `build-check`, `test` (both Rust and Python), and `scan` all pass — `✓ CI green`. (`gen-check`/`css-check` are unaffected by this plan's changes; they should already be clean.)

- [ ] **Step 9: Commit**

```bash
git add hardware/gateway.py tests/test_gateway.py
git commit -m "feat(pi): wire camera-motion verification + snapshot fallback into handle_motion"
```

---

## Self-Review Notes

- **Spec coverage:** Section A (settings/KV) -> Task 1+2. Section B (camera daemon score) -> Task 3. Section C (config sync) -> Task 4 Step 5. Section D.1-D.4 (precheck extension, rain toggle, motion verification, evidence-image sourcing) -> Task 4 Steps 3-4 + Task 5 Steps 3-5. Section E (human detection) and Section F (firmware) are explicitly excluded per the plan header, matching the spec's own sequencing.
- **Existing-test integrity:** every current positional call to `local_precheck`/`resolve_motion` in `tests/test_gateway.py` is rewritten in Task 4 Step 1 (not left for a later task); every `_gateway(edge, ...)` call site in `test_handle_motion_*` is preserved unchanged because `_StubCamd`'s default passes the sensitivity gate — verified logically in Task 5 Step 1's note.
- **Deviation from the spec's literal text, called out explicitly:** the spec's component C.3 proposed writing `motion_sensitivity` into `pi-garden.json` via `PiConfig.save_partial` so `camera_daemon` could "hot-reload" it. In the approved component split, the sensitivity *threshold comparison* happens gateway-side (`handle_motion`), not in `camera_daemon` (which only exposes a raw score) — so `camera_daemon` has no consumer for that value, and `GatewayState` already gets it live every `sync_interval` (5s) via `sync_once`. This plan drops the `pi-garden.json` round-trip as redundant, unconsumed plumbing; `Gateway` gains no `pi_config` dependency.
