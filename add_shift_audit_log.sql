-- Migration: shift creation timestamp + shift assignment change history
-- Run this once against your existing database before deploying the updated backend.
-- Safe to re-run: each step checks whether it's already been applied.

-- 1) Record when each shift definition was created.
--    Existing rows get NOW() as a reasonable default; every future INSERT into
--    Shifts already omits this column, so it will keep defaulting to NOW().
IF COL_LENGTH('Shifts', 'CreatedAt') IS NULL
BEGIN
    ALTER TABLE Shifts ADD CreatedAt DATETIME NOT NULL DEFAULT GETDATE();
END
GO

-- 2) One row per shift assignment change (create, reassign, clear), for both
--    the single-employee and bulk-assign flows.
IF OBJECT_ID('ShiftAssignmentHistory', 'U') IS NULL
BEGIN
    CREATE TABLE ShiftAssignmentHistory (
        LogID       INT IDENTITY(1,1) PRIMARY KEY,
        EmployeeID  INT NOT NULL,
        OldShiftID  INT NULL,
        NewShiftID  INT NULL,
        ChangedBy   NVARCHAR(100) NOT NULL,
        ChangedAt   DATETIME NOT NULL DEFAULT GETDATE(),
        CONSTRAINT FK_ShiftAssignmentHistory_Employee
            FOREIGN KEY (EmployeeID) REFERENCES Employees(EmployeeID)
    );
END
GO

PRINT 'Shift audit log migration complete.';
