# What changed in this update

## -6. Added: Shift audit log (creation + assignment history) + removed repeated confirm/alert popups
- **Run `add_shift_audit_log.sql` once against your database before deploying
  this backend.** It adds `Shifts.CreatedAt` and a new `ShiftAssignmentHistory`
  table. Safe to re-run.
- **Shift creation time**: the "Manage Shifts" table (Policy Settings tab)
  now has a "Created" column showing when each shift was defined.
- **Shift change history**: every single-assign and bulk-assign now writes a
  row to `ShiftAssignmentHistory` (old shift → new shift, who changed it,
  when) — including when a shift is cleared. New endpoint
  `GET /api/shift-history?employee_id=<id>` returns one employee's log (omit
  the param for everyone's, newest first). On the All Employees page, each
  row now has a **"Shift History"** link that opens this log in a small
  modal.
- **No more repeated OK/OK popups**: `admin-employees.html` replaced
  `alert()` everywhere and the `confirm()` before bulk-assign with a
  non-blocking toast in the corner — success and error messages now just
  fade in and out instead of demanding a click.

**Database:** run `add_shift_audit_log.sql`. **Files touched:**
`backend/main.py`, `frontend/admin-employees.html`,
`frontend/admin-dashboard.html`, new `add_shift_audit_log.sql`.

## -5. Added: Bulk Assign Shift (select multiple employees at once)
- **All Employees page** now has row checkboxes plus a header "select all"
  checkbox (only enabled for active employees).
- New **"Bulk Assign Shift"** card with quick-select buttons — *Select all
  present today*, *Select all absent today*, *Select all visible* (whatever
  the current search/tab filter shows), and *Clear selection* — plus a shift
  dropdown and an "Assign to Selected" button. Confirms before applying.
- New backend endpoint `PATCH /api/employees/shift/bulk` takes a
  comma-separated list of EmployeeIDs + one ShiftID and updates them all in
  one transaction. Same HR-isolation rule as the single-assign endpoint:
  an HR account's selection silently skips employees it doesn't own, and
  the result message reports how many were updated vs. skipped.
- Doesn't touch any employee's custom policy override, same as single-assign.

**Database:** none. **Files touched:** `backend/main.py`,
`frontend/admin-employees.html`.

## -4. Added: Assign Shift on the "All Employees" page + shift shown on employee dashboard
- **All Employees page** (`admin-employees.html`) now has an "Assign Shift"
  widget at the top: pick an employee from one dropdown, pick a shift from
  another, hit Assign. It only touches that employee's `ShiftID` — it never
  touches their custom policy override (if they have one).
- **New "Shift" column** in the Employees table itself, so Admin/HR can see
  at a glance who's on what shift ("— No shift —" if none assigned).
- **Employee's own dashboard** (`dashboard.html`) now shows their assigned
  shift name under their profile chip ("Shift: Day Shift" / "Shift: Not
  assigned").
- Deactivated shifts can't be assigned (server rejects it), and HR accounts
  can still only assign shifts to employees they themselves enrolled — same
  isolation rule used everywhere else. Admin can assign to anyone.

**Database:** none — `Employees.ShiftID` already existed. No migration needed.

**Files touched:** `backend/main.py` (new `PATCH
/api/employees/{employee_id}/shift` endpoint; `/api/employees`,
`/api/login/{employee_id}`, `/api/login-by-name/{name}` now also return
shift info), `frontend/admin-employees.html`, `frontend/dashboard.html`.

## -3. Fixed + Added: Shifts module — activate/deactivate, calendar save bug, view calendar
- **Activate/Deactivate a Shift** — soft delete only. Deactivated shifts
  disappear from the dashboard and the employee "Assign Shift" dropdown but
  stay fully in the database. Confirmation popup before either action.
- **Fixed: rest-day checkboxes not saving.** `openCalendarModal()` used to
  reset every checkbox/field to blank on every open instead of loading what
  was last saved. It now pulls the shift's last-saved calendar config and
  pre-fills everything — times, overnight toggle, weekly-off days, rotating
  sequence checkboxes, and the start-from-date settings.
- **Fixed: "start shift sequence from a given date" doing nothing.** The
  checkbox toggle logic checked the Jan-1 option first even after you'd
  just clicked the date option, so it silently reverted itself. Also added
  a required Sr# alongside the date (frontend + backend validation).
- **Added: View Calendar popup** — read-only month-wise calendar per shift,
  with month/year navigation. Rest days are shown in light red, working
  days in light blue with office start/end time underneath.
- **Added: Deactivate/Activate Calendar** — separate from deactivating the
  shift itself. Turns the calendar off for frontend use while keeping every
  row in `ShiftCalendar` untouched in the backend. Confirmation popup.
- **Reworked Existing Shifts table**: Shift Name, Short Name, Calendar
  Status badge (Configured / Not Configured / Deactivated), View Calendar,
  Configure Calendar, Shift activate/deactivate, Calendar activate/deactivate.
  Added a "Show deactivated shifts" toggle above the table.

**Database:** `Shifts` gets three new columns — `IsActive BIT DEFAULT 1`,
`IsCalendarActive BIT DEFAULT 1`, `CalendarConfigJSON NVARCHAR(MAX) NULL`.
Migration SQL is in `migration_shift_status.sql` at the project root — run
it once against your existing database.

**Files touched:** `backend/main.py`, `frontend/admin-dashboard.html`,
`migration_shift_status.sql` (new).

## -2. Changed: Policy Settings field order + Max Overtime is now HR/Admin-configurable
- **Reordered both Policy Settings forms** (Global and per-Employee override)
  to: Office Start + Office End together → Total Working Hours right below
  them → Late Grace + Early Grace together → Lunch Start + Lunch Return
  together → Overtime section at the bottom.
- **Overtime cap is no longer hardcoded at 4.5 hrs.** A new "Max Overtime
  Allowed (minutes/day)" field sits next to the existing "Overtime Minimum
  Threshold" field, in both the Global form and the per-employee override
  form. Whatever HR/Admin sets there is what gets enforced for that
  employee — 270 (4.5 hrs) is now only the fallback used if nobody has set
  a value yet, not a fixed limit.

**Database:** `GlobalPolicy` and `EmployeePolicy` both get a new nullable
`MaxOvertimeMinutes INT` column — migration is appended to the bottom of
`face detection.sql`, same as before, run it once.

**Files touched:** `backend/attendance.py`, `backend/main.py`,
`frontend/admin-dashboard.html`, `face detection.sql`.

## -1. Added: Save-As dialog on Excel/PDF export, live Total Hours in Policy Settings, overtime cap
- **Save location picker:** Excel/PDF export buttons now fetch the file
  and hand it to the browser's native "Save As" dialog (Chrome/Edge — via
  the File System Access API), so you choose exactly where each file goes
  instead of it silently landing in your default Downloads folder. On
  browsers that don't support this (Firefox, Safari), it falls back to a
  normal download.
- **Live Total Working Hours in Policy Settings:** both the Global Policy
  form and the Employee override form now show a read-only "Total Working
  Hours" field that recalculates instantly as you change Office Start /
  Office End — before you even hit Save, so you can see e.g. that moving
  from 8–4 to 9–6 changes 8h 0m → 9h 0m.
- **Overtime capped at 4.5 hrs/day:** `calculateOvertime()` now hard-caps
  at 270 minutes (4.5 hours) per employee per day, no matter how much
  later they actually stayed. This only affects records calculated from
  now on — existing stored `OvertimeMinutes` values aren't retroactively
  recalculated.

**Files touched:** `backend/attendance.py`, `frontend/admin-dashboard.html`.

## 0. Added: Per-record Office Start / Late Grace / Office End / Early Grace
Every existing "Total Working Hours" column recalculates live from whatever
policy applies to that employee *today* — that's intentional and unchanged.
But it also meant you couldn't tell what grace period was actually in
effect on, say, March 3rd if HR changed it since. Now each attendance
record stores a **snapshot** of the exact Office Start, Late Grace, Office
End, and Early Grace used to calculate that day's status, at the moment it
was calculated. Changing the policy later never rewrites this history.

**Database:** `AttendanceLog` has 4 new nullable columns — `OfficeStartUsed`,
`LateGraceUsed`, `OfficeEndUsed`, `EarlyGraceUsed`. Run the `ALTER TABLE`
at the bottom of `face detection.sql` once against your database.
Records created before this runs will show the *current* effective policy
in these columns as a fallback (clearly not a true historical snapshot,
since none was captured for them) — every record from now on is exact.

**Shows up in:**
- Attendance History table (4 new columns)
- Attendance History Excel export (4 new columns)
- Attendance History PDF export (4 new columns, columns narrowed slightly to fit)

**Files touched:** `backend/attendance.py`, `backend/main.py`,
`frontend/admin-dashboard.html`, `face detection.sql`.

## 1. Fixed: Export to Excel/PDF → "Internal Server Error"
`backend/requirements.txt` was missing `openpyxl` and `reportlab` — the two
libraries `main.py` actually uses to build the Excel/PDF files. If they were
never separately installed on your server, hitting Export threw an
unhandled Python error, and FastAPI turned that into a bare
"Internal Server Error" on the new tab.

**Fix:**
- Added `openpyxl` and `reportlab` to `backend/requirements.txt`.
- **You need to run this once** on your server/venv:
  ```
  pip install -r requirements.txt
  ```
  (or just `pip install openpyxl reportlab`)
- Also wrapped both export endpoints so that if a required package is ever
  missing again, you get a clear message ("Excel export is unavailable:
  the 'openpyxl' package isn't installed...") instead of a blank error page.

## 2. Added: "Total Working Hours" column
This is the **scheduled** shift length for an employee (Office End − Office
Start from whatever policy currently applies to them — their personal
override if HR set one, otherwise the global policy), recalculated fresh
every time it's read. Example: Office Start 08:00, HR sets Insha's personal
Office End to 16:00 → shows "8h 0m". If HR later changes it to 15:00, it
becomes "7h 0m" automatically — nothing else needs to be touched.

Shows up in:
- Attendance History table (new column)
- Attendance History Excel and PDF exports (new column)
- New "Employee Policy Overview" table (see #3)

## 3. Added: Employee Policy Overview table
In **Policy Settings** tab, below the existing global/override forms, there's
now a table listing every employee with the Office Start, Late Grace, Office
End, Early Grace, and computed Total Working Hours actually in effect for
them right now, plus whether that's their own custom override or the global
default. This refreshes automatically after you save either form, so you can
see/confirm exactly what got saved for who.

(The database already had `GlobalPolicy`/`EmployeePolicy` tables storing this
correctly — this just makes it visible in one place instead of having to
open each employee individually.)

## 4. Added: Sign Out button (admin dashboard)
A "Sign Out" button next to the admin name/avatar in the top bar. It clears
the stored session (`sessionStorage.adminIdentity`) and sends you back to
the login page — asks for confirmation first.

---

### Files touched
- `backend/requirements.txt`
- `backend/main.py`
- `frontend/admin-dashboard.html`

Everything else (kiosk, other frontend pages, SQL) is untouched from your
upload. `venv/`, `venv2/`, `kiosk/build/`, `kiosk/dist/`, and `.git/` were
left out of this zip since they're huge, machine-generated, and not source
— recreate the venv with `pip install -r requirements.txt` as usual.
