from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from datetime import date, datetime, timedelta
from collections import defaultdict

from db_connection import get_connection
from enroll import enroll_employee
from attendance import recognize_from_image, checkin_by_rfid_tag, log_key_scan, DEFAULT_MAX_OVERTIME_MINUTES

app = FastAPI(title="Attendance System API")

# "Present" now means a full workday completed, not just "showed up once."
# Someone with a TimeIn but who hasn't reached this many hours yet (whether
# still clocked in or their day ended early) shows as Absent, per your
# supervisor's requirement — no separate "In Progress" status.
# Lowered from 7 to 2 for easier testing (quick in/out test scans won't hit
# 7 real hours) — bump this back up before going live with real shifts.
PRESENT_THRESHOLD_HOURS = 2


def hours_worked(time_in, time_out):
    """
    TimeIn/TimeOut come back from SQL Server as datetime.time objects (no
    date attached), so combine both with the same arbitrary date to get a
    subtractable duration. Returns 0 if either is missing.
    """
    if time_in is None or time_out is None:
        return 0.0
    dt_in = datetime.combine(date.min, time_in)
    dt_out = datetime.combine(date.min, time_out)
    return max(0.0, (dt_out - dt_in).total_seconds() / 3600)


def is_present_by_hours(time_in, time_out):
    return hours_worked(time_in, time_out) >= PRESENT_THRESHOLD_HOURS


def compute_expected_hours(office_start: str, office_end: str):
    """
    The SCHEDULED shift length (not actual hours worked), derived from an
    employee's effective office_start/office_end at the moment this is
    called — their own EmployeePolicy override if HR set one, otherwise the
    GlobalPolicy default. Because it's always computed fresh from whatever
    is currently saved, changing either time immediately changes this value
    the next time it's read (e.g. HR moves an intern's OfficeEnd from 17:00
    to 16:00 with an 08:00 start -> this recalculates from 9h to 8h).
    """
    if not office_start or not office_end:
        return None
    try:
        t_start = datetime.strptime(str(office_start)[:5], "%H:%M")
        t_end = datetime.strptime(str(office_end)[:5], "%H:%M")
        diff_hours = (t_end - t_start).total_seconds() / 3600
        if diff_hours <= 0:
            diff_hours += 24  # shift crosses midnight
        return round(diff_hours, 2)
    except (ValueError, TypeError):
        return None


def format_expected_hours(hours):
    if hours is None:
        return "—"
    total_minutes = round(hours * 60)
    h, m = divmod(total_minutes, 60)
    return f"{h}h {m}m"


def get_effective_policies(cursor, employee_ids):
    """
    Bulk-resolves the policy actually in effect for each employee ID given:
    their EmployeePolicy override where one exists, falling back to the
    single GlobalPolicy row otherwise. One extra query total, regardless of
    how many employee IDs are passed in.
    """
    cursor.execute("""
        SELECT TOP 1 OfficeStart, LateGrace, OfficeEnd, EarlyGrace
        FROM GlobalPolicy ORDER BY PolicyID
    """)
    g_row = cursor.fetchone()
    global_defaults = {
        "office_start": str(g_row[0])[:5] if g_row and g_row[0] else "09:00",
        "late_grace": str(g_row[1])[:5] if g_row and g_row[1] else "09:15",
        "office_end": str(g_row[2])[:5] if g_row and g_row[2] else "17:00",
        "early_grace": str(g_row[3])[:5] if g_row and g_row[3] else "16:45",
    }

    overrides = {}
    employee_ids = list(employee_ids)
    if employee_ids:
        placeholders = ",".join("?" for _ in employee_ids)
        cursor.execute(f"""
            SELECT EmployeeID, OfficeStart, LateGrace, OfficeEnd, EarlyGrace
            FROM EmployeePolicy WHERE EmployeeID IN ({placeholders})
        """, *employee_ids)
        for r in cursor.fetchall():
            overrides[r[0]] = {
                "office_start": str(r[1])[:5] if r[1] else None,
                "late_grace": str(r[2])[:5] if r[2] else None,
                "office_end": str(r[3])[:5] if r[3] else None,
                "early_grace": str(r[4])[:5] if r[4] else None,
            }

    result = {}
    for emp_id in employee_ids:
        ov = overrides.get(emp_id, {})
        result[emp_id] = {
            "office_start": ov.get("office_start") or global_defaults["office_start"],
            "late_grace": ov.get("late_grace") or global_defaults["late_grace"],
            "office_end": ov.get("office_end") or global_defaults["office_end"],
            "early_grace": ov.get("early_grace") or global_defaults["early_grace"],
            "is_override": emp_id in overrides,
        }
    return result

# Lets the frontend pages call this API. Kept permissive since everything now
# runs from the same origin anyway, but harmless to leave in.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.post("/api/enroll")
async def api_enroll(
    name: str = Form(...),
    role: str = Form(...),
    photos: list[UploadFile] = File(...),
    created_by: str = Form("admin"),
    registration_number: str = Form(None),
    shift_id: int = Form(None)
):
    """Called from an enrollment page: form fields + 2-3 photos of the new employee
    (front, slight-left, slight-right recommended for better match accuracy).
    registration_number is optional — if given, becomes the exact EmployeeID
    instead of relying on SQL Server's auto-increment."""
    photo_bytes_list = [await p.read() for p in photos]
    result = enroll_employee(name, role, photo_bytes_list, created_by, registration_number, shift_id)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@app.post("/api/detect")
async def api_detect(photo: UploadFile = File(...)):
    """Called repeatedly from the camera page: one frame in, recognition result out."""
    photo_bytes = await photo.read()
    return recognize_from_image(photo_bytes)


@app.post("/api/rfid-checkin")
async def api_rfid_checkin(request: Request, tag_id: str = Query(None)):
    """Called by the RFID reader (via Invengo ConneXtion's HTTP Post feature,
    or our own bridge script once the SDK is sorted). Accepts the tag ID as
    a query param (?tag_id=...), a form field, or raw JSON body — whichever
    turns out to be easiest to configure on the reader side, so this doesn't
    need to change later once that's settled."""
    if not tag_id:
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            body = await request.json()
            tag_id = body.get("tag_id") or body.get("epc") or body.get("EPC")
        else:
            form = await request.form()
            tag_id = form.get("tag_id") or form.get("epc") or form.get("EPC")

    return checkin_by_rfid_tag(tag_id)


@app.post("/api/key-scan")
async def api_key_scan(request: Request, tag_id: str = Query(None)):
    """Called when a driver scans a CAR KEY's RFID tag (not their own ID tag).
    Gets attributed to whichever driver most recently checked in via face —
    see log_key_scan() for that logic. Same flexible tag_id parsing as
    /api/rfid-checkin (query param, form field, or JSON body)."""
    if not tag_id:
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            body = await request.json()
            tag_id = body.get("tag_id") or body.get("epc") or body.get("EPC")
        else:
            form = await request.form()
            tag_id = form.get("tag_id") or form.get("epc") or form.get("EPC")

    return log_key_scan(tag_id)


@app.get("/api/key-scan-log")
def get_key_scan_log(date: str = Query(None)):
    """Returns the driver + key + time table for the given date (defaults to
    today) — this is what the new frontend table displays."""
    conn = get_connection()
    cursor = conn.cursor()
    if date:
        cursor.execute("""
            SELECT k.LogID, k.EmployeeID, e.Name, k.KeyTagID, k.ScanTime
            FROM KeyScanLog k
            JOIN Employees e ON e.EmployeeID = k.EmployeeID
            WHERE k.ScanDate = ?
            ORDER BY k.ScanTime DESC
        """, date)
    else:
        cursor.execute("""
            SELECT k.LogID, k.EmployeeID, e.Name, k.KeyTagID, k.ScanTime
            FROM KeyScanLog k
            JOIN Employees e ON e.EmployeeID = k.EmployeeID
            WHERE k.ScanDate = CAST(GETDATE() AS DATE)
            ORDER BY k.ScanTime DESC
        """)
    rows = cursor.fetchall()
    conn.close()

    return {
        "logs": [
            {
                "log_id": r[0],
                "employee_id": r[1],
                "name": r[2],
                "key_tag_id": r[3],
                "scan_time": r[4].strftime("%Y-%m-%d %H:%M:%S") if r[4] else None
            }
            for r in rows
        ]
    }


@app.get("/api/login/{employee_id}")
def api_login(employee_id: int):
    """
    NOTE: your Employees table currently has no Password column, so this
    just confirms the ID exists and returns their profile. If you want real
    password-protected login, add a Password column to Employees and I can
    extend this to check it.
    """
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT e.EmployeeID, e.Name, e.Role, e.IsActive, e.ShiftID, s.Title
        FROM Employees e
        LEFT JOIN Shifts s ON e.ShiftID = s.ShiftID
        WHERE e.EmployeeID = ?
    """, employee_id)
    row = cursor.fetchone()
    conn.close()

    if row is None:
        raise HTTPException(status_code=404, detail="Employee not found")

    if not row.IsActive:
        raise HTTPException(status_code=403, detail="Employee account is deactivated")

    return {
        "employee_id": row.EmployeeID,
        "name": row.Name,
        "role": row.Role,
        "shift_id": row.ShiftID,
        "shift_title": row.Title if row.Title else None,
    }


@app.get("/api/login-by-name/{name}")
def api_login_by_name(name: str):
    """Used by the Admin/HR login flow so HR staff can type their name
    (e.g. 'hr-01') instead of needing to remember their numeric EmployeeID.
    Same caveat as api_login above — no password, just confirms a match exists."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT TOP 1 e.EmployeeID, e.Name, e.Role, e.IsActive, e.ShiftID, s.Title
        FROM Employees e
        LEFT JOIN Shifts s ON e.ShiftID = s.ShiftID
        WHERE LOWER(e.Name) = LOWER(?) ORDER BY e.EmployeeID
        """,
        name
    )
    row = cursor.fetchone()
    conn.close()

    if row is None:
        raise HTTPException(status_code=404, detail="No employee found with that name")

    if not row.IsActive:
        raise HTTPException(status_code=403, detail="Account is deactivated")

    return {
        "employee_id": row.EmployeeID,
        "name": row.Name,
        "role": row.Role,
        "shift_id": row.ShiftID,
        "shift_title": row.Title if row.Title else None,
    }


@app.get("/api/dashboard/{employee_id}")
def api_dashboard(employee_id: int, date_str: str = Query(None, alias="date")):
    """Feeds dashboard.html: today's or selected date's time in/out plus detection timestamps."""
    conn = get_connection()
    cursor = conn.cursor()
    
    if date_str:
        try:
            from datetime import datetime
            target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            target_date = date.today()
    else:
        target_date = date.today()

    cursor.execute("SELECT CreatedBy FROM Employees WHERE EmployeeID = ?", employee_id)
    emp_row = cursor.fetchone()
    created_by = emp_row[0] if emp_row else None

    cursor.execute("""
        SELECT TimeIn, TimeOut FROM AttendanceLog
        WHERE EmployeeID = ? AND LogDate = ?
    """, employee_id, target_date)
    today_row = cursor.fetchone()

    cursor.execute("""
        SELECT DetectionTime FROM DetectionLog
        WHERE EmployeeID = ? AND CAST(DetectionTime AS DATE) = ?
        ORDER BY DetectionTime ASC
    """, employee_id, target_date)
    detections = [r.DetectionTime.strftime("%H:%M:%S") for r in cursor.fetchall()]

    conn.close()

    return {
        "employee_id": employee_id,
        "time_in": str(today_row.TimeIn) if today_row else None,
        "time_out": str(today_row.TimeOut) if today_row else None,
        "detections_today": len(detections),
        "detections": detections,
        "created_by": created_by,
    }


@app.get("/api/admin/employees")
def api_admin_employees(include_inactive: bool = Query(False), admin_name: str = Query(None)):
    """Feeds admin-employees.html: every employee plus today's status."""
    conn = get_connection()
    cursor = conn.cursor()
    today = date.today()

    query = """
        SELECT e.EmployeeID, e.Name, e.Role, e.IsActive, a.TimeIn, a.TimeOut, e.ShiftID, s.Title
        FROM Employees e
        LEFT JOIN AttendanceLog a ON e.EmployeeID = a.EmployeeID AND a.LogDate = ?
        LEFT JOIN Shifts s ON e.ShiftID = s.ShiftID
    """
    params = [today]
    conditions = []

    # 1. Soft-delete filter
    if not include_inactive:
        conditions.append("e.IsActive = 1")

    # 2. HR enrollment visibility filter
    if admin_name:
        admin_name_clean = admin_name.strip().lower()
        if admin_name_clean != "admin":
            conditions.append("LOWER(e.CreatedBy) = ?")
            params.append(admin_name_clean)

    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    query += """
        ORDER BY 
            CASE 
                WHEN LOWER(e.Name) = 'admin' 
                     OR LOWER(e.Name) LIKE 'hr-%' 
                     OR (e.Role IS NOT NULL AND (LOWER(e.Role) LIKE '%hr%' OR LOWER(e.Role) LIKE '%admin%')) THEN 1 
                ELSE 0 
            END ASC,
            e.Name ASC
    """
    cursor.execute(query, *params)
    rows = cursor.fetchall()
    conn.close()

    employees = []
    present_count = 0
    arrival_minutes = []

    for r in rows:
        is_present = is_present_by_hours(r[4], r[5])
        if is_present:
            present_count += 1
            arrival_minutes.append(r[4].hour * 60 + r[4].minute)

        employees.append({
            "employee_id": r[0],
            "name": r[1],
            "role": r[2],
            "is_active": int(r[3]),
            "status": "present" if is_present else "absent",
            "time_in": str(r[4]) if r[4] else None,
            "time_out": str(r[5]) if r[5] else None,
            "shift_id": r[6],
            "shift_title": r[7] if r[7] else "None",
        })

    avg_arrival = None
    if arrival_minutes:
        avg = sum(arrival_minutes) // len(arrival_minutes)
        avg_arrival = f"{avg // 60:02d}:{avg % 60:02d}"

    return {
        "employees": employees,
        "total": len(employees),
        "present_today": present_count,
        "absent_today": len(employees) - present_count,
        "avg_arrival_today": avg_arrival,
    }


@app.get("/api/admin/detections/{employee_id}")
def api_admin_detections(employee_id: int):
    """Feeds admin-detection-log.html: full detection history for one employee."""
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT EmployeeID, Name, Role FROM Employees WHERE EmployeeID = ?", employee_id)
    emp_row = cursor.fetchone()
    if emp_row is None:
        conn.close()
        raise HTTPException(status_code=404, detail="Employee not found")

    cursor.execute("""
        SELECT DetectionTime FROM DetectionLog
        WHERE EmployeeID = ?
        ORDER BY DetectionTime ASC
    """, employee_id)
    rows = cursor.fetchall()
    conn.close()

    detections = [
        {"date": r.DetectionTime.strftime("%Y-%m-%d"), "time": r.DetectionTime.strftime("%H:%M:%S")}
        for r in rows
    ]

    return {
        "employee_id": emp_row.EmployeeID,
        "name": emp_row.Name,
        "role": emp_row.Role,
        "total_detections": len(detections),
        "first_seen": detections[0]["time"] if detections else None,
        "last_seen": detections[-1]["time"] if detections else None,
        "detections": detections,
    }


@app.get("/api/admin/analytics")
def api_admin_analytics(admin_name: str = Query(None)):
    """
    Feeds admin-analytics.html — the stat cards only, using real data.
    The 7-day bar chart, status donut, 14-day trend, and leaderboard are NOT
    wired yet: they need "late" thresholds and longer history queries this
    schema doesn't define yet. Frontend keeps its mock data for those until
    that's built.
    """
    conn = get_connection()
    cursor = conn.cursor()
    today = date.today()

    emp_query = "SELECT COUNT(*) FROM Employees WHERE IsActive = 1"
    emp_params = []
    if admin_name:
        admin_name_clean = admin_name.strip().lower()
        if admin_name_clean != "admin":
            emp_query += " AND LOWER(CreatedBy) = ?"
            emp_params.append(admin_name_clean)

    cursor.execute(emp_query, *emp_params)
    total_employees = cursor.fetchone()[0] or 0

    log_query = """
        SELECT a.TimeIn, a.TimeOut FROM AttendanceLog a
        JOIN Employees e ON a.EmployeeID = e.EmployeeID
        WHERE a.LogDate = ? AND e.IsActive = 1
    """
    log_params = [today]
    if admin_name:
        admin_name_clean = admin_name.strip().lower()
        if admin_name_clean != "admin":
            log_query += " AND LOWER(e.CreatedBy) = ?"
            log_params.append(admin_name_clean)

    cursor.execute(log_query, *log_params)
    today_rows = cursor.fetchall()
    present_today = sum(1 for r in today_rows if is_present_by_hours(r.TimeIn, r.TimeOut))

    avg_arrival = None
    if today_rows:
        mins = [r.TimeIn.hour * 60 + r.TimeIn.minute for r in today_rows if r.TimeIn]
        if mins:
            avg = sum(mins) // len(mins)
            avg_arrival = f"{avg // 60:02d}:{avg % 60:02d}"

    det_query = """
        SELECT COUNT(*) FROM DetectionLog d
        JOIN Employees e ON d.EmployeeID = e.EmployeeID
        WHERE CAST(d.DetectionTime AS DATE) = ?
    """
    det_params = [today]
    if admin_name:
        admin_name_clean = admin_name.strip().lower()
        if admin_name_clean != "admin":
            det_query += " AND LOWER(e.CreatedBy) = ?"
            det_params.append(admin_name_clean)

    cursor.execute(det_query, *det_params)
    detections_today = cursor.fetchone()[0] or 0

    conn.close()

    return {
        "total_employees": total_employees,
        "present_today": present_today,
        "absent_today": max(0, total_employees - present_today),
        "avg_arrival_today": avg_arrival,
        "detections_today": detections_today,
    }


# ============ Admin endpoints ============

@app.patch("/api/employees/{employee_id}/deactivate")
def deactivate_employee(employee_id: int, admin_name: str = Query(...)):
    """Soft-deletes (deactivates) an employee by setting IsActive = 0, restricted to authorized admin/HR."""
    admin_name_clean = admin_name.strip().lower()
    if admin_name_clean != "admin" and not admin_name_clean.startswith("hr-"):
        raise HTTPException(status_code=403, detail="Unauthorized: Only admin or HR accounts can deactivate employees.")

    conn = get_connection()
    cursor = conn.cursor()

    # Check if employee exists
    cursor.execute("SELECT Name, CreatedBy FROM Employees WHERE EmployeeID = ?", employee_id)
    emp_row = cursor.fetchone()
    if emp_row is None:
        conn.close()
        raise HTTPException(status_code=404, detail="Employee not found")

    emp_name, created_by = emp_row

    # Enforce HR isolation: non-admin HR accounts can only deactivate their own enrolled employees
    if admin_name_clean != "admin" and created_by and created_by.strip().lower() != admin_name_clean:
        conn.close()
        raise HTTPException(status_code=403, detail="Unauthorized: You can only deactivate employees enrolled by yourself.")

    try:
        cursor.execute("UPDATE Employees SET IsActive = 0 WHERE EmployeeID = ?", employee_id)
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error during deactivation: {str(e)}")

    conn.close()
    return {"success": True, "message": f"Employee '{emp_name}' (ID {employee_id}) deactivated successfully."}


@app.patch("/api/employees/{employee_id}/reactivate")
def reactivate_employee(employee_id: int, admin_name: str = Query(...)):
    """Reactivates a soft-deleted employee by setting IsActive = 1, restricted to authorized admin/HR."""
    admin_name_clean = admin_name.strip().lower()
    if admin_name_clean != "admin" and not admin_name_clean.startswith("hr-"):
        raise HTTPException(status_code=403, detail="Unauthorized: Only admin or HR accounts can reactivate employees.")

    conn = get_connection()
    cursor = conn.cursor()

    # Check if employee exists
    cursor.execute("SELECT Name, CreatedBy FROM Employees WHERE EmployeeID = ?", employee_id)
    emp_row = cursor.fetchone()
    if emp_row is None:
        conn.close()
        raise HTTPException(status_code=404, detail="Employee not found")

    emp_name, created_by = emp_row

    # Enforce HR isolation: non-admin HR accounts can only reactivate their own enrolled employees
    if admin_name_clean != "admin" and created_by and created_by.strip().lower() != admin_name_clean:
        conn.close()
        raise HTTPException(status_code=403, detail="Unauthorized: You can only reactivate employees enrolled by yourself.")

    try:
        cursor.execute("UPDATE Employees SET IsActive = 1 WHERE EmployeeID = ?", employee_id)
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error during reactivation: {str(e)}")

    conn.close()
    return {"success": True, "message": f"Employee '{emp_name}' (ID {employee_id}) reactivated successfully."}


@app.patch("/api/employees/{employee_id}/shift")
def assign_employee_shift(employee_id: int, shift_id: int = Form(None), admin_name: str = Form(...)):
    """Assigns (or clears, if shift_id is omitted/0) the shift for one employee.
    Kept separate from /api/policy/employee so assigning a shift here never
    touches that employee's custom policy override settings."""
    admin_name_clean = admin_name.strip().lower()
    if admin_name_clean != "admin" and not admin_name_clean.startswith("hr-"):
        raise HTTPException(status_code=403, detail="Unauthorized: Only admin or HR accounts can assign shifts.")

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT Name, CreatedBy, ShiftID FROM Employees WHERE EmployeeID = ?", employee_id)
    emp_row = cursor.fetchone()
    if emp_row is None:
        conn.close()
        raise HTTPException(status_code=404, detail="Employee not found")

    emp_name, created_by, old_shift_id = emp_row
    if admin_name_clean != "admin" and created_by and created_by.strip().lower() != admin_name_clean:
        conn.close()
        raise HTTPException(status_code=403, detail="Unauthorized: You can only assign shifts for employees enrolled by yourself.")

    s_id = shift_id if shift_id and shift_id > 0 else None
    if s_id is not None:
        cursor.execute("SELECT Title, IsActive FROM Shifts WHERE ShiftID = ?", s_id)
        shift_row = cursor.fetchone()
        if shift_row is None:
            conn.close()
            raise HTTPException(status_code=404, detail="Shift not found")
        if not shift_row.IsActive:
            conn.close()
            raise HTTPException(status_code=400, detail="That shift is deactivated and can't be assigned.")

    try:
        cursor.execute("UPDATE Employees SET ShiftID = ? WHERE EmployeeID = ?", s_id, employee_id)
        # Log the change even when old/new are the same, so "re-confirmed on
        # this date" is visible in the history too — cheap and never wrong.
        cursor.execute(
            "INSERT INTO ShiftAssignmentHistory (EmployeeID, OldShiftID, NewShiftID, ChangedBy) "
            "VALUES (?, ?, ?, ?)",
            employee_id, old_shift_id, s_id, admin_name
        )
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error while assigning shift: {str(e)}")

    conn.close()
    if s_id is None:
        return {"success": True, "message": f"Shift cleared for '{emp_name}'."}
    return {"success": True, "message": f"Shift assigned to '{emp_name}'."}


@app.patch("/api/employees/{employee_id}/rfid-tag")
def assign_employee_rfid_tag(employee_id: int, tag_id: str = Form(None)):
    """Assigns (or clears, if tag_id is omitted/blank) the RFID tag ID for
    one employee. Call this once per employee to register their tag before
    they can check in via /api/rfid-checkin."""
    t_id = tag_id.strip() if tag_id and tag_id.strip() else None

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT Name FROM Employees WHERE EmployeeID = ?", employee_id)
    emp_row = cursor.fetchone()
    if emp_row is None:
        conn.close()
        raise HTTPException(status_code=404, detail="Employee not found")
    emp_name = emp_row[0]

    if t_id is not None:
        cursor.execute("SELECT EmployeeID FROM Employees WHERE RfidTagID = ? AND EmployeeID != ?", t_id, employee_id)
        clash = cursor.fetchone()
        if clash:
            conn.close()
            raise HTTPException(status_code=400, detail=f"That tag is already assigned to EmployeeID {clash[0]}.")

    try:
        cursor.execute("UPDATE Employees SET RfidTagID = ? WHERE EmployeeID = ?", t_id, employee_id)
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error while assigning RFID tag: {str(e)}")

    conn.close()
    if t_id is None:
        return {"success": True, "message": f"RFID tag cleared for '{emp_name}'."}
    return {"success": True, "message": f"RFID tag assigned to '{emp_name}'."}


@app.patch("/api/employees/shift/bulk")
def bulk_assign_employee_shift(employee_ids: str = Form(...), shift_id: int = Form(None), admin_name: str = Form(...)):
    """Assigns (or clears) one shift for many employees at once.
    employee_ids is a comma-separated list of EmployeeIDs, e.g. '3,7,12'.
    Skips employees the caller isn't allowed to touch (HR isolation) rather
    than failing the whole batch, and reports how many were skipped."""
    admin_name_clean = admin_name.strip().lower()
    if admin_name_clean != "admin" and not admin_name_clean.startswith("hr-"):
        raise HTTPException(status_code=403, detail="Unauthorized: Only admin or HR accounts can assign shifts.")

    try:
        ids = [int(x) for x in employee_ids.split(",") if x.strip() != ""]
    except ValueError:
        raise HTTPException(status_code=400, detail="employee_ids must be a comma-separated list of numbers.")

    if not ids:
        raise HTTPException(status_code=400, detail="No employees selected.")

    conn = get_connection()
    cursor = conn.cursor()

    s_id = shift_id if shift_id and shift_id > 0 else None
    if s_id is not None:
        cursor.execute("SELECT Title, IsActive FROM Shifts WHERE ShiftID = ?", s_id)
        shift_row = cursor.fetchone()
        if shift_row is None:
            conn.close()
            raise HTTPException(status_code=404, detail="Shift not found")
        if not shift_row.IsActive:
            conn.close()
            raise HTTPException(status_code=400, detail="That shift is deactivated and can't be assigned.")

    updated = 0
    skipped = 0
    try:
        for emp_id in ids:
            cursor.execute("SELECT CreatedBy, ShiftID FROM Employees WHERE EmployeeID = ? AND IsActive = 1", emp_id)
            row = cursor.fetchone()
            if row is None:
                skipped += 1
                continue
            created_by, old_shift_id = row
            if admin_name_clean != "admin" and created_by and created_by.strip().lower() != admin_name_clean:
                skipped += 1
                continue
            cursor.execute("UPDATE Employees SET ShiftID = ? WHERE EmployeeID = ?", s_id, emp_id)
            cursor.execute(
                "INSERT INTO ShiftAssignmentHistory (EmployeeID, OldShiftID, NewShiftID, ChangedBy) "
                "VALUES (?, ?, ?, ?)",
                emp_id, old_shift_id, s_id, admin_name
            )
            updated += 1
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error during bulk assignment: {str(e)}")

    conn.close()
    msg = f"Shift assigned to {updated} employee{'s' if updated != 1 else ''}."
    if skipped:
        msg += f" ({skipped} skipped — not found, inactive, or not yours to manage.)"
    return {"success": True, "message": msg, "updated": updated, "skipped": skipped}


@app.get("/api/shift-history")
def get_shift_history(employee_id: int = Query(None), limit: int = Query(200)):
    """Shift assignment change log. Pass employee_id to see just one
    employee's history, or omit it to see everyone's, most recent first."""
    conn = get_connection()
    cursor = conn.cursor()

    if employee_id is not None:
        cursor.execute(
            """
            SELECT h.LogID, h.EmployeeID, e.Name, h.OldShiftID, os.Title, os.ShortName,
                   h.NewShiftID, ns.Title, ns.ShortName, h.ChangedBy, h.ChangedAt
            FROM ShiftAssignmentHistory h
            JOIN Employees e ON e.EmployeeID = h.EmployeeID
            LEFT JOIN Shifts os ON os.ShiftID = h.OldShiftID
            LEFT JOIN Shifts ns ON ns.ShiftID = h.NewShiftID
            WHERE h.EmployeeID = ?
            ORDER BY h.ChangedAt DESC, h.LogID DESC
            OFFSET 0 ROWS FETCH NEXT ? ROWS ONLY
            """,
            employee_id, limit
        )
    else:
        cursor.execute(
            """
            SELECT h.LogID, h.EmployeeID, e.Name, h.OldShiftID, os.Title, os.ShortName,
                   h.NewShiftID, ns.Title, ns.ShortName, h.ChangedBy, h.ChangedAt
            FROM ShiftAssignmentHistory h
            JOIN Employees e ON e.EmployeeID = h.EmployeeID
            LEFT JOIN Shifts os ON os.ShiftID = h.OldShiftID
            LEFT JOIN Shifts ns ON ns.ShiftID = h.NewShiftID
            ORDER BY h.ChangedAt DESC, h.LogID DESC
            OFFSET 0 ROWS FETCH NEXT ? ROWS ONLY
            """,
            limit
        )

    history = []
    for row in cursor.fetchall():
        (log_id, emp_id, emp_name, old_shift_id, old_title, old_short,
         new_shift_id, new_title, new_short, changed_by, changed_at) = row
        history.append({
            "log_id": log_id,
            "employee_id": emp_id,
            "employee_name": emp_name,
            "old_shift_id": old_shift_id,
            "old_shift_label": old_short or old_title,
            "new_shift_id": new_shift_id,
            "new_shift_label": new_short or new_title,
            "changed_by": changed_by,
            "changed_at": changed_at.isoformat() if changed_at else None,
        })

    conn.close()
    return {"history": history}


@app.get("/api/employees")
def api_employees(include_inactive: bool = Query(False), admin_name: str = Query(None)):
    """Feeds admin-employees.html: every employee plus today's status."""
    conn = get_connection()
    cursor = conn.cursor()
    today = date.today()

    query = """
        SELECT e.EmployeeID, e.Name, e.Role, e.IsActive, a.TimeIn, a.TimeOut, e.ShiftID, s.Title
        FROM Employees e
        LEFT JOIN AttendanceLog a ON e.EmployeeID = a.EmployeeID AND a.LogDate = ?
        LEFT JOIN Shifts s ON e.ShiftID = s.ShiftID
    """
    params = [today]
    conditions = []

    # 1. Soft-delete filter
    if not include_inactive:
        conditions.append("e.IsActive = 1")

    # 2. HR enrollment visibility filter
    if admin_name:
        admin_name_clean = admin_name.strip().lower()
        if admin_name_clean != "admin":
            conditions.append("LOWER(e.CreatedBy) = ?")
            params.append(admin_name_clean)

    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    query += """
        ORDER BY 
            CASE 
                WHEN LOWER(e.Name) = 'admin' 
                     OR LOWER(e.Name) LIKE 'hr-%' 
                     OR (e.Role IS NOT NULL AND (LOWER(e.Role) LIKE '%hr%' OR LOWER(e.Role) LIKE '%admin%')) THEN 1 
                ELSE 0 
            END ASC,
            e.EmployeeID ASC
    """
    cursor.execute(query, *params)
    rows = cursor.fetchall()
    conn.close()

    return [
        {
            "employee_id": r.EmployeeID,
            "name": r.Name,
            "role": r.Role,
            "is_active": int(r.IsActive),
            "status": "present" if is_present_by_hours(r.TimeIn, r.TimeOut) else "absent",
            "time_in": str(r.TimeIn) if r.TimeIn else None,
            "time_out": str(r.TimeOut) if r.TimeOut else None,
            "shift_id": r.ShiftID,
            "shift_title": r.Title if r.Title else None,
        }
        for r in rows
    ]


@app.get("/api/employees/{employee_id}")
def api_employee_profile(employee_id: int):
    """Feeds the profile header on admin-detection-log.html."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT EmployeeID, Name, Role, CreatedAt, CreatedBy FROM Employees WHERE EmployeeID = ?",
        employee_id
    )
    emp = cursor.fetchone()
    if emp is None:
        conn.close()
        raise HTTPException(status_code=404, detail="Employee not found")

    cursor.execute("""
        SELECT COUNT(*), MIN(DetectionTime), MAX(DetectionTime)
        FROM DetectionLog WHERE EmployeeID = ?
    """, employee_id)
    total, first_seen, last_seen = cursor.fetchone()
    conn.close()

    return {
        "employee_id": emp.EmployeeID,
        "name": emp.Name,
        "role": emp.Role,
        "total_detections": total or 0,
        "first_seen": first_seen.strftime("%H:%M:%S") if first_seen else None,
        "last_seen": last_seen.strftime("%H:%M:%S") if last_seen else None,
        "created_at": emp.CreatedAt.strftime("%Y-%m-%d %H:%M") if emp.CreatedAt else None,
        "created_by": emp.CreatedBy,
    }


@app.get("/api/employees/{employee_id}/detections")
def api_employee_detections(employee_id: int):
    """Feeds the day-by-day detection log list on admin-detection-log.html."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT DetectionTime FROM DetectionLog
        WHERE EmployeeID = ?
        ORDER BY DetectionTime ASC
    """, employee_id)
    rows = cursor.fetchall()
    conn.close()

    return [
        {"date": r.DetectionTime.strftime("%Y-%m-%d"), "time": r.DetectionTime.strftime("%H:%M:%S")}
        for r in rows
    ]


LATE_CUTOFF_MINUTES = 9 * 60  # 09:00 — arrivals after this count as "late"


@app.get("/api/analytics")
def api_analytics(admin_name: str = Query(None)):
    """Feeds admin-analytics.html: stat cards, bar chart, donut, trend line, leaderboard."""
    conn = get_connection()
    cursor = conn.cursor()

    emp_query = "SELECT EmployeeID, Name, IsActive FROM Employees"
    emp_params = []
    if admin_name:
        admin_name_clean = admin_name.strip().lower()
        if admin_name_clean != "admin":
            emp_query += " WHERE LOWER(CreatedBy) = ?"
            emp_params.append(admin_name_clean)

    cursor.execute(emp_query, *emp_params)
    emp_rows = cursor.fetchall()
    emp_names = {r.EmployeeID: r.Name for r in emp_rows}
    total_employees = sum(1 for r in emp_rows if r.IsActive)

    if not emp_names:
        conn.close()
        return {
            "attendance_rate_30d": 0,
            "avg_arrival": "—",
            "total_detections_30d": 0,
            "late_arrivals_30d": 0,
            "total_employees": 0,
            "last_7_days": [{"label": (date.today() - timedelta(days=i)).strftime("%a"), "value": 0, "weekend": (date.today() - timedelta(days=i)).weekday() >= 5} for i in range(6, -1, -1)],
            "status_breakdown": {
                "present": 0,
                "late": 0,
                "absent": 0,
            },
            "arrival_trend_14d": [],
            "leaderboard": [],
        }

    thirty_days_ago = date.today() - timedelta(days=30)
    placeholders = ",".join("?" for _ in emp_names)

    logs_query = f"""
        SELECT EmployeeID, LogDate, TimeIn, TimeOut FROM AttendanceLog
        WHERE LogDate >= ? AND EmployeeID IN ({placeholders})
    """
    cursor.execute(logs_query, thirty_days_ago, *emp_names.keys())
    logs_30d = cursor.fetchall()

    det_query = f"""
        SELECT COUNT(*) FROM DetectionLog
        WHERE DetectionTime >= ? AND EmployeeID IN ({placeholders})
    """
    cursor.execute(det_query, thirty_days_ago, *emp_names.keys())
    total_detections_30d = cursor.fetchone()[0] or 0
    conn.close()

    def to_minutes(t):
        return t.hour * 60 + t.minute if t else None

    days_present_by_emp = defaultdict(set)
    arrival_minutes_by_day = defaultdict(list)
    late_count = 0

    for row in logs_30d:
        # A day only counts toward "present" once the 7-hour threshold is
        # met — arrival time and lateness tracking below stay based on raw
        # TimeIn regardless, since showing up late is about arrival, not
        # whether the full day was later completed.
        if is_present_by_hours(row.TimeIn, row.TimeOut):
            days_present_by_emp[row.EmployeeID].add(row.LogDate)

        mins = to_minutes(row.TimeIn)
        if mins is not None:
            arrival_minutes_by_day[row.LogDate].append(mins)
            if mins > LATE_CUTOFF_MINUTES:
                late_count += 1

    total_present_days = sum(len(v) for v in days_present_by_emp.values())
    possible_days = (total_employees * 30) or 1
    attendance_rate = round((total_present_days / possible_days) * 100)

    all_minutes = [m for v in arrival_minutes_by_day.values() for m in v]
    if all_minutes:
        avg_m = sum(all_minutes) / len(all_minutes)
        avg_arrival = f"{int(avg_m // 60):02d}:{int(avg_m % 60):02d}"
    else:
        avg_arrival = "—"

    last_7_days = []
    for i in range(6, -1, -1):
        d = date.today() - timedelta(days=i)
        present_count = sum(1 for days in days_present_by_emp.values() if d in days)
        last_7_days.append({"label": d.strftime("%a"), "value": present_count, "weekend": d.weekday() >= 5})

    today = date.today()
    present_today = sum(1 for days in days_present_by_emp.values() if today in days)
    late_today = sum(
        1 for r in logs_30d
        if r.LogDate == today and to_minutes(r.TimeIn) and to_minutes(r.TimeIn) > LATE_CUTOFF_MINUTES
    )
    absent_today = max(0, total_employees - present_today)

    arrival_trend_14d = []
    for i in range(13, -1, -1):
        d = date.today() - timedelta(days=i)
        mins_list = arrival_minutes_by_day.get(d, [])
        if mins_list:
            arrival_trend_14d.append(round(sum(mins_list) / len(mins_list)))

    leaderboard = []
    for emp_id, days in days_present_by_emp.items():
        emp_logs = [r for r in logs_30d if r.EmployeeID == emp_id and r.TimeIn]
        if not emp_logs:
            continue
        on_time = sum(1 for r in emp_logs if to_minutes(r.TimeIn) <= LATE_CUTOFF_MINUTES)
        leaderboard.append({
            "name": emp_names.get(emp_id, f"Employee {emp_id}"),
            "reg": f"EMP{emp_id:03d}",
            "score": round((on_time / len(emp_logs)) * 100)
        })
    leaderboard.sort(key=lambda x: x["score"], reverse=True)

    return {
        "attendance_rate_30d": attendance_rate,
        "avg_arrival": avg_arrival,
        "total_detections_30d": total_detections_30d,
        "late_arrivals_30d": late_count,
        "total_employees": total_employees,
        "last_7_days": last_7_days,
        "status_breakdown": {
            "present": max(0, present_today - late_today),
            "late": late_today,
            "absent": absent_today,
        },
        "arrival_trend_14d": arrival_trend_14d,
        "leaderboard": leaderboard[:5],
    }
def check_admin_hr_access(admin_name: str):
    if not admin_name:
        raise HTTPException(status_code=401, detail="Missing administrative user identity.")
    name_clean = admin_name.strip().lower()
    if name_clean == "admin":
        return True, name_clean
    elif name_clean.startswith("hr-"):
        return False, name_clean
    else:
        raise HTTPException(status_code=403, detail="Unauthorized: Only Admin or HR roles can perform this action.")

@app.get("/api/policy/global")
def get_global_policy(admin_name: str = Query(...)):
    check_admin_hr_access(admin_name)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT TOP 1 OfficeStart, LateGrace, LunchOut, LunchIn, OfficeEnd, EarlyGrace, OvertimeThresholdMinutes, MaxOvertimeMinutes 
        FROM GlobalPolicy ORDER BY PolicyID
    """)
    row = cursor.fetchone()
    conn.close()
    if row:
        office_start = str(row[0])[:-3] if row[0] else "09:00"
        office_end = str(row[4])[:-3] if row[4] else "17:00"
        expected = compute_expected_hours(office_start, office_end)
        return {
            "office_start": office_start,
            "late_grace": str(row[1])[:-3] if row[1] else "09:15",
            "lunch_out": str(row[2])[:-3] if row[2] else "13:00",
            "lunch_in": str(row[3])[:-3] if row[3] else "13:30",
            "office_end": office_end,
            "early_grace": str(row[5])[:-3] if row[5] else "16:45",
            "overtime_threshold": row[6],
            "max_overtime": row[7] if row[7] is not None else DEFAULT_MAX_OVERTIME_MINUTES,
            "expected_hours": expected,
            "expected_hours_str": format_expected_hours(expected)
        }
    default_expected = compute_expected_hours("09:00", "17:00")
    return {
        "office_start": "09:00",
        "late_grace": "09:15",
        "lunch_out": "13:00",
        "lunch_in": "13:30",
        "office_end": "17:00",
        "early_grace": "16:45",
        "overtime_threshold": 0,
        "max_overtime": DEFAULT_MAX_OVERTIME_MINUTES,
        "expected_hours": default_expected,
        "expected_hours_str": format_expected_hours(default_expected)
    }

@app.post("/api/policy/global")
def update_global_policy(
    office_start: str = Form(...),
    late_grace: str = Form(...),
    lunch_out: str = Form(...),
    lunch_in: str = Form(...),
    office_end: str = Form(...),
    early_grace: str = Form(...),
    overtime_threshold: int = Form(...),
    max_overtime: int = Form(...),
    admin_name: str = Form(...)
):
    is_admin, _ = check_admin_hr_access(admin_name)
    if not is_admin:
        raise HTTPException(status_code=403, detail="Unauthorized: Only the system Administrator can edit global settings.")
        
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT TOP 1 PolicyID FROM GlobalPolicy ORDER BY PolicyID")
    row = cursor.fetchone()
    
    try:
        if row:
            cursor.execute("""
                UPDATE GlobalPolicy 
                SET OfficeStart = ?, LateGrace = ?, LunchOut = ?, LunchIn = ?, OfficeEnd = ?, EarlyGrace = ?, OvertimeThresholdMinutes = ?, MaxOvertimeMinutes = ?
                WHERE PolicyID = ?
            """, office_start, late_grace, lunch_out, lunch_in, office_end, early_grace, overtime_threshold, max_overtime, row[0])
        else:
            cursor.execute("""
                INSERT INTO GlobalPolicy (OfficeStart, LateGrace, LunchOut, LunchIn, OfficeEnd, EarlyGrace, OvertimeThresholdMinutes, MaxOvertimeMinutes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, office_start, late_grace, lunch_out, lunch_in, office_end, early_grace, overtime_threshold, max_overtime)
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")
        
    conn.close()
    return {"success": True, "message": "Global policy updated successfully."}

@app.get("/api/policy/employee/{employee_id}")
def get_employee_policy(employee_id: int, admin_name: str = Query(...)):
    is_admin, admin_name_clean = check_admin_hr_access(admin_name)
    
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT CreatedBy, Name, ShiftID FROM Employees WHERE EmployeeID = ?", employee_id)
    emp_row = cursor.fetchone()
    if not emp_row:
        conn.close()
        raise HTTPException(status_code=404, detail="Employee not found")
        
    created_by, name, shift_id = emp_row
    if not is_admin and created_by and created_by.strip().lower() != admin_name_clean:
        conn.close()
        raise HTTPException(status_code=403, detail="Unauthorized: This employee was enrolled by another HR manager.")
        
    cursor.execute("""
        SELECT TOP 1 OfficeStart, LateGrace, LunchOut, LunchIn, OfficeEnd, EarlyGrace, OvertimeThresholdMinutes, MaxOvertimeMinutes 
        FROM GlobalPolicy ORDER BY PolicyID
    """)
    g_row = cursor.fetchone()
    global_policy = {
        "office_start": str(g_row[0])[:-3] if g_row and g_row[0] else "09:00",
        "late_grace": str(g_row[1])[:-3] if g_row and g_row[1] else "09:15",
        "lunch_out": str(g_row[2])[:-3] if g_row and g_row[2] else "13:00",
        "lunch_in": str(g_row[3])[:-3] if g_row and g_row[3] else "13:30",
        "office_end": str(g_row[4])[:-3] if g_row and g_row[4] else "17:00",
        "early_grace": str(g_row[5])[:-3] if g_row and g_row[5] else "16:45",
        "overtime_threshold": g_row[6] if g_row else 0,
        "max_overtime": (g_row[7] if g_row and g_row[7] is not None else DEFAULT_MAX_OVERTIME_MINUTES)
    }
    
    cursor.execute("""
        SELECT OfficeStart, LateGrace, LunchOut, LunchIn, OfficeEnd, EarlyGrace, OvertimeThresholdMinutes, MaxOvertimeMinutes 
        FROM EmployeePolicy WHERE EmployeeID = ?
    """, employee_id)
    emp_p_row = cursor.fetchone()
    conn.close()
    
    if emp_p_row:
        eff_office_start = str(emp_p_row[0])[:-3] if emp_p_row[0] else global_policy["office_start"]
        eff_office_end = str(emp_p_row[4])[:-3] if emp_p_row[4] else global_policy["office_end"]
        expected = compute_expected_hours(eff_office_start, eff_office_end)
        return {
            "name": name,
            "employee_id": employee_id,
            "is_override": True,
            "shift_id": shift_id,
            "office_start": eff_office_start,
            "late_grace": str(emp_p_row[1])[:-3] if emp_p_row[1] else global_policy["late_grace"],
            "lunch_out": str(emp_p_row[2])[:-3] if emp_p_row[2] else global_policy["lunch_out"],
            "lunch_in": str(emp_p_row[3])[:-3] if emp_p_row[3] else global_policy["lunch_in"],
            "office_end": eff_office_end,
            "early_grace": str(emp_p_row[5])[:-3] if emp_p_row[5] else global_policy["early_grace"],
            "overtime_threshold": emp_p_row[6] if emp_p_row[6] is not None else global_policy["overtime_threshold"],
            "max_overtime": emp_p_row[7] if emp_p_row[7] is not None else global_policy["max_overtime"],
            "expected_hours": expected,
            "expected_hours_str": format_expected_hours(expected),
            "raw_office_start": str(emp_p_row[0])[:-3] if emp_p_row[0] else None,
            "raw_late_grace": str(emp_p_row[1])[:-3] if emp_p_row[1] else None,
            "raw_lunch_out": str(emp_p_row[2])[:-3] if emp_p_row[2] else None,
            "raw_lunch_in": str(emp_p_row[3])[:-3] if emp_p_row[3] else None,
            "raw_office_end": str(emp_p_row[4])[:-3] if emp_p_row[4] else None,
            "raw_early_grace": str(emp_p_row[5])[:-3] if emp_p_row[5] else None,
            "raw_overtime_threshold": emp_p_row[6] if emp_p_row[6] is not None else None,
            "raw_max_overtime": emp_p_row[7] if emp_p_row[7] is not None else None,
        }

    expected = compute_expected_hours(global_policy["office_start"], global_policy["office_end"])
    return {
        "name": name,
        "employee_id": employee_id,
        "is_override": False,
        "shift_id": shift_id,
        **global_policy,
        "expected_hours": expected,
        "expected_hours_str": format_expected_hours(expected),
        "raw_office_start": None,
        "raw_late_grace": None,
        "raw_lunch_out": None,
        "raw_lunch_in": None,
        "raw_office_end": None,
        "raw_early_grace": None,
        "raw_overtime_threshold": None,
        "raw_max_overtime": None
    }

@app.post("/api/policy/employee/{employee_id}")
def update_employee_policy(
    employee_id: int,
    use_override: bool = Form(...),
    office_start: str = Form(None),
    late_grace: str = Form(None),
    lunch_out: str = Form(None),
    lunch_in: str = Form(None),
    office_end: str = Form(None),
    early_grace: str = Form(None),
    overtime_threshold: int = Form(None),
    max_overtime: int = Form(None),
    shift_id: int = Form(None),
    admin_name: str = Form(...)
):
    is_admin, admin_name_clean = check_admin_hr_access(admin_name)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT CreatedBy FROM Employees WHERE EmployeeID = ?", employee_id)
    emp_row = cursor.fetchone()
    if not emp_row:
        conn.close()
        raise HTTPException(status_code=404, detail="Employee not found")
        
    created_by = emp_row[0]
    if not is_admin and created_by and created_by.strip().lower() != admin_name_clean:
        conn.close()
        raise HTTPException(status_code=403, detail="Unauthorized: This employee was enrolled by another HR manager.")
        
    try:
        # Update ShiftID in Employees table
        s_id = shift_id if shift_id and shift_id > 0 else None
        cursor.execute("UPDATE Employees SET ShiftID = ? WHERE EmployeeID = ?", s_id, employee_id)
        
        if not use_override:
            cursor.execute("DELETE FROM EmployeePolicy WHERE EmployeeID = ?", employee_id)
        else:
            cursor.execute("SELECT 1 FROM EmployeePolicy WHERE EmployeeID = ?", employee_id)
            row_exists = cursor.fetchone() is not None
            
            os = office_start if office_start else None
            lg = late_grace if late_grace else None
            lo = lunch_out if lunch_out else None
            li = lunch_in if lunch_in else None
            oe = office_end if office_end else None
            eg = early_grace if early_grace else None
            ot = overtime_threshold if overtime_threshold is not None else None
            mo = max_overtime if max_overtime is not None else None
            
            if row_exists:
                cursor.execute("""
                    UPDATE EmployeePolicy
                    SET OfficeStart = ?, LateGrace = ?, LunchOut = ?, LunchIn = ?, OfficeEnd = ?, EarlyGrace = ?, OvertimeThresholdMinutes = ?, MaxOvertimeMinutes = ?
                    WHERE EmployeeID = ?
                """, os, lg, lo, li, oe, eg, ot, mo, employee_id)
            else:
                cursor.execute("""
                    INSERT INTO EmployeePolicy (EmployeeID, OfficeStart, LateGrace, LunchOut, LunchIn, OfficeEnd, EarlyGrace, OvertimeThresholdMinutes, MaxOvertimeMinutes)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, employee_id, os, lg, lo, li, oe, eg, ot, mo)
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")
        
    conn.close()
    return {"success": True, "message": "Employee-specific policy updated successfully."}

@app.get("/api/admin/employee-policies")
def list_employee_policies(admin_name: str = Query(...)):
    """
    One row per active employee showing the office start/end and late/early
    grace times actually in effect for them right now — their own override
    if HR set one for that person, otherwise the global default — plus the
    scheduled daily hours that follows from it. This is the "what did HR
    actually set for who" view.
    """
    is_admin, admin_name_clean = check_admin_hr_access(admin_name)
    conn = get_connection()
    cursor = conn.cursor()

    emp_query = """
        SELECT e.EmployeeID, e.Name, e.Role, e.ShiftID, s.Title 
        FROM Employees e
        LEFT JOIN Shifts s ON e.ShiftID = s.ShiftID
        WHERE e.IsActive = 1
    """
    emp_params = []
    if not is_admin:
        emp_query += " AND LOWER(e.CreatedBy) = ?"
        emp_params.append(admin_name_clean)
    emp_query += " ORDER BY e.Name ASC"
    cursor.execute(emp_query, *emp_params)
    employees = [{"employee_id": r[0], "name": r[1], "role": r[2], "shift_id": r[3], "shift_title": r[4]} for r in cursor.fetchall()]

    if not employees:
        conn.close()
        return []

    emp_ids = [e["employee_id"] for e in employees if e["name"].strip().lower() != "admin"]
    policies = get_effective_policies(cursor, emp_ids)
    conn.close()

    result = []
    for emp in employees:
        if emp["name"].strip().lower() == "admin":
            continue
        p = policies.get(emp["employee_id"], {})
        expected = compute_expected_hours(p.get("office_start"), p.get("office_end"))
        result.append({
            "employee_id": emp["employee_id"],
            "name": emp["name"],
            "role": emp["role"],
            "shift_id": emp["shift_id"],
            "shift_title": emp["shift_title"] if emp["shift_title"] else "None",
            "office_start": p.get("office_start"),
            "late_grace": p.get("late_grace"),
            "office_end": p.get("office_end"),
            "early_grace": p.get("early_grace"),
            "is_override": p.get("is_override", False),
            "expected_hours": expected,
            "expected_hours_str": format_expected_hours(expected)
        })
    return result

@app.get("/api/admin/dashboard-stats")
def get_dashboard_stats(date_str: str = Query(None, alias="date"), admin_name: str = Query(...)):
    is_admin, admin_name_clean = check_admin_hr_access(admin_name)
    if date_str:
        try:
            target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            target_date = date.today()
    else:
        target_date = date.today()
        
    conn = get_connection()
    cursor = conn.cursor()
    emp_query = "SELECT EmployeeID, Name, Role FROM Employees WHERE IsActive = 1"
    emp_params = []
    if not is_admin:
        emp_query += " AND LOWER(CreatedBy) = ?"
        emp_params.append(admin_name_clean)
        
    cursor.execute(emp_query, *emp_params)
    employees = [{"employee_id": r[0], "name": r[1], "role": r[2]} for r in cursor.fetchall()]
    total_employees = len(employees)
    
    if total_employees == 0:
        conn.close()
        return {
            "total_employees": 0,
            "present_count": 0,
            "absent_count": 0,
            "late_count": 0,
            "early_count": 0,
            "late_employees": [],
            "early_employees": [],
            "present_employees": [],
            "absent_employees": []
        }
        
    emp_ids = [e["employee_id"] for e in employees]
    emp_map = {e["employee_id"]: e for e in employees}
    
    placeholders = ",".join("?" for _ in emp_ids)
    log_query = f"""
        SELECT EmployeeID, TimeIn, LunchOut, LunchIn, TimeOut, OverallStatus, OvertimeMinutes
        FROM AttendanceLog
        WHERE LogDate = ? AND EmployeeID IN ({placeholders})
    """
    cursor.execute(log_query, target_date, *emp_ids)
    log_rows = cursor.fetchall()

    # NEW — pull each employee's key tag scan(s) for the same date, so the
    # dashboard can show which car key they used today right alongside
    # their attendance. Most recent scan wins if there's more than one.
    key_query = f"""
        SELECT EmployeeID, KeyTagID, ScanTime
        FROM KeyScanLog
        WHERE ScanDate = ? AND EmployeeID IN ({placeholders})
    """
    cursor.execute(key_query, target_date, *emp_ids)
    key_rows = cursor.fetchall()
    conn.close()

    key_tag_map = {}
    for emp_id, tag_id, scan_time in key_rows:
        # keep only the most recent scan per employee
        if emp_id not in key_tag_map or scan_time > key_tag_map[emp_id]["scan_time"]:
            key_tag_map[emp_id] = {"tag_id": tag_id, "scan_time": scan_time}

    
    log_map = {}
    for r in log_rows:
        log_map[r[0]] = {
            "time_in": str(r[1])[:-3] if r[1] else None,
            "lunch_out": str(r[2])[:-3] if r[2] else None,
            "lunch_in": str(r[3])[:-3] if r[3] else None,
            "time_out": str(r[4])[:-3] if r[4] else None,
            "status": r[5] or "Absent",
            "overtime": r[6] or 0
        }
        
    present_employees = []
    absent_employees = []
    late_employees = []
    early_employees = []
    
    for emp_id, emp in emp_map.items():
        log = log_map.get(emp_id)
        if log and log["status"] != "Absent" and log["time_in"]:
            key_info = key_tag_map.get(emp_id)
            item = {
                "employee_id": emp_id,
                "name": emp["name"],
                "role": emp["role"],
                "time_in": log["time_in"],
                "time_out": log["time_out"],
                "lunch_out": log["lunch_out"],
                "lunch_in": log["lunch_in"],
                "status": log["status"],
                "overtime": log["overtime"],
                "key_tag_id": key_info["tag_id"] if key_info else None
            }
            present_employees.append(item)
            if "late" in log["status"].lower():
                late_employees.append(item)
            if "early" in log["status"].lower():
                early_employees.append(item)
        else:
            absent_employees.append({
                "employee_id": emp_id,
                "name": emp["name"],
                "role": emp["role"],
                "status": "Absent"
            })
            
    return {
        "total_employees": total_employees,
        "present_count": len(present_employees),
        "absent_count": len(absent_employees),
        "late_count": len(late_employees),
        "early_count": len(early_employees),
        "late_employees": late_employees,
        "early_employees": early_employees,
        "present_employees": present_employees,
        "absent_employees": absent_employees
    }

@app.get("/api/admin/attendance-history")
def get_attendance_history(
    start_date: str = Query(None),
    end_date: str = Query(None),
    search: str = Query(None),
    admin_name: str = Query(...)
):
    is_admin, admin_name_clean = check_admin_hr_access(admin_name)
    conn = get_connection()
    cursor = conn.cursor()
    query = """
        SELECT a.LogDate, e.EmployeeID, e.Name, e.Role, a.TimeIn, a.LunchOut, a.LunchIn, a.TimeOut, a.OverallStatus, a.OvertimeMinutes,
               a.OfficeStartUsed, a.LateGraceUsed, a.OfficeEndUsed, a.EarlyGraceUsed
        FROM AttendanceLog a
        JOIN Employees e ON a.EmployeeID = e.EmployeeID
        WHERE e.IsActive = 1
    """
    params = []
    
    if start_date:
        query += " AND a.LogDate >= ?"
        params.append(start_date)
    if end_date:
        query += " AND a.LogDate <= ?"
        params.append(end_date)
    if search:
        query += " AND (e.Name LIKE ? OR CAST(e.EmployeeID AS VARCHAR) LIKE ?)"
        params.append(f"%{search}%")
        params.append(f"%{search}%")
    if not is_admin:
        query += " AND LOWER(e.CreatedBy) = ?"
        params.append(admin_name_clean)
        
    query += " ORDER BY a.LogDate DESC, e.Name ASC"
    
    cursor.execute(query, *params)
    rows = cursor.fetchall()

    emp_ids_in_rows = {r[1] for r in rows}
    policies = get_effective_policies(cursor, emp_ids_in_rows)
    conn.close()

    history = []
    for r in rows:
        policy = policies.get(r[1], {})
        expected = compute_expected_hours(policy.get("office_start"), policy.get("office_end"))

        # Policy snapshot actually in effect when THIS record's status was
        # calculated (stored on the row itself). Older records made before
        # this column existed won't have it — fall back to the current
        # effective policy for those so the column isn't blank, but for
        # every record going forward this reflects history exactly, even
        # after HR changes the policy later.
        snap_office_start, snap_late_grace, snap_office_end, snap_early_grace = r[10], r[11], r[12], r[13]
        history.append({
            "date": str(r[0]),
            "employee_id": r[1],
            "name": r[2],
            "role": r[3],
            "time_in": str(r[4])[:-3] if r[4] else "—",
            "lunch_out": str(r[5])[:-3] if r[5] else "—",
            "lunch_in": str(r[6])[:-3] if r[6] else "—",
            "time_out": str(r[7])[:-3] if r[7] else "—",
            "status": r[8] or "Absent",
            "overtime": r[9] or 0,
            "total_working_hours": expected,
            "total_working_hours_str": format_expected_hours(expected),
            "office_start_used": str(snap_office_start)[:5] if snap_office_start else policy.get("office_start", "—"),
            "late_grace_used": str(snap_late_grace)[:5] if snap_late_grace else policy.get("late_grace", "—"),
            "office_end_used": str(snap_office_end)[:5] if snap_office_end else policy.get("office_end", "—"),
            "early_grace_used": str(snap_early_grace)[:5] if snap_early_grace else policy.get("early_grace", "—"),
        })
    return history

@app.get("/api/admin/monthly-reports")
def get_monthly_reports(
    year: int = Query(...),
    month: int = Query(...),
    search: str = Query(None),
    admin_name: str = Query(...)
):
    import calendar
    is_admin, admin_name_clean = check_admin_hr_access(admin_name)
    conn = get_connection()
    cursor = conn.cursor()
    
    emp_query = "SELECT EmployeeID, Name, Role, ShiftID FROM Employees WHERE IsActive = 1"
    emp_params = []
    if search:
        emp_query += " AND (Name LIKE ? OR CAST(EmployeeID AS VARCHAR) LIKE ?)"
        emp_params.append(f"%{search}%")
        emp_params.append(f"%{search}%")
    if not is_admin:
        emp_query += " AND LOWER(CreatedBy) = ?"
        emp_params.append(admin_name_clean)
        
    emp_query += " ORDER BY Name ASC"
    cursor.execute(emp_query, *emp_params)
    employees = [{"employee_id": r[0], "name": r[1], "role": r[2], "shift_id": r[3]} for r in cursor.fetchall()]
    
    if not employees:
        conn.close()
        return []
        
    emp_ids = [e["employee_id"] for e in employees]
    placeholders = ",".join("?" for _ in emp_ids)
    
    start_date = date(year, month, 1)
    last_day = calendar.monthrange(year, month)[1]
    end_date = date(year, month, last_day)
    
    log_query = f"""
        SELECT EmployeeID, LogDate, TimeIn, OverallStatus, OvertimeMinutes
        FROM AttendanceLog
        WHERE LogDate >= ? AND LogDate <= ? AND EmployeeID IN ({placeholders})
    """
    cursor.execute(log_query, start_date, end_date, *emp_ids)
    log_rows = cursor.fetchall()

    # Load calendar map for active shifts
    calendar_map = defaultdict(dict)
    shift_ids = list({e["shift_id"] for e in employees if e["shift_id"] is not None})
    if shift_ids:
        shift_placeholders = ",".join("?" for _ in shift_ids)
        cursor.execute(f"""
            SELECT ShiftID, Date, IsOff
            FROM ShiftCalendar
            WHERE Year = ? AND MONTH(Date) = ? AND ShiftID IN ({shift_placeholders})
        """, year, month, *shift_ids)
        for r in cursor.fetchall():
            calendar_map[r[0]][r[1]] = bool(r[2])

    conn.close()
    
    emp_logs = defaultdict(list)
    for r in log_rows:
        emp_logs[r[0]].append({
            "date": r[1],
            "time_in": r[2],
            "status": r[3] or "Absent",
            "overtime": r[4] or 0
        })
        
    today = date.today()
    if year > today.year or (year == today.year and month > today.month):
        target_end_day = 0
    elif year == today.year and month == today.month:
        target_end_day = today.day
    else:
        target_end_day = last_day
        
    reports = []
    for emp in employees:
        emp_id = emp["employee_id"]
        logs = emp_logs[emp_id]
        
        days_present = 0
        late_days = 0
        early_days = 0
        overtime_min = 0
        checked_in_dates = set()
        
        for log in logs:
            if log["time_in"] and log["status"] != "Absent":
                days_present += 1
                checked_in_dates.add(log["date"])
                status_lower = log["status"].lower()
                if "late" in status_lower:
                    late_days += 1
                if "early" in status_lower:
                    early_days += 1
                overtime_min += log["overtime"]
                
        # Determine working days for this employee in this month
        emp_shift_id = emp["shift_id"]
        emp_calendar = calendar_map.get(emp_shift_id) if emp_shift_id else None
        
        emp_working_days = []
        for d in range(1, target_end_day + 1):
            curr_date = date(year, month, d)
            if emp_calendar is not None and curr_date in emp_calendar:
                if not emp_calendar[curr_date]: # IsOff is False
                    emp_working_days.append(curr_date)
            else:
                # Fallback to weekday weekend checks
                if curr_date.weekday() < 5:
                    emp_working_days.append(curr_date)

        absences = 0
        for w_day in emp_working_days:
            if w_day not in checked_in_dates:
                absences += 1
                
        reports.append({
            "employee_id": emp_id,
            "name": emp["name"],
            "role": emp["role"],
            "month_name": calendar.month_name[month],
            "year": year,
            "days_present": days_present,
            "late_days": late_days,
            "early_days": early_days,
            "absences": absences,
            "overtime_minutes": overtime_min,
            "overtime_hours_str": f"{overtime_min // 60}h {overtime_min % 60}m"
        })
    return reports

@app.get("/api/admin/export/excel")
def export_excel(
    type: str = Query(...),
    start_date: str = Query(None),
    end_date: str = Query(None),
    year: int = Query(None),
    month: int = Query(None),
    search: str = Query(None),
    admin_name: str = Query(...)
):
    from fastapi.responses import StreamingResponse
    import io
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="Excel export is unavailable: the 'openpyxl' package isn't installed. Run: pip install openpyxl"
        )

    if type == "history":
        data = get_attendance_history(start_date, end_date, search, admin_name)
    elif type == "monthly":
        if not year or not month:
            raise HTTPException(status_code=400, detail="Year and month are required.")
        data = get_monthly_reports(year, month, search, admin_name)
    else:
        raise HTTPException(status_code=400, detail="Invalid export type.")
        
    wb = Workbook()
    ws = wb.active
    ws.title = "Report"
    
    navy_fill = PatternFill(start_color="0F1D33", end_color="0F1D33", fill_type="solid")
    alt_fill = PatternFill(start_color="F7F4EE", end_color="F7F4EE", fill_type="solid")
    white_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    normal_font = Font(name="Calibri", size=11)
    
    center_align = Alignment(horizontal="center", vertical="center")
    left_align = Alignment(horizontal="left", vertical="center")
    thin_side = Side(border_style="thin", color="E2DDD0")
    border_all = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    
    if type == "history":
        headers = ["Employee ID", "Name", "Role", "Date", "Check In", "Lunch Out", "Lunch In", "Check Out", "Overall Status", "Total Working Hours", "Overtime", "Office Start", "Late Grace", "Office End", "Early Grace"]
        ws.append(headers)
        for r in data:
            overtime_hours = f"{r['overtime'] // 60}h {r['overtime'] % 60}m"
            row_data = [
                f"EMP{r['employee_id']:03d}",
                r['name'],
                r['role'],
                r['date'],
                r['time_in'],
                r['lunch_out'],
                r['lunch_in'],
                r['time_out'],
                r['status'],
                r.get('total_working_hours_str', '—'),
                overtime_hours,
                r.get('office_start_used', '—'),
                r.get('late_grace_used', '—'),
                r.get('office_end_used', '—'),
                r.get('early_grace_used', '—')
            ]
            ws.append(row_data)
    else:
        headers = ["Employee ID", "Name", "Role", "Month", "Days Present", "Late Days", "Early Days", "Absences", "Overtime Total"]
        ws.append(headers)
        for r in data:
            row_data = [
                f"EMP{r['employee_id']:03d}",
                r['name'],
                r['role'],
                f"{r['month_name']} {r['year']}",
                r['days_present'],
                r['late_days'],
                r['early_days'],
                r['absences'],
                r['overtime_hours_str']
            ]
            ws.append(row_data)
            
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill = navy_fill
        cell.font = white_font
        cell.alignment = center_align
        cell.border = border_all
        
    ws.row_dimensions[1].height = 28
    
    for row in range(2, ws.max_row + 1):
        ws.row_dimensions[row].height = 20
        use_alt = (row % 2 == 0)
        for col in range(1, len(headers) + 1):
            cell = ws.cell(row=row, column=col)
            cell.font = normal_font
            cell.border = border_all
            if use_alt:
                cell.fill = alt_fill
            if col in ([1, 4, 5, 6, 7, 8, 10, 11, 12, 13, 14, 15] if type == "history" else [1, 4, 5, 6, 7, 8, 9]):
                cell.alignment = center_align
            else:
                cell.alignment = left_align
                
    for col in ws.columns:
        max_len = max(len(str(cell.value or '')) for cell in col)
        col_letter = col[0].column_letter
        ws.column_dimensions[col_letter].width = max(max_len + 4, 12)
        
    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    filename = f"attendance_history_{date.today()}.xlsx" if type == "history" else f"monthly_report_{year}_{month}.xlsx"
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )

@app.get("/api/admin/export/pdf")
def export_pdf(
    type: str = Query(...),
    start_date: str = Query(None),
    end_date: str = Query(None),
    year: int = Query(None),
    month: int = Query(None),
    search: str = Query(None),
    admin_name: str = Query(...)
):
    from fastapi.responses import StreamingResponse
    import io
    try:
        from reportlab.lib.pagesizes import letter, landscape
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib import colors
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="PDF export is unavailable: the 'reportlab' package isn't installed. Run: pip install reportlab"
        )

    if type == "history":
        data = get_attendance_history(start_date, end_date, search, admin_name)
    elif type == "monthly":
        if not year or not month:
            raise HTTPException(status_code=400, detail="Year and month are required.")
        data = get_monthly_reports(year, month, search, admin_name)
    else:
        raise HTTPException(status_code=400, detail="Invalid export type.")
        
    stream = io.BytesIO()
    doc = SimpleDocTemplate(
        stream,
        pagesize=landscape(letter),
        rightMargin=36,
        leftMargin=36,
        topMargin=36,
        bottomMargin=36
    )
    story = []
    styles = getSampleStyleSheet()
    
    title_style = ParagraphStyle(
        'DocTitle', parent=styles['Heading1'], fontName='Helvetica-Bold', fontSize=20,
        textColor=colors.HexColor('#0F1D33'), spaceAfter=6
    )
    subtitle_style = ParagraphStyle(
        'DocSubtitle', parent=styles['Normal'], fontName='Helvetica', fontSize=10,
        textColor=colors.HexColor('#8A8577'), spaceAfter=20
    )
    header_style = ParagraphStyle(
        'TableHeader', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=9,
        textColor=colors.white, alignment=1
    )
    cell_style = ParagraphStyle(
        'TableCell', parent=styles['Normal'], fontName='Helvetica', fontSize=8.5,
        textColor=colors.HexColor('#0F1D33')
    )
    cell_center_style = ParagraphStyle('TableCellCenter', parent=cell_style, alignment=1)
    footer_style = ParagraphStyle(
        'DocFooter', parent=styles['Normal'], fontName='Helvetica-Oblique', fontSize=8,
        textColor=colors.HexColor('#8A8577'), alignment=2
    )
    
    company_name = "ATTENDANCE SYSTEM"
    report_title = "Attendance History Report" if type == "history" else "Monthly Performance Report"
    story.append(Paragraph(company_name, ParagraphStyle('CompName', fontName='Helvetica-Bold', fontSize=10, textColor=colors.HexColor('#A6813C'), spaceAfter=4)))
    story.append(Paragraph(report_title, title_style))
    
    generated_time = datetime.now().strftime("%Y-%m-%d %I:%M %p")
    if type == "history":
        date_range_str = f"Date Range: {start_date or 'All time'} to {end_date or 'All time'}"
    else:
        import calendar
        date_range_str = f"Report Period: {calendar.month_name[month]} {year}"
        
    subtitle_text = f"{date_range_str}   |   Generated: {generated_time}   |   By: {admin_name}"
    story.append(Paragraph(subtitle_text, subtitle_style))
    
    table_data = []
    if type == "history":
        headers = ["Emp ID", "Name", "Role", "Date", "In", "Lunch Out", "Lunch In", "Out", "Status", "Total Hrs", "Overtime", "Ofc Start", "Late Grace", "Ofc End", "Early Grace"]
        table_data.append([Paragraph(h, header_style) for h in headers])
        for r in data:
            overtime_str = f"{r['overtime'] // 60}h {r['overtime'] % 60}m"
            table_data.append([
                Paragraph(f"EMP{r['employee_id']:03d}", cell_center_style),
                Paragraph(r['name'], cell_style),
                Paragraph(r['role'], cell_style),
                Paragraph(r['date'], cell_center_style),
                Paragraph(r['time_in'], cell_center_style),
                Paragraph(r['lunch_out'], cell_center_style),
                Paragraph(r['lunch_in'], cell_center_style),
                Paragraph(r['time_out'], cell_center_style),
                Paragraph(r['status'], cell_center_style),
                Paragraph(r.get('total_working_hours_str', '—'), cell_center_style),
                Paragraph(overtime_str, cell_center_style),
                Paragraph(r.get('office_start_used', '—'), cell_center_style),
                Paragraph(r.get('late_grace_used', '—'), cell_center_style),
                Paragraph(r.get('office_end_used', '—'), cell_center_style),
                Paragraph(r.get('early_grace_used', '—'), cell_center_style)
            ])
        col_widths = [40, 75, 50, 50, 34, 40, 40, 34, 82, 40, 50, 38, 44, 38, 44]
    else:
        headers = ["Emp ID", "Name", "Role", "Period", "Present", "Late Days", "Early Days", "Absences", "Overtime Total"]
        table_data.append([Paragraph(h, header_style) for h in headers])
        for r in data:
            table_data.append([
                Paragraph(f"EMP{r['employee_id']:03d}", cell_center_style),
                Paragraph(r['name'], cell_style),
                Paragraph(r['role'], cell_style),
                Paragraph(f"{r['month_name']} {r['year']}", cell_center_style),
                Paragraph(str(r['days_present']), cell_center_style),
                Paragraph(str(r['late_days']), cell_center_style),
                Paragraph(str(r['early_days']), cell_center_style),
                Paragraph(str(r['absences']), cell_center_style),
                Paragraph(r['overtime_hours_str'], cell_center_style)
            ])
        col_widths = [50, 130, 90, 80, 55, 55, 55, 55, 150]
        
    t = Table(table_data, colWidths=col_widths, repeatRows=1)
    t_style = TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0F1D33')),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#E2DDD0')),
    ])
    
    for i in range(1, len(table_data)):
        if i % 2 == 0:
            t_style.add('BACKGROUND', (0, i), (-1, i), colors.HexColor('#F7F4EE'))
    t.setStyle(t_style)
    story.append(t)
    
    story.append(Spacer(1, 20))
    story.append(Paragraph(f"Confidential Attendance Document", footer_style))
    
    doc.build(story)
    stream.seek(0)
    filename = f"attendance_history_{date.today()}.pdf" if type == "history" else f"monthly_report_{year}_{month}.pdf"
    return StreamingResponse(
        stream,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# ============ Shift & Calendar Management APIs ============
import json

@app.get("/api/shifts")
def get_shifts(include_inactive: bool = Query(False)):
    conn = get_connection()
    cursor = conn.cursor()
    if include_inactive:
        cursor.execute("""
            SELECT ShiftID, Title, ShortName, IsGeneral, IsActive, IsCalendarActive, CreatedAt
            FROM Shifts ORDER BY Title ASC
        """)
    else:
        cursor.execute("""
            SELECT ShiftID, Title, ShortName, IsGeneral, IsActive, IsCalendarActive, CreatedAt
            FROM Shifts WHERE IsActive = 1 ORDER BY Title ASC
        """)
    rows = cursor.fetchall()

    # Tell the frontend, per shift, whether a calendar has ever been
    # generated for it (any year) so the "Configured / Not Configured"
    # badge doesn't need a second round trip per row.
    cursor.execute("SELECT DISTINCT ShiftID FROM ShiftCalendar")
    has_calendar_ids = {r[0] for r in cursor.fetchall()}

    conn.close()
    return [{
        "shift_id": r[0],
        "title": r[1],
        "short_name": r[2],
        "is_general": bool(r[3]),
        "is_active": bool(r[4]),
        "is_calendar_active": bool(r[5]),
        "has_calendar": r[0] in has_calendar_ids,
        "created_at": r[6].strftime("%Y-%m-%d %H:%M") if r[6] else None
    } for r in rows]

@app.post("/api/shifts")
def create_shift(
    title: str = Form(...),
    short_name: str = Form(...),
    is_general: bool = Form(...)
):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO Shifts (Title, ShortName, IsGeneral, IsActive, IsCalendarActive) "
            "OUTPUT INSERTED.ShiftID VALUES (?, ?, ?, 1, 1)",
            title, short_name, int(is_general)
        )
        shift_id = cursor.fetchone()[0]
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")
    conn.close()
    return {"success": True, "shift_id": shift_id, "message": "Shift created successfully."}

@app.patch("/api/shifts/{shift_id}/status")
def set_shift_status(shift_id: int, is_active: bool = Form(...)):
    """Soft activate/deactivate — the shift row and its ShiftCalendar rows
    are never touched, only hidden from the frontend when inactive."""
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("UPDATE Shifts SET IsActive = ? WHERE ShiftID = ?", int(is_active), shift_id)
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")
    conn.close()
    return {"success": True, "is_active": is_active,
            "message": "Shift activated." if is_active else "Shift deactivated."}

@app.patch("/api/shifts/{shift_id}/calendar-status")
def set_calendar_status(shift_id: int, is_calendar_active: bool = Form(...)):
    """Soft activate/deactivate the shift's calendar — ShiftCalendar rows
    are kept in the DB always, only hidden/ignored on the frontend when off."""
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("UPDATE Shifts SET IsCalendarActive = ? WHERE ShiftID = ?", int(is_calendar_active), shift_id)
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")
    conn.close()
    return {"success": True, "is_calendar_active": is_calendar_active,
            "message": "Calendar activated." if is_calendar_active else "Calendar deactivated."}

@app.delete("/api/shifts/{shift_id}")
def delete_shift(shift_id: int):
    """Hard delete — kept for backend/admin use only. Not called from the
    frontend anymore; use PATCH /status to deactivate instead."""
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM Shifts WHERE ShiftID = ?", shift_id)
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")
    conn.close()
    return {"success": True, "message": "Shift deleted successfully."}

@app.get("/api/shifts/{shift_id}/calendar")
def get_shift_calendar(shift_id: int, year: int = Query(...)):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT Date, StartTime, EndTime, IsOff, OverTheNight, TotalWorkingHours
        FROM ShiftCalendar
        WHERE ShiftID = ? AND Year = ?
        ORDER BY Date ASC
    """, shift_id, year)
    rows = cursor.fetchall()
    conn.close()
    return [{
        "date": str(r[0]),
        "start_time": str(r[1])[:-3] if r[1] else None,
        "end_time": str(r[2])[:-3] if r[2] else None,
        "is_off": bool(r[3]),
        "over_the_night": bool(r[4]),
        "total_hours": float(r[5]) if r[5] is not None else None
    } for r in rows]

@app.get("/api/shifts/{shift_id}/calendar-config")
def get_calendar_config(shift_id: int):
    """Returns the exact form values used the last time this shift's
    calendar was generated (so the Configure Calendar modal can reopen
    pre-filled with the real saved state — including the weekly-off /
    rotating-sequence checkboxes and the start-from-date + Sr# fields —
    instead of always resetting to blank defaults)."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT CalendarConfigJSON FROM Shifts WHERE ShiftID = ?", shift_id)
    row = cursor.fetchone()
    conn.close()
    if not row or not row[0]:
        return {"has_config": False}
    try:
        config = json.loads(row[0])
    except Exception:
        return {"has_config": False}
    config["has_config"] = True
    return config

@app.post("/api/shifts/generate-calendar")
def generate_calendar(
    shift_id: int = Form(...),
    year: int = Form(...),
    start_time: str = Form(None),
    end_time: str = Form(None),
    over_the_night: bool = Form(...),
    is_general: bool = Form(...),
    weekly_off_days: str = Form("[]"),
    is_holiday_seq: str = Form("[]"),
    start_from_jan1: bool = Form(False),
    jan1_seq_num: int = Form(1),
    start_from_date: bool = Form(False),
    custom_start_date: str = Form(None),
    custom_start_seq_num: int = Form(1)
):
    try:
        off_days = set(json.loads(weekly_off_days))
    except:
        off_days = set()

    try:
        holiday_seq = json.loads(is_holiday_seq)
        if len(holiday_seq) != 8:
            holiday_seq = [False] * 8
    except:
        holiday_seq = [False] * 8

    t_start = None
    t_end = None
    if start_time:
        try:
            t_start = datetime.strptime(start_time, "%H:%M").time()
        except ValueError:
            pass
    if end_time:
        try:
            t_end = datetime.strptime(end_time, "%H:%M").time()
        except ValueError:
            pass

    total_hours = None
    if t_start and t_end:
        dt_start = datetime.combine(date.min, t_start)
        dt_end = datetime.combine(date.min, t_end)
        diff_seconds = (dt_end - dt_start).total_seconds()
        if diff_seconds <= 0:
            diff_seconds += 24 * 3600
        total_hours = round(diff_seconds / 3600.0, 2)

    ref_date = date(year, 1, 1)
    ref_seq_num = 1

    if not is_general:
        if start_from_date:
            if not custom_start_date or not custom_start_seq_num:
                raise HTTPException(
                    status_code=400,
                    detail="Please select both a start date and a sequence number (Sr#) to start the rotation from."
                )
            try:
                ref_date = datetime.strptime(custom_start_date, "%Y-%m-%d").date()
                ref_seq_num = custom_start_seq_num
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid custom start date format. Must be YYYY-MM-DD")
        elif start_from_jan1:
            ref_date = date(year, 1, 1)
            ref_seq_num = jan1_seq_num

    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM ShiftCalendar WHERE ShiftID = ? AND Year = ?", shift_id, year)
        
        start_yr_date = date(year, 1, 1)
        end_yr_date = date(year, 12, 31)
        curr_date = start_yr_date
        
        rows_to_insert = []
        while curr_date <= end_yr_date:
            is_off = False
            if is_general:
                weekday = curr_date.weekday()
                is_off = (weekday in off_days)
            else:
                delta_days = (curr_date - ref_date).days
                seq_idx = (ref_seq_num - 1 + delta_days) % 8
                is_off = holiday_seq[seq_idx]

            s_time = t_start if not is_off else None
            e_time = t_end if not is_off else None
            tot_hrs = total_hours if not is_off else 0.0

            rows_to_insert.append((
                shift_id, year, curr_date, s_time, e_time,
                int(is_off), int(over_the_night), tot_hrs
            ))
            
            curr_date += timedelta(days=1)

        for row in rows_to_insert:
            cursor.execute("""
                INSERT INTO ShiftCalendar (ShiftID, Year, Date, StartTime, EndTime, IsOff, OverTheNight, TotalWorkingHours)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, *row)

        # Save the exact form the admin submitted so re-opening "Configure
        # Calendar" later can restore every field/checkbox exactly as saved,
        # instead of resetting to blank defaults.
        saved_config = {
            "year": year,
            "start_time": start_time,
            "end_time": end_time,
            "over_the_night": over_the_night,
            "is_general": is_general,
            "weekly_off_days": json.loads(weekly_off_days) if is_general else [],
            "is_holiday_seq": holiday_seq if not is_general else [],
            "start_from_jan1": start_from_jan1,
            "jan1_seq_num": jan1_seq_num,
            "start_from_date": start_from_date,
            "custom_start_date": custom_start_date,
            "custom_start_seq_num": custom_start_seq_num
        }
        cursor.execute(
            "UPDATE Shifts SET CalendarConfigJSON = ? WHERE ShiftID = ?",
            json.dumps(saved_config), shift_id
        )

        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=500, detail=f"Database error during calendar generation: {str(e)}")
        
    conn.close()
    return {"success": True, "message": f"Calendar for year {year} generated and saved successfully!"}


# ============ Serve the frontend pages ============
# Assumes this folder layout:
#   AttendanceSystem/
#   ├── backend/main.py   <- this file
#   └── frontend/login.html, dashboard.html, camera.html
FRONTEND_DIR = "../frontend"

@app.get("/")
def serve_login():
    return FileResponse(f"{FRONTEND_DIR}/login.html")

@app.get("/dashboard.html")
def serve_dashboard():
    return FileResponse(f"{FRONTEND_DIR}/dashboard.html")

@app.get("/camera.html")
def serve_camera():
    return FileResponse(f"{FRONTEND_DIR}/camera.html")

@app.get("/login.html")
def serve_login_page():
    return FileResponse(f"{FRONTEND_DIR}/login.html")

@app.get("/admin-dashboard.html")
def serve_admin_dashboard():
    return FileResponse(f"{FRONTEND_DIR}/admin-dashboard.html")

@app.get("/admin-employees.html")
def serve_admin_employees():
    return FileResponse(f"{FRONTEND_DIR}/admin-employees.html")

@app.get("/admin-detection-log.html")
def serve_admin_detection_log():
    return FileResponse(f"{FRONTEND_DIR}/admin-detection-log.html")

@app.get("/admin-analytics.html")
def serve_admin_analytics():
    return FileResponse(f"{FRONTEND_DIR}/admin-analytics.html")

@app.get("/admin-enrollment.html")
def serve_admin_enrollment():
    return FileResponse(f"{FRONTEND_DIR}/admin-enrollment.html")

@app.get("/admin-key-log.html")
def serve_admin_key_log():
    return FileResponse(f"{FRONTEND_DIR}/admin-key-log.html")
