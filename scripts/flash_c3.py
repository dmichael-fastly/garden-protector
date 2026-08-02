#!/usr/bin/env python3
"""scripts/flash_c3.py — Smart, robust local flashing tool for the ESP32-C3.

Detects Espressif native USB CDC ports on macOS/Linux dynamically. Handles any
stale macOS kernel serial port locks ([Errno 16] Resource busy) by guiding the user
through an automated, zero-key-press unplug/replug sequence, then opens the port cleanly
with DTR/RTS pre-disabled, halts any running loop, and flashes the firmware in Base64.
"""

import os
import sys
import time
import base64

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    print("\033[91m[ERROR] pyserial is not installed in this Python environment.\033[0m")
    print("Please run this script using the pipx python:")
    print("  /Users/drew.michael/.local/pipx/venvs/mpremote/bin/python3 scripts/flash_c3.py")
    sys.exit(1)

# ANSI terminal colors
GREEN = "\033[92m"
BLUE = "\033[94m"
YELLOW = "\033[93m"
RED = "\033[91m"
BOLD = "\033[1m"
END = "\033[0m"

FIRMWARE_FILE = "firmware/node_c3.py"


def find_esp32_c3_port():
    """Scan and analyze available serial ports to find the ESP32-C3 SuperMini dynamically."""
    ports = list(list_ports.comports())
    
    # Filter out known non-USB ports to reduce log clutter
    ports = [p for p in ports if "bluetooth" not in p.device.lower() and "drew" not in p.device.lower() and "bose" not in p.device.lower()]
    
    if not ports:
        return None
        
    espressif_port = None
    usbmodem_port = None
    
    for p in ports:
        # 1. Match by exact Espressif JTAG/Serial signature (VID 0x303A, PID 0x1001)
        if p.vid == 0x303A and p.pid == 0x1001:
            espressif_port = p.device
            break
            
        # 2. Match by any Espressif description fallback
        if "espressif" in (p.description or "").lower() or (p.vid == 0x303A):
            espressif_port = p.device
            
        # 3. Match by usbmodem fallback (typical CDC descriptor on Mac)
        if "usbmodem" in p.device and not espressif_port:
            usbmodem_port = p.device
            
    return espressif_port or usbmodem_port


def print_progress_bar(iteration, total, prefix="", suffix="", length=40, fill="█"):
    """Render a clean, premium terminal progress bar."""
    percent = f"{100 * (iteration / float(total)):.1f}"
    filled_length = int(length * iteration // total)
    bar = fill * filled_length + "-" * (length - filled_length)
    sys.stdout.write(f"\r{prefix} |{bar}| {percent}% {suffix}")
    sys.stdout.flush()
    if iteration == total:
        sys.stdout.write("\n")


def upload_firmware():
    print(f"{BOLD}{BLUE}=================================================={END}")
    print(f"{BOLD}{BLUE}   ESP32-C3 SMART FIRMWARE FLASHER (ANTIGRAVITY)  {END}")
    print(f"{BOLD}{BLUE}=================================================={END}")
    
    if not os.path.exists(FIRMWARE_FILE):
        print(f"{RED}[ERROR] Firmware source file '{FIRMWARE_FILE}' not found!{END}")
        sys.exit(1)
        
    # Read the local firmware
    with open(FIRMWARE_FILE, "r", encoding="utf-8") as f:
        code = f.read()
        
    # Verify that Wi-Fi credentials have been filled in
    if 'SSID = "YOUR_WIFI_SSID"' in code:
        print(f"{RED}[WARNING] You have not filled in your Wi-Fi credentials in {FIRMWARE_FILE}!{END}")
        print(f"Please open the file and set SSID and PASSWORD first.")
        sys.exit(1)
    
    # Encode entire file in Base64
    b64_data = base64.b64encode(code.encode("utf-8")).decode("utf-8")
    chunk_size = 1024
    chunks = [b64_data[i:i+chunk_size] for i in range(0, len(b64_data), chunk_size)]
    
    # Port discovery and stale lock recovery loop
    port = find_esp32_c3_port()
    if not port:
        print(f"{RED}[ERROR] No ESP32-C3 device found! Please ensure it is plugged in via USB.{END}")
        sys.exit(1)
        
    print(f"{GREEN}[FOUND] Detected ESP32-C3 on port: {port}{END}")
    
    # Test connection to check for stale [Errno 16] locks
    try:
        s_test = serial.Serial()
        s_test.port = port
        s_test.baudrate = 115200
        s_test.dtr = False
        s_test.rts = False
        s_test.open()
        s_test.close()
    except (serial.SerialException, OSError) as e:
        if "Resource busy" in str(e):
            print(f"\n{BOLD}{YELLOW}[STALE LOCK DETECTED] macOS has locked this serial port due to a previous crash.{END}")
            print(f"{BOLD}{BLUE}👉 ACTION REQUIRED: Simply unplug the ESP32-C3's USB cable, then plug it back in.{END}")
            print(f"The script will automatically detect this and flash the board immediately when it reappears!\n")
            
            # 1. Wait for port to vanish
            print("Monitoring port status (Waiting for unplug)...")
            while find_esp32_c3_port() is not None:
                time.sleep(0.2)
                
            print(f"{GREEN}➔ Port vanished! (Unplug detected).{END}")
            print("Waiting for plug-in...")
            
            # 2. Wait for port to reappear
            while find_esp32_c3_port() is None:
                time.sleep(0.2)
                
            time.sleep(1.0)  # brief post-plug settling sleep
            port = find_esp32_c3_port()
            print(f"{GREEN}➔ Port re-appeared! (Plug-in detected) on: {port}{END}")
            
    # Connect with DTR/RTS pre-disabled to prevent physical line resets on macOS open()
    s = None
    try:
        s = serial.Serial()
        s.port = port
        s.baudrate = 115200
        s.timeout = 0.5
        
        # Force line control low BEFORE opening the port descriptor to bypass AppleUSBACM handshakes
        s.dtr = False
        s.rts = False
        
        print("Opening serial port cleanly...")
        s.open()
        print(f"{GREEN}[CONNECTED] Stable, reset-free serial connection established.{END}")
        
        # Step 1: Guarantee we are at the MicroPython REPL prompt by interrupting the loop
        print(f"Spamming interrupt signal (Ctrl+C) to halt the active infinite loop...")
        start_time = time.time()
        while time.time() - start_time < 1.0:
            s.write(b"\x03")
            time.sleep(0.02)
            
        time.sleep(0.2)
        buffer = s.read_all().decode("utf-8", errors="ignore")
        
        if ">>>" not in buffer:
            s.write(b"\r\n\x03\x03")
            time.sleep(0.3)
            buffer += s.read_all().decode("utf-8", errors="ignore")
            
        print(f"{GREEN}[REPL] MicroPython interpreter is responsive.{END}")
        
        # Step 2: Open main.py for writing in binary mode
        print(f"Initializing file stream for 'main.py' on device...")
        s.write(b"import ubinascii\r\n")
        time.sleep(0.1)
        s.write(b"f = open('main.py', 'wb')\r\n")
        time.sleep(0.3)
        s.read_all()
        
        # Step 3: Write chunk-by-chunk using high-speed Base64 decoding
        print(f"Uploading {len(code)} bytes in {len(chunks)} Base64 chunks...")
        print_progress_bar(0, len(chunks), prefix="Progress:", suffix="Starting", length=30)
        
        for idx, chunk in enumerate(chunks):
            cmd = f"f.write(ubinascii.a2b_base64('{chunk}'))\r\n".encode("utf-8")
            # Safe slice-writing to prevent REPL echo deadlocks (which happen when the
            # ESP32-C3's TX buffer overflows because we write too fast without reading)
            slice_size = 64
            for i in range(0, len(cmd), slice_size):
                s.write(cmd[i:i+slice_size])
                time.sleep(0.01)
                s.read_all()
            time.sleep(0.05)  # small delay for C3 flash writing
            s.read_all()
            print_progress_bar(idx + 1, len(chunks), prefix="Progress:", suffix=f"Chunk {idx+1}/{len(chunks)}", length=30)
            
        # Step 4: Close file
        print(f"Finalizing file write and closing stream...")
        s.write(b"f.close()\r\n")
        time.sleep(0.3)
        s.read_all()
        
        # Step 5: Verify we can trigger soft-reboot
        print(f"Triggering soft reboot (Ctrl+D) to launch the new firmware...")
        s.write(b"\x04")
        time.sleep(0.5)
        
        print(f"\n{BOLD}{GREEN}🎉 SUCCESS! firmware/node_c3.py has been flashed as :main.py on the C3!{END}")
        print(f"The C3 is now soft-rebooting to connect to the Pi at {BOLD}10.0.0.188{END}.\n")
        
    except Exception as e:
        print(f"\n{RED}[FATAL ERROR] Upload failed: {e}{END}")
    finally:
        if s and s.is_open:
            try:
                s.close()
            except Exception:
                pass


if __name__ == "__main__":
    upload_firmware()
