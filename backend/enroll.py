import cv2
import numpy as np
try:
    import face_recognition
    FACE_RECOGNITION_AVAILABLE = True
except BaseException:
    # Same fix as attendance.py — catch everything, not just ImportError.
    face_recognition = None
    FACE_RECOGNITION_AVAILABLE = False
import pickle
from db_connection import get_connection
from attendance import invalidate_face_cache


def get_face_encoding(frame):
    """Given a raw camera frame (numpy array), return (encoding, error_message)."""
    if not FACE_RECOGNITION_AVAILABLE:
        return None, "face_recognition/dlib is not installed on this machine, so enrollment is unavailable right now."
    rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    face_locations = face_recognition.face_locations(rgb_frame)

    if len(face_locations) == 0:
        return None, "No face detected. Try again."
    if len(face_locations) > 1:
        return None, "Multiple faces detected. Make sure only one person is in frame."

    # num_jitters=5 re-samples the face 5 times with small distortions and averages
    # the result — slower (only matters once, at enrollment), but produces a
    # meaningfully more robust reference encoding than the default of 1.
    encodings = face_recognition.face_encodings(rgb_frame, face_locations, num_jitters=5)
    return encodings[0], None


def save_employee(name, role, created_by="admin", custom_id=None, shift_id=None):
    """Creates the Employees row only. Face encodings are saved separately via
    save_face_data() — one call per enrollment photo.

    If custom_id is given, inserts with that exact EmployeeID (using
    SET IDENTITY_INSERT, since EmployeeID is an IDENTITY column) instead of
    letting SQL Server auto-generate one. Caller is expected to have already
    checked the ID isn't taken via id_is_taken().
    """
    conn = get_connection()
    cursor = conn.cursor()

    # CreatedAt/CreatedBy columns must exist on Employees — see the ALTER TABLE
    # note in the enroll_employee docstring below if you haven't added them yet.
    if custom_id is not None:
        cursor.execute("SET IDENTITY_INSERT Employees ON")
        try:
            cursor.execute(
                "INSERT INTO Employees (EmployeeID, Name, Role, CreatedBy, ShiftID) VALUES (?, ?, ?, ?, ?)",
                custom_id, name, role, created_by, shift_id
            )
            employee_id = custom_id
        finally:
            cursor.execute("SET IDENTITY_INSERT Employees OFF")
    else:
        cursor.execute(
            "INSERT INTO Employees (Name, Role, CreatedBy, ShiftID) OUTPUT INSERTED.EmployeeID VALUES (?, ?, ?, ?)",
            name, role, created_by, shift_id
        )
        employee_id = cursor.fetchone()[0]

    conn.commit()
    conn.close()
    return employee_id


def id_is_taken(employee_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM Employees WHERE EmployeeID = ?", employee_id)
    exists = cursor.fetchone() is not None
    conn.close()
    return exists


def save_face_data(employee_id, encoding, photo_bytes):
    conn = get_connection()
    cursor = conn.cursor()
    encoding_bytes = pickle.dumps(encoding)
    cursor.execute(
        "INSERT INTO FaceData (EmployeeID, FaceEncoding, Photo) VALUES (?, ?, ?)",
        employee_id, encoding_bytes, photo_bytes
    )
    conn.commit()
    conn.close()


def enroll_employee(name, role, photos, created_by="admin", registration_number=None, shift_id=None):
    """
    NEW — this is what the FastAPI /api/enroll endpoint calls.
    Takes a LIST of photo byte-strings (2-3 recommended: front, slight-left,
    slight-right) instead of one. Each valid photo becomes its own FaceData
    row tied to the same employee — load_known_faces() in attendance.py
    already treats every row as an independent comparable encoding, so this
    just means more reference angles to match against, with no changes
    needed on the recognition side.

    registration_number is the raw text from the enrollment form's
    "Registration number" field — e.g. "EMP007", "7", "007". Non-digit
    characters are stripped and the rest is used as the exact EmployeeID.
    If left blank, SQL Server auto-generates the next ID as before.

    REQUIRES this one-time schema change in SSMS before it'll work:
        ALTER TABLE Employees ADD CreatedAt DATETIME DEFAULT GETDATE(), CreatedBy NVARCHAR(50);

    created_by is a plain string for now ("admin") since there's no real
    admin account system yet — swap this out once one exists.
    """
    if not photos:
        return {"success": False, "message": "No photos provided."}

    custom_id = None
    if registration_number:
        digits = "".join(ch for ch in registration_number if ch.isdigit())
        if digits:
            custom_id = int(digits)
            if id_is_taken(custom_id):
                return {"success": False, "message": f"Employee ID {custom_id} is already taken — pick a different registration number."}

    encodings = []
    failed_count = 0

    for photo_bytes in photos:
        np_arr = np.frombuffer(photo_bytes, np.uint8)
        frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
        if frame is None:
            failed_count += 1
            continue

        encoding, error = get_face_encoding(frame)
        if encoding is None:
            failed_count += 1
            continue

        encodings.append((encoding, photo_bytes))

    if not encodings:
        return {"success": False, "message": "No usable face found in any of the photos provided."}

    employee_id = save_employee(name, role, created_by, custom_id, shift_id)
    for encoding, photo_bytes in encodings:
        save_face_data(employee_id, encoding, photo_bytes)

    invalidate_face_cache()  # so camera.html recognizes them immediately, not after the TTL

    message = f"Employee '{name}' enrolled with ID {employee_id} using {len(encodings)} photo(s)"
    if failed_count:
        message += f" ({failed_count} photo(s) skipped — no clear single face found)"

    return {
        "success": True,
        "employee_id": employee_id,
        "photos_used": len(encodings),
        "photos_skipped": failed_count,
        "message": message
    }


# ---- Your original CLI flow, unchanged — still works via: python enroll.py ----
def capture_face():
    cam = cv2.VideoCapture(0)
    print("Look at the camera. Press 's' to capture, 'q' to quit.")
    frame_to_save = None

    while True:
        ret, frame = cam.read()
        if not ret:
            print("Failed to grab frame from camera.")
            break

        cv2.imshow("Enroll - Press 's' to capture", frame)
        key = cv2.waitKey(1) & 0xFF

        if key == ord('s'):
            frame_to_save = frame
            break
        elif key == ord('q'):
            break

    cam.release()
    cv2.destroyAllWindows()
    return frame_to_save


if __name__ == "__main__":
    name = input("Enter employee name: ")
    role = input("Enter employee role: ")

    frame = capture_face()

    if frame is not None:
        success, buffer = cv2.imencode('.jpg', frame)
        result = enroll_employee(name, role, [buffer.tobytes()])
        print(result["message"] if result["success"] else f"Enrollment failed: {result['message']}")
    else:
        print("Enrollment cancelled — no photo captured.")
