import cv2
import numpy as np
try:
    import face_recognition
    FACE_RECOGNITION_AVAILABLE = True
except BaseException:
    # dlib isn't installed on this machine. face_recognition_models raises
    # this as a plain RuntimeError (not ImportError), so we catch
    # everything here — a narrower except was letting it slip through and
    # crash the server anyway. Face-recognition endpoints will raise a
    # clear error if actually called, but everything else (RFID checkin
    # included) can still run without it.
    face_recognition = None
    FACE_RECOGNITION_AVAILABLE = False
import pickle
import time
from datetime import datetime, date, timedelta, time as dt_time
from db_connection import get_connection

# Fallback max overtime (minutes/day) used ONLY if HR/Admin hasn't set
# MaxOvertimeMinutes in Policy Settings yet. Once they set it, their value
# is what's actually enforced — this never overrides their choice.
DEFAULT_MAX_OVERTIME_MINUTES = 270  # 4.5 hours

# Anchor date used for all time-only arithmetic below (adding/subtracting
# minutes from a time-of-day, or diffing two times). date.min (0001-01-01)
# used to be used for this, but for any shift ending near midnight,
# subtracting a grace-period offset from it underflows below year 1 and
# crashes with "OverflowError: date value out of range". date(2000, 1, 1)
# gives effectively unlimited headroom in both directions.
_ANCHOR_DATE = date(2000, 1, 1)


# /api/detect gets hit on nearly every animation frame from camera.html's
# pipelined autoScan() loop (no delay between requests — often 30-80/sec).
# load_known_faces() used to open a brand-new raw SQL Server connection on
# EVERY one of those calls, which is what was actually breaking the camera:
# SQL Server Express (or Windows' ephemeral port pool) runs out of room
# after a burst of rapid-fire connections, and every /api/detect after that
# starts 500ing. The employee/face list barely changes frame-to-frame, so
# it's cached here and only re-queried every FACE_CACHE_TTL_SECONDS, or
# immediately after a new enrollment (see invalidate_face_cache() below).
FACE_CACHE_TTL_SECONDS = 20
_face_cache = {"ids": [], "names": [], "encodings": [], "loaded_at": 0.0}


def invalidate_face_cache():
    """Call this right after a successful enrollment so a newly-enrolled
    face is picked up immediately instead of waiting out the TTL."""
    _face_cache["loaded_at"] = 0.0


def load_known_faces(force=False):
    now = time.time()
    if not force and (now - _face_cache["loaded_at"]) < FACE_CACHE_TTL_SECONDS:
        return _face_cache["ids"], _face_cache["names"], _face_cache["encodings"]

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT e.EmployeeID, e.Name, f.FaceEncoding
            FROM Employees e
            JOIN FaceData f ON e.EmployeeID = f.EmployeeID
            WHERE e.IsActive = 1
        """)

        known_ids, known_names, known_encodings = [], [], []
        for row in cursor.fetchall():
            employee_id, name, encoding_bytes = row
            known_ids.append(employee_id)
            known_names.append(name)
            known_encodings.append(pickle.loads(encoding_bytes))
    finally:
        conn.close()

    _face_cache["ids"] = known_ids
    _face_cache["names"] = known_names
    _face_cache["encodings"] = known_encodings
    _face_cache["loaded_at"] = now
    return known_ids, known_names, known_encodings


def time_diff_minutes(time_later, time_earlier):
    if time_later is None or time_earlier is None:
        return 0
    dt_later = datetime.combine(_ANCHOR_DATE, time_later)
    dt_earlier = datetime.combine(_ANCHOR_DATE, time_earlier)
    diff_sec = (dt_later - dt_earlier).total_seconds()
    if diff_sec < 0:
        diff_sec += 24 * 3600
    return int(diff_sec // 60)


def add_minutes_to_time(t, mins):
    if t is None:
        return None
    dt = datetime.combine(_ANCHOR_DATE, t) + timedelta(minutes=mins)
    return dt.time()


def subtract_minutes_from_time(t, mins):
    if t is None:
        return None
    dt = datetime.combine(_ANCHOR_DATE, t) - timedelta(minutes=mins)
    return dt.time()


def get_policy_for_employee(cursor, employee_id, target_date=None):
    """
    Retrieve policy for a specific employee on a target date, integrated with shifts.
    If custom overrides are present in EmployeePolicy, they will override GlobalPolicy.
    If no override exists, returns GlobalPolicy defaults.
    Then, applies start/end times from ShiftCalendar if the employee is assigned to a shift.
    """
    if target_date is None:
        target_date = date.today()

    # Get global policy defaults
    cursor.execute("""
        SELECT TOP 1 OfficeStart, LateGrace, LunchOut, LunchIn, OfficeEnd, EarlyGrace, OvertimeThresholdMinutes, MaxOvertimeMinutes 
        FROM GlobalPolicy ORDER BY PolicyID
    """)
    g_row = cursor.fetchone()
    if g_row:
        global_policy = {
            "OfficeStart": g_row[0],
            "LateGrace": g_row[1],
            "LunchOut": g_row[2],
            "LunchIn": g_row[3],
            "OfficeEnd": g_row[4],
            "EarlyGrace": g_row[5],
            "OvertimeThresholdMinutes": g_row[6],
            "MaxOvertimeMinutes": g_row[7] if g_row[7] is not None else DEFAULT_MAX_OVERTIME_MINUTES
        }
    else:
        global_policy = {
            "OfficeStart": dt_time(9, 0),
            "LateGrace": dt_time(9, 15),
            "LunchOut": dt_time(13, 0),
            "LunchIn": dt_time(13, 30),
            "OfficeEnd": dt_time(17, 0),
            "EarlyGrace": dt_time(16, 45),
            "OvertimeThresholdMinutes": 0,
            "MaxOvertimeMinutes": DEFAULT_MAX_OVERTIME_MINUTES
        }
        
    # Check for employee-specific policy overrides
    cursor.execute("""
        SELECT OfficeStart, LateGrace, LunchOut, LunchIn, OfficeEnd, EarlyGrace, OvertimeThresholdMinutes, MaxOvertimeMinutes 
        FROM EmployeePolicy WHERE EmployeeID = ?
    """, employee_id)
    emp_row = cursor.fetchone()
    
    policy = {}
    keys = ["OfficeStart", "LateGrace", "LunchOut", "LunchIn", "OfficeEnd", "EarlyGrace", "OvertimeThresholdMinutes", "MaxOvertimeMinutes"]
    if emp_row:
        for i, key in enumerate(keys):
            if emp_row[i] is not None:
                policy[key] = emp_row[i]
            else:
                policy[key] = global_policy[key]
    else:
        policy = global_policy.copy()

    # Calculate grace offsets relative to policy OfficeStart / OfficeEnd
    late_grace_offset = time_diff_minutes(policy["LateGrace"], policy["OfficeStart"])
    lunch_out_offset = time_diff_minutes(policy["LunchOut"], policy["OfficeStart"])
    lunch_in_offset = time_diff_minutes(policy["LunchIn"], policy["OfficeStart"])
    early_grace_offset = time_diff_minutes(policy["OfficeEnd"], policy["EarlyGrace"])

    # Query Employee ShiftID
    cursor.execute("SELECT ShiftID FROM Employees WHERE EmployeeID = ?", employee_id)
    emp_shift_row = cursor.fetchone()
    shift_id = emp_shift_row[0] if emp_shift_row else None
    
    shift_calendar_row = None
    if shift_id:
        cursor.execute("""
            SELECT StartTime, EndTime, IsOff, OverTheNight, TotalWorkingHours
            FROM ShiftCalendar
            WHERE ShiftID = ? AND Date = ?
        """, shift_id, target_date)
        shift_calendar_row = cursor.fetchone()

    if shift_calendar_row:
        s_start = shift_calendar_row[0]
        s_end = shift_calendar_row[1]
        is_off = bool(shift_calendar_row[2])
        over_the_night = bool(shift_calendar_row[3])
        
        policy["IsOff"] = is_off
        policy["OverTheNight"] = over_the_night
        
        if s_start:
            policy["OfficeStart"] = s_start
            policy["LateGrace"] = add_minutes_to_time(s_start, late_grace_offset)
            policy["LunchOut"] = add_minutes_to_time(s_start, lunch_out_offset)
            policy["LunchIn"] = add_minutes_to_time(s_start, lunch_in_offset)
        if s_end:
            policy["OfficeEnd"] = s_end
            policy["EarlyGrace"] = subtract_minutes_from_time(s_end, early_grace_offset)
    else:
        policy["IsOff"] = (target_date.weekday() >= 5)
        policy["OverTheNight"] = False

    return policy


def calculateOverallStatus(check_in, lunch_out, lunch_in, check_out, policy):
    """
    Calculate overall status tags as a comma-separated string based on policy grace periods.
    """
    if policy.get("IsOff"):
        if check_in is None:
            return "Off"
        return "Present (Off Day)"
        
    if check_in is None:
        return "Absent"
        
    tags = []
    
    # Check In lateness
    if policy["LateGrace"] is not None and check_in > policy["LateGrace"]:
        tags.append("Late")
        
    # Lunch return lateness
    if lunch_in is not None and policy["LunchIn"] is not None and lunch_in > policy["LunchIn"]:
        tags.append("Late Lunch Return")
        
    # Early departure (checked out before early grace, or has not checked out yet)
    if check_out is None or (policy["EarlyGrace"] is not None and check_out < policy["EarlyGrace"]):
        tags.append("Early")
        
    if not tags:
        return "Present"
    else:
        return ", ".join(tags)


def calculateOvertime(check_in, check_out, log_date, policy):
    """
    Calculates overtime minutes relative to Office End, respecting the threshold.
    Respects shift rest days instead of hardcoded weekends.
    """
    if check_in is None or check_out is None:
        return 0
        
    max_overtime = policy.get("MaxOvertimeMinutes") or DEFAULT_MAX_OVERTIME_MINUTES

    if policy.get("IsOff"):
        dt_in = datetime.combine(_ANCHOR_DATE, check_in)
        dt_out = datetime.combine(_ANCHOR_DATE, check_out)
        diff_sec = (dt_out - dt_in).total_seconds()
        if diff_sec < 0:
            diff_sec += 24 * 3600
        diff_min = int(diff_sec // 60)
        return min(diff_min, max_overtime)
        
    office_end = policy["OfficeEnd"]
    threshold = policy["OvertimeThresholdMinutes"]
    
    dt_out = datetime.combine(_ANCHOR_DATE, check_out)
    dt_end = datetime.combine(_ANCHOR_DATE, office_end)
    
    diff_sec = (dt_out - dt_end).total_seconds()
    if diff_sec < 0 and policy.get("OverTheNight"):
        diff_sec += 24 * 3600
        
    if diff_sec <= 0:
        return 0
        
    diff_min = int(diff_sec // 60)
    if diff_min < threshold:
        return 0
        
    return min(diff_min, max_overtime)


def mark_attendance(employee_id):
    conn = get_connection()
    try:
        _mark_attendance_inner(conn, employee_id)
    finally:
        conn.close()


def _mark_attendance_inner(conn, employee_id):
    cursor = conn.cursor()
    today = date.today()
    
    # 1. First record detection in DetectionLog
    cursor.execute("""
        INSERT INTO DetectionLog (EmployeeID, DetectionTime)
        VALUES (?, ?)
    """, employee_id, datetime.now())
    conn.commit()

    # 2. Get all detections for this employee today, sorted
    cursor.execute("""
        SELECT DetectionTime FROM DetectionLog
        WHERE EmployeeID = ? AND CAST(DetectionTime AS DATE) = ?
        ORDER BY DetectionTime ASC
    """, employee_id, today)
    detections = [r[0].time() for r in cursor.fetchall()]
    
    n = len(detections)
    if n == 1:
        time_in = detections[0]
        lunch_out = None
        lunch_in = None
        time_out = detections[0]
    elif n == 2:
        time_in = detections[0]
        lunch_out = None
        lunch_in = None
        time_out = detections[1]
    elif n == 3:
        time_in = detections[0]
        lunch_out = detections[1]
        lunch_in = None
        time_out = detections[2]
    else: # n >= 4
        time_in = detections[0]
        lunch_out = detections[1]
        lunch_in = detections[2]
        time_out = detections[-1]

    # Remove microseconds for cleaner storage
    time_in = time_in.replace(microsecond=0) if time_in else None
    lunch_out = lunch_out.replace(microsecond=0) if lunch_out else None
    lunch_in = lunch_in.replace(microsecond=0) if lunch_in else None
    time_out = time_out.replace(microsecond=0) if time_out else None

    # Get active policy
    policy = get_policy_for_employee(cursor, employee_id)

    # Calculate status and overtime
    overall_status = calculateOverallStatus(time_in, lunch_out, lunch_in, time_out, policy)
    overtime_min = calculateOvertime(time_in, time_out, today, policy)

    # 3. Insert or Update daily AttendanceLog
    cursor.execute("""
        SELECT LogID FROM AttendanceLog
        WHERE EmployeeID = ? AND LogDate = ?
    """, employee_id, today)
    row = cursor.fetchone()

    # Snapshot of the exact policy values used to compute overall_status above.
    # Stored alongside the record so later, whatever HR changes the policy to
    # afterwards, you can still see what grace period/hours were actually in
    # effect when this specific day's Late/Early tag was decided.
    office_start_used = policy["OfficeStart"]
    late_grace_used = policy["LateGrace"]
    office_end_used = policy["OfficeEnd"]
    early_grace_used = policy["EarlyGrace"]

    if row is None:
        cursor.execute("""
            INSERT INTO AttendanceLog (
                EmployeeID, LogDate, TimeIn, LunchOut, LunchIn, TimeOut, OverallStatus, OvertimeMinutes,
                OfficeStartUsed, LateGraceUsed, OfficeEndUsed, EarlyGraceUsed
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, employee_id, today, time_in, lunch_out, lunch_in, time_out, overall_status, overtime_min,
             office_start_used, late_grace_used, office_end_used, early_grace_used)
        print(f"Daily log inserted for EMP{employee_id}: {time_in} -> {time_out} | Status: {overall_status}")
    else:
        cursor.execute("""
            UPDATE AttendanceLog
            SET TimeIn = ?, LunchOut = ?, LunchIn = ?, TimeOut = ?, OverallStatus = ?, OvertimeMinutes = ?,
                OfficeStartUsed = ?, LateGraceUsed = ?, OfficeEndUsed = ?, EarlyGraceUsed = ?
            WHERE LogID = ?
        """, time_in, lunch_out, lunch_in, time_out, overall_status, overtime_min,
             office_start_used, late_grace_used, office_end_used, early_grace_used, row[0])
        print(f"Daily log updated for EMP{employee_id}: {time_in} -> {time_out} | Status: {overall_status}")

    conn.commit()


# Cooldown state shared across requests so the same face doesn't spam-log
_last_seen = {}
COOLDOWN_SECONDS = 30

# Tracks whichever driver most recently checked in via face — a key scan
# right after gets attributed to this person. Cleared/overwritten by the
# next successful face check-in.
_last_face_checkin = {"employee_id": None, "name": None, "timestamp": 0}
KEY_SCAN_WINDOW_SECONDS = 300  # how long after a face check-in a key scan can still be linked to it

# How many consecutive frames the same person must match before counting as
# "confirmed" (only then does the box turn green / attendance gets logged).
# 1 = confirm immediately on the first match, same as having no gate at all.
CONFIRM_FRAMES = 1
_streak = {}  # employee_id -> consecutive-frame count


def recognize_from_image(image_bytes):
    """
    NEW — this is what the FastAPI /api/detect endpoint calls.
    Takes ONE frame (JPG/PNG bytes) sent from the browser webcam. Detects
    EVERY face in the frame (not just one), matches each against known
    encodings, marks attendance for each recognized person, and returns a
    list of per-face results instead of a single dict.
    """
    if not FACE_RECOGNITION_AVAILABLE:
        raise RuntimeError(
            "face_recognition/dlib is not installed on this machine, so camera "
            "check-in is unavailable right now. RFID check-in still works fine."
        )
    known_ids, known_names, known_encodings = load_known_faces()

    np_arr = np.frombuffer(image_bytes, np.uint8)
    frame = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
    if frame is None:
        return {"faces": [], "message": "Could not read image."}

    rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    # number_of_times_to_upsample=1 catches smaller/farther faces at some CPU cost —
    # worth it since accuracy matters more than raw speed here.
    face_locations = face_recognition.face_locations(rgb_frame, model="hog", number_of_times_to_upsample=1)
    face_encodings = face_recognition.face_encodings(rgb_frame, face_locations)

    if not face_encodings:
        return {"faces": [], "message": "No face detected."}

    if len(known_encodings) == 0:
        return {"faces": [], "message": "No enrolled employees to compare against."}

    results = []
    now = time.time()
    recognized_ids_this_frame = set()

    # Loosened back from an earlier 0.45 (too strict — was causing most real
    # detections to come back "Unknown"). 0.55 is a middle ground between
    # face_recognition's own default (0.6) and the old CLI flow's 0.5.
    MATCH_TOLERANCE = 0.55

    for (top, right, bottom, left), face_encoding in zip(face_locations, face_encodings):
        location = {"top": top, "right": right, "bottom": bottom, "left": left}

        face_distances = face_recognition.face_distance(known_encodings, face_encoding)
        matches = face_recognition.compare_faces(known_encodings, face_encoding, tolerance=MATCH_TOLERANCE)
        best_match_index = face_distances.argmin()

        # Temporary debug line — shows the real distance number in the server
        # terminal for every attempt, so tolerance can be tuned from actual
        # data instead of guesswork. Safe to remove once things are dialed in.
        print(f"[recognize_from_image] best match: {known_names[best_match_index]} "
              f"(EmployeeID {known_ids[best_match_index]}), distance={face_distances[best_match_index]:.4f}, "
              f"tolerance={MATCH_TOLERANCE}")

        if not matches[best_match_index]:
            results.append({"recognized": False, "message": "Face not recognized.", "location": location})
            continue

        employee_id = known_ids[best_match_index]
        name = known_names[best_match_index]
        recognized_ids_this_frame.add(employee_id)

        _streak[employee_id] = _streak.get(employee_id, 0) + 1
        confirmed = _streak[employee_id] >= CONFIRM_FRAMES

        logged = False
        if confirmed and (employee_id not in _last_seen or (now - _last_seen[employee_id]) > COOLDOWN_SECONDS):
            mark_attendance(employee_id)
            _last_seen[employee_id] = now
            logged = True

        if confirmed:
            # Whether or not this particular frame re-logged attendance
            # (cooldown may have skipped it), a confirmed face means this
            # driver is the one standing at the reader right now — so any
            # key tag scanned shortly after should be attributed to them.
            _last_face_checkin["employee_id"] = employee_id
            _last_face_checkin["name"] = name
            _last_face_checkin["timestamp"] = now

        results.append({
            "recognized": True,
            "employee_id": employee_id,
            "name": name,
            "confirmed": confirmed,
            "logged": logged,
            "location": location
        })

    # Anyone known but NOT seen in this frame loses their streak.
    for emp_id in list(_streak.keys()):
        if emp_id not in recognized_ids_this_frame:
            _streak[emp_id] = 0

    return {"faces": results, "face_count": len(results)}


def checkin_by_rfid_tag(tag_id):
    """
    NEW — this is what the FastAPI /api/rfid-checkin endpoint calls.
    Takes ONE scanned tag ID (a string — Invengo tags read back as an EPC
    hex string), looks up which active employee it belongs to, and marks
    attendance through the exact same mark_attendance() path the camera
    flow uses — so RFID scans go through the same cooldown, policy, and
    OverallStatus logic as face detections. No separate attendance rules
    to maintain for a second input source.
    """
    tag_id = (tag_id or "").strip()
    if not tag_id:
        return {"recognized": False, "message": "No tag ID provided."}

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT EmployeeID, Name, IsActive
        FROM Employees
        WHERE RfidTagID = ?
    """, tag_id)
    row = cursor.fetchone()
    conn.close()

    if row is None:
        return {"recognized": False, "message": "Tag not registered to any employee.", "tag_id": tag_id}

    employee_id, name, is_active = row
    if not is_active:
        return {"recognized": False, "message": "Employee account is deactivated.", "tag_id": tag_id, "employee_id": employee_id}

    now = time.time()
    logged = False
    if employee_id not in _last_seen or (now - _last_seen[employee_id]) > COOLDOWN_SECONDS:
        mark_attendance(employee_id)
        _last_seen[employee_id] = now
        logged = True

    return {
        "recognized": True,
        "employee_id": employee_id,
        "name": name,
        "logged": logged,
        "tag_id": tag_id
    }


def log_key_scan(tag_id):
    """
    NEW — call this from a /api/key-scan endpoint. This is for CAR KEYS,
    not driver ID tags — a different tag is picked up by a different
    driver each day, so we can't look up "which employee owns this tag"
    the way checkin_by_rfid_tag() does. Instead, this attributes the scan
    to whichever driver most recently checked in via face (within
    KEY_SCAN_WINDOW_SECONDS), and logs (driver, key tag, time) as its own
    record in KeyScanLog — separate from attendance.
    """
    tag_id = (tag_id or "").strip()
    if not tag_id:
        return {"matched": False, "message": "No tag ID provided."}

    now = time.time()
    employee_id = _last_face_checkin.get("employee_id")
    name = _last_face_checkin.get("name")
    last_ts = _last_face_checkin.get("timestamp", 0)

    if employee_id is None or (now - last_ts) > KEY_SCAN_WINDOW_SECONDS:
        return {
            "matched": False,
            "message": "No recent face check-in found. Please scan your face first, then the key.",
            "tag_id": tag_id
        }

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO KeyScanLog (EmployeeID, KeyTagID, ScanDate, ScanTime)
            VALUES (?, ?, CAST(GETDATE() AS DATE), GETDATE())
        """, employee_id, tag_id)
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        return {"matched": False, "message": f"Database error while logging key scan: {str(e)}", "tag_id": tag_id}

    conn.close()
    return {
        "matched": True,
        "employee_id": employee_id,
        "name": name,
        "key_tag_id": tag_id,
        "scan_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }


# ---- Your original CLI flow, unchanged — still works via: python attendance.py ----
def run_attendance():
    known_ids, known_names, known_encodings = load_known_faces()
    print(f"Loaded {len(known_names)} known employees.")

    cam = cv2.VideoCapture(0, cv2.CAP_DSHOW)

    while True:
        ret, frame = cam.read()
        if not ret:
            break

        rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        face_locations = face_recognition.face_locations(rgb_frame, model="hog")
        face_encodings = face_recognition.face_encodings(rgb_frame, face_locations)

        for (top, right, bottom, left), face_encoding in zip(face_locations, face_encodings):
            matches = face_recognition.compare_faces(known_encodings, face_encoding, tolerance=0.5)
            face_distances = face_recognition.face_distance(known_encodings, face_encoding)
            name = "Unknown"

            if len(face_distances) > 0:
                best_match_index = face_distances.argmin()
                if matches[best_match_index]:
                    name = known_names[best_match_index]
                    employee_id = known_ids[best_match_index]

                    current_time = time.time()
                    if employee_id not in _last_seen or (current_time - _last_seen[employee_id]) > COOLDOWN_SECONDS:
                        mark_attendance(employee_id)
                        _last_seen[employee_id] = current_time

            cv2.rectangle(frame, (left, top), (right, bottom), (0, 255, 0), 2)
            cv2.putText(frame, name, (left, top - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 0), 2)

        cv2.imshow("Attendance System - Press q to quit", frame)
        if cv2.waitKey(1) & 0xFF == ord('q'):
            break

    cam.release()
    cv2.destroyAllWindows()


if __name__ == "__main__":
    run_attendance()
