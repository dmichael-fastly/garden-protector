---
name: deploy-and-test
description: Use when syncing local changes to the physical Raspberry Pi gateway, deploying to the Fastly Compute edge, running local verification test suites, or launching the hardware simulator.
---

# Deploying and Testing Code

## Overview
This skill provides the exact workflows and commands to synchronize changes from your development workspace onto the physical Raspberry Pi gateway, deploy code to the live Fastly Compute edge, and run the test and simulation suites to verify correctness.

---

## 1. Deploying to the Raspberry Pi Gateway (Physical Pi)

When editing code, HTML templates, or CSS files locally on your Mac, you must sync them to the Raspberry Pi and clear the gateway's server memory cache.

### Step 1: Sync Workspace Files
Run the sync script from the root of your local workspace. This rsyncs the repo over SSH (excluding heavy caches, WASM, and `.git` objects):
```bash
./scripts/sync_to_pi.sh
```
*   **Custom Host:** If your Pi uses a non-default SSH credential, pass it explicitly:
    ```bash
    ./scripts/sync_to_pi.sh drew@10.0.0.188
    ```

### Step 2: Restart Portal Service (CRITICAL)
The LAN Admin Portal (`portal.py`) **caches HTML pages (e.g., `devices.html`, `alarms.html`) in memory once at startup**. 
If you skip this step, your frontend/backend updates **will NOT be visible**!
```bash
ssh drew@raspberrypi.local "sudo systemctl restart garden-portal"
```
*(Optionally restart the gateway daemon if you modified background hardware triggers: `ssh drew@raspberrypi.local "sudo systemctl restart garden-gateway"`)*

---

## 2. Deploying to the Fastly Compute Edge (Production Edge)

To compile the release WebAssembly artifact and push it to the live Fastly Compute service:
```bash
make deploy-edge
```
This is a shorthand for compiling the `wasm32-wasip1` target and running `python3 scripts/deploy_edge.py` to handle the version cloning and activation flow.

---

## 3. Running the Verification and Test Suites

You should always verify code correctness before claiming success or staging commits.

### The CI Gate (Full Check)
Run the entire test and validation suite before completing tasks. This checks for contract drift, CSS compiled mismatches, wasm compilation, secrets, and runs both test suites:
```bash
make ci
```

### Individual Test Suites
*   **Run All Tests (Rust + Python):**
    ```bash
    make test
    ```
*   **Run Rust Backend Unit Tests:**
    ```bash
    make test-rust
    ```
*   **Run Python Integration / Hardware / Simulator Tests:**
    ```bash
    make test-py
    ```

---

## 4. Setting up a Local Emulation/Simulation Loop

If you don't have physical hardware connected or are working off-network, you can simulate the entire physical loop (from microcontroller up to the Edge) on your Mac:

1.  **Terminal 1: Start the Local Edge Server (Viceroy Emulator on port 7878)**
    ```bash
    make serve
    ```
2.  **Terminal 2: Start the Indoor Pi Gateway (on port 8088 -> points to Local Edge)**
    ```bash
    make gateway
    ```
3.  **Terminal 3: Start the LAN Admin Portal (on port 8080 -> points to Local Edge)**
    ```bash
    make portal
    ```
4.  **Terminal 4: Start the Microcontroller Simulator (emulates Doppler Radar, PIR, Camera, and Solenoids -> points to Gateway)**
    ```bash
    make sim
    ```

Open **`http://localhost:8080`** in your browser to inspect the portal, make adjustments, and watch the simulated sensor streams trigger live edge alarms!

---

## Common Mistakes & Traps

> [!WARNING]
> **Static Asset Caching Trap:** If your HTML changes aren't rendering on `http://raspberrypi.local`, double-check that you restarted the `garden-portal` systemd service on the Pi. Static file updates are not read dynamically from the disk on every request.
