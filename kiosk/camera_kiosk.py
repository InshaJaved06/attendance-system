"""
Attendance System — Camera Kiosk (standalone)

Runs on ANY PC with a webcam. Does NOT need Python, face_recognition, dlib,
or SQL Server installed on that machine — it just captures frames and sends
them to your central server's existing /api/detect endpoint, exactly like
camera.html does from a browser. The server does all the actual face
matching and database writing; this script only captures + displays.

First run asks for the server's address (e.g. 192.168.1.50:8000) and saves
it to config.json next to the exe, so you only enter it once per PC.
"""

import os
import sys
import json
import time
import cv2
import requests

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "config.json")

# Same 0.75 scale used in camera.html — full 0.5 was hurting match accuracy
CAPTURE_SCALE = 0.75
JPEG_QUALITY = 85


def load_or_ask_server_url():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r") as f:
                config = json.load(f)
                if config.get("server_url"):
                    return config["server_url"].rstrip("/")
        except Exception:
            pass

    print("First-time setup — enter the attendance server's address.")
    print("Example: 192.168.1.50:8000  (find this on the server PC with 'ipconfig')")
    server_ip = input("Server address: ").strip()
    if not server_ip.startswith("http"):
        server_ip = "http://" + server_ip

    with open(CONFIG_PATH, "w") as f:
        json.dump({"server_url": server_ip}, f)

    print(f"Saved. Future runs will use {server_ip} automatically.")
    print(f"(To change it later, edit or delete {CONFIG_PATH})")
    return server_ip.rstrip("/")


def draw_face(frame, face, scale_x, scale_y):
    loc = face.get("location")
    if not loc:
        return

    top = int(loc["top"] / scale_y)
    right = int(loc["right"] / scale_x)
    bottom = int(loc["bottom"] / scale_y)
    left = int(loc["left"] / scale_x)

    if not face.get("recognized"):
        color = (44, 69, 179)  # red-ish (BGR) — unrecognized
        label = "UNKNOWN"
    elif not face.get("confirmed"):
        color = (30, 186, 247)  # amber (BGR) — recognized, still confirming
        label = f"{face['name'].upper()} - VERIFYING"
    else:
        color = (20, 255, 57)  # green (BGR) — confirmed
        label = face["name"].upper()

    cv2.rectangle(frame, (left, top), (right, bottom), color, 2)
    label_y = max(0, top - 10)
    cv2.putText(frame, label, (left, label_y), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)


def main():
    server_url = load_or_ask_server_url()
    detect_url = f"{server_url}/api/detect"

    print(f"Connecting to {detect_url} ...")
    print("Press 'q' in the camera window to quit.")

    cam = cv2.VideoCapture(0, cv2.CAP_DSHOW)
    if not cam.isOpened():
        print("Could not open the webcam. Is another app using it?")
        input("Press Enter to exit...")
        return

    last_faces = []
    next_scan_time = 0

    while True:
        ret, frame = cam.read()
        if not ret:
            print("Failed to read from camera.")
            break

        now = time.time()

        if now >= next_scan_time:
            small = cv2.resize(frame, None, fx=CAPTURE_SCALE, fy=CAPTURE_SCALE)
            ok, buffer = cv2.imencode('.jpg', small, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])

            if ok:
                try:
                    files = {"photo": ("scan.jpg", buffer.tobytes(), "image/jpeg")}
                    res = requests.post(detect_url, files=files, timeout=5)
                    data = res.json()
                    last_faces = data.get("faces", [])

                    if not last_faces:
                        delay = 0.2
                    else:
                        any_confirmed = any(f.get("confirmed") for f in last_faces)
                        any_verifying = any(f.get("recognized") and not f.get("confirmed") for f in last_faces)
                        delay = 1.2 if any_confirmed else (0.4 if any_verifying else 0.25)

                    for f in last_faces:
                        if f.get("recognized") and f.get("logged"):
                            print(f"[LOGGED] {f['name']} (EmployeeID {f['employee_id']})")

                except requests.exceptions.RequestException as e:
                    print(f"Server unreachable: {e}")
                    delay = 1.0
                    last_faces = []

                next_scan_time = now + delay

        # Draw whatever we last heard from the server on every displayed
        # frame (not just scan frames), so the box doesn't flicker/disappear
        # between scans.
        for face in last_faces:
            draw_face(frame, face, CAPTURE_SCALE, CAPTURE_SCALE)

        cv2.imshow("Attendance Kiosk - Press 'q' to quit", frame)
        if cv2.waitKey(1) & 0xFF == ord('q'):
            break

    cam.release()
    cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
