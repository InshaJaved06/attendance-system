"""
rfid_bridge.py
---------------
Talks to the Invengo XC-RF861 reader directly through XCRFAPI.dll (the same
DLL the official "XCRF-800 Series Reader Demo" software uses internally) and
forwards every tag it reads to your FastAPI attendance backend.

This is the missing piece between "the demo software can read tags" (which
you already proved works) and "a tap on the reader logs real attendance."

WHERE THINGS NEED TO LIVE ON YOUR LAPTOP
    - XCRFAPI.dll must sit in the SAME FOLDER as this script (or on PATH).
      Copy it from: Drive 5/DLL/XCRFAPI.dll
    - sysit.cfg must ALSO sit in the same folder as this script.
      Copy it from: Drive 5/DLL/sysit.cfg
      >>> IMPORTANT: open sysit.cfg in Notepad and change this one line:
              XC_PORT_TYPE =COM
          to:
              XC_PORT_TYPE =TCP
          (XC_HOST_NAME is already set to 192.168.0.210, so leave that as is.)

HOW TO RUN
    1. Set your laptop's Ethernet to the static IP (192.168.0.211) and plug
       into the reader, same as when you used the demo software.
    2. Make sure your FastAPI backend (main.py) is running.
    3. python rfid_bridge.py

WHAT IT DOES, ON LOOP
    Open reader -> ask it to scan -> read back any tag it saw -> POST the
    tag ID to /api/rfid-checkin -> wait a moment -> repeat.

NOTE ON RELIABILITY
    Calling a native Windows DLL through ctypes is sensitive to small
    mismatches (string encoding, struct packing) that don't show up until
    you actually run it on the real machine. If XCOpen() fails or Python
    crashes outright, tell me the exact error/return code and I'll adjust
    the signatures below — this is expected to need one or two rounds of
    troubleshooting on the actual hardware, not a sign anything is wrong
    with the overall plan.
"""

import ctypes
from ctypes import wintypes
import os
import time
import requests

# ---- Settings you may need to tweak ----
DLL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "XCRFAPI.dll")
CFG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sysit.cfg")
CFG_ITEM = "XCRF-800 Series Reader"   # matches the [section name] in sysit.cfg
ANTENNA_NO = 4                        # matches whichever RF port you plugged into (you're using RF4)
API_URL = "http://127.0.0.1:8000/api/key-scan"  # your FastAPI backend's checkin route
POLL_DELAY_SECONDS = 1.0              # pause between read attempts, so we're not hammering the reader

# ---- Load the DLL and describe each function's signature to ctypes ----
xcrf = ctypes.WinDLL(DLL_PATH)

# int __stdcall XCOpen(HANDLE &hCom, LPCTSTR lsCfgFile, LPCTSTR lsCfgItem)
xcrf.XCOpen.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.LPCSTR, wintypes.LPCSTR]
xcrf.XCOpen.restype = ctypes.c_int

# int __stdcall XCClose(HANDLE &hCom)
xcrf.XCClose.argtypes = [ctypes.POINTER(wintypes.HANDLE)]
xcrf.XCClose.restype = ctypes.c_int

# int __stdcall XCIdentifyEpcCode(HANDLE hCom, unsigned char ucAntenna, unsigned char ucScanTimes, unsigned char isDoAffirm)
xcrf.XCIdentifyEpcCode.argtypes = [wintypes.HANDLE, ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ubyte]
xcrf.XCIdentifyEpcCode.restype = ctypes.c_int

# int __stdcall XCEpcCodeReport(HANDLE hCom, unsigned char *pEpcCode)
xcrf.XCEpcCodeReport.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_ubyte * 30)]
xcrf.XCEpcCodeReport.restype = ctypes.c_int


def send_checkin(tag_id: str):
    """POSTs one scanned tag to the attendance API and prints what happened.
    Handles both response shapes: /api/rfid-checkin uses "recognized", while
    /api/key-scan (which API_URL points to now) uses "matched" instead."""
    try:
        resp = requests.post(API_URL, params={"tag_id": tag_id}, timeout=5)
        data = resp.json()
        if data.get("recognized"):
            status = "LOGGED" if data.get("logged") else "seen (cooldown, not re-logged)"
            print(f"  -> {data.get('name')} (EmployeeID {data.get('employee_id')}) — {status}")
        elif data.get("matched"):
            print(f"  -> {data.get('name')} (EmployeeID {data.get('employee_id')}) "
                  f"took key {data.get('key_tag_id')} at {data.get('scan_time')}")
        else:
            print(f"  -> Not matched: {data.get('message', data)}")
    except Exception as e:
        print(f"  -> Could not reach API ({API_URL}): {e}")


def main():
    # Explicitly start the handle as INVALID_HANDLE_VALUE (-1 as an unsigned
    # pointer) instead of Python's default zero-init — the DLL treats a
    # zero/uninitialized handle as "already open" (error -10, ERROR_PORT_OPENED),
    # which is what caused the previous failed attempt.
    h_com = wintypes.HANDLE(ctypes.c_void_p(-1).value)

    print(f"Connecting to reader via {CFG_FILE} ...")
    result = xcrf.XCOpen(ctypes.byref(h_com), CFG_FILE.encode(), CFG_ITEM.encode())
    # 1 = success, 0 = failed, 2 = config file not found/unreadable, 3 = already open
    if result != 1:
        print(f"XCOpen failed (return code {result}). "
              f"1=would mean success; 0=connection failed; 2=sysit.cfg not found/bad; 3=already open.")
        return
    print("Connected! Reading tags — bring a tag near the antenna. Ctrl+C to stop.")

    seen_this_pass = set()
    try:
        while True:
            # Ask the reader to scan once. ucScanTimes=1 matches exactly what
            # the official demo software sends (confirmed from its source).
            xcrf.XCIdentifyEpcCode(h_com, ANTENNA_NO, 1, 1)
            time.sleep(0.8)  # more headroom over TCP than the demo's 300ms (serial is faster than network)

            # Poll for the report a few times — a single check right after
            # the identify call may be too early if the reader is still
            # processing, especially over a network connection.
            res = 0
            buf = (ctypes.c_ubyte * 30)()
            for _attempt in range(5):
                res = xcrf.XCEpcCodeReport(h_com, ctypes.byref(buf))
                if res == 1:
                    break
                time.sleep(0.2)

            if res == 1:
                epc_bytes = bytes(buf[5:17])          # 12-byte EPC, same offset the demo app uses
                tag_id = epc_bytes.hex()
                if tag_id not in seen_this_pass:
                    print(f"Tag read: {tag_id}")
                    send_checkin(tag_id)
                    seen_this_pass.add(tag_id)
            else:
                # No tag in range this pass — clear the recent-seen set so a
                # tag that comes back later gets logged again next time it appears.
                seen_this_pass.clear()
                print(f"  (listening... no tag seen this pass, res={res})")

            time.sleep(POLL_DELAY_SECONDS)
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        xcrf.XCClose(ctypes.byref(h_com))
        print("Disconnected.")


if __name__ == "__main__":
    main()
