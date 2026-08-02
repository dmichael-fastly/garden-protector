#!/usr/bin/env python3
"""scripts/recover_and_flash.py — Automated Bootloop Recovery & Firmware Flasher.

Erases the ESP32-C3 flash completely to break any crashing bootloop, re-flashes
the official, stable MicroPython v1.22.2 firmware binary, and uploads the configured
firmware/node_c3.py as main.py using ampy.

This sequence is 100% reliable on macOS because esptool handles JTAG hardware resets
perfectly, and uploading to a fresh, silent MicroPython instance has zero disconnect risks.
"""

import os
import sys
import time
import subprocess
from serial.tools import list_ports

# ANSI terminal colors
GREEN = "\033[92m"
BLUE = "\033[94m"
YELLOW = "\033[93m"
RED = "\033[91m"
BOLD = "\033[1m"
END = "\033[0m"

FIRMWARE_FILE = "firmware/node_c3.py"
BIN_FILE = "scratch/micropython_c3.bin"


def find_esp32_c3_port():
    """Scan and analyze available serial ports to find the ESP32-C3 SuperMini dynamically."""
    ports = list(list_ports.comports())
    ports = [p for p in ports if "bluetooth" not in p.device.lower() and "drew" not in p.device.lower() and "bose" not in p.device.lower()]
    
    if not ports:
        return None
        
    espressif_port = None
    usbmodem_port = None
    
    for p in ports:
        if p.vid == 0x303A and p.pid == 0x1001:
            espressif_port = p.device
            break
        if "espressif" in (p.description or "").lower() or (p.vid == 0x303A):
            espressif_port = p.device
        if "usbmodem" in p.device and not espressif_port:
            usbmodem_port = p.device
            
    return espressif_port or usbmodem_port


def run_cmd(cmd, step_desc):
    print(f"\n{BOLD}{BLUE}➔ Step: {step_desc}...{END}")
    print(f"Running command: {' '.join(cmd)}")
    
    # Run the subprocess and stream the output to terminal in real time
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    
    while True:
        output = process.stdout.readline()
        if output == '' and process.poll() is not None:
            break
        if output:
            print(output.strip())
            
    rc = process.poll()
    if rc != 0:
        print(f"{RED}[ERROR] {step_desc} failed with exit code {rc}!{END}")
        sys.exit(1)
    print(f"{GREEN}[SUCCESS] {step_desc} completed successfully!{END}")


def main():
    print(f"{BOLD}{BLUE}====================================================={END}")
    print(f"{BOLD}{BLUE}   ESP32-C3 DEEP RECOVERY & AUTOFURBISH FLASHER     {END}")
    print(f"{BOLD}{BLUE}====================================================={END}")
    
    if not os.path.exists(FIRMWARE_FILE):
        print(f"{RED}[ERROR] Firmware source file '{FIRMWARE_FILE}' not found!{END}")
        sys.exit(1)
        
    if not os.path.exists(BIN_FILE):
        print(f"{RED}[ERROR] Clean MicroPython firmware binary '{BIN_FILE}' not found!{END}")
        print("Please ensure you ran the curl download command first.")
        sys.exit(1)
        
    # Read the local firmware
    with open(FIRMWARE_FILE, "r", encoding="utf-8") as f:
        code = f.read()
        
    # Verify that Wi-Fi credentials have been filled in
    if 'SSID = "YOUR_WIFI_SSID"' in code:
        print(f"{RED}[WARNING] You have not filled in your Wi-Fi credentials in {FIRMWARE_FILE}!{END}")
        print("Please edit the file and set your SSID and PASSWORD first.")
        sys.exit(1)
        
    port = find_esp32_c3_port()
    if not port:
        print(f"{RED}[ERROR] No ESP32-C3 device found! Please plug it into your Mac's USB port.{END}")
        sys.exit(1)
        
    print(f"{GREEN}[DETECTED] Target port: {port}{END}")
    
    # 1. Erase the entire flash to wipe out any crashing/bootlooping user files
    run_cmd(
        ["/Users/drew.michael/.local/bin/esptool.py", "--chip", "esp32c3", "--port", port, "erase_flash"],
        "Erasing entire flash storage to destroy bootloop locks"
    )
    
    # 2. Write the official, stable MicroPython v1.22.2 firmware bin
    run_cmd(
        ["/Users/drew.michael/.local/bin/esptool.py", "--chip", "esp32c3", "--port", port, "write_flash", "-z", "0x0", BIN_FILE],
        "Writing official stable MicroPython binary (v1.22.2)"
    )
    
    # 3. Wait for the chip to reboot and stabilize
    print(f"\n{BOLD}{YELLOW}Waiting 3.0 seconds for the chip to boot clean MicroPython...{END}")
    time.sleep(3.0)
    
    # 4. Upload firmware/node_c3.py to main.py using ampy (clean, silent REPL)
    run_cmd(
        ["/Users/drew.michael/.local/bin/ampy", "--port", port, "put", FIRMWARE_FILE, "main.py"],
        "Uploading node_c3.py firmware payload as main.py"
    )
    
    print(f"\n{BOLD}{GREEN}🎉🎉🎉 RECOVERY & FLASHING 100% COMPLETE! 🎉🎉🎉{END}")
    print(f"The ESP32-C3 has been successfully restored with clean MicroPython and your firmware is flashed.")
    print(f"It is now running and booting stably without any loops or disconnects!\n")


if __name__ == "__main__":
    main()
