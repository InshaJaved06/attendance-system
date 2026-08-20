-- Tracks which driver picked up which car key (RFID tag on the key ring)
-- and when. Separate from AttendanceLog on purpose: a driver checks in
-- once via face, but which KEY they take changes daily and isn't really
-- "attendance" — it's a key-checkout record that happens to be linked to
-- whichever driver most recently checked in.

CREATE TABLE KeyScanLog (
    LogID INT IDENTITY(1,1) PRIMARY KEY,
    EmployeeID INT FOREIGN KEY REFERENCES Employees(EmployeeID),
    KeyTagID VARCHAR(50) NOT NULL,
    ScanDate DATE NOT NULL DEFAULT CAST(GETDATE() AS DATE),
    ScanTime DATETIME NOT NULL DEFAULT GETDATE()
);
GO
