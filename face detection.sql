CREATE DATABASE AttendanceSystem;
GO
USE AttendanceSystem;
GO

CREATE TABLE Employees (
    EmployeeID INT IDENTITY(1,1) PRIMARY KEY,
    Name VARCHAR(100) NOT NULL,
    Role VARCHAR(50),
    DateJoined DATE DEFAULT GETDATE()
);
GO

CREATE TABLE FaceData (
    FaceID INT IDENTITY(1,1) PRIMARY KEY,
    EmployeeID INT FOREIGN KEY REFERENCES Employees(EmployeeID),
    FaceEncoding VARBINARY(MAX) NOT NULL,
    Photo VARBINARY(MAX)
);
GO
select * from FaceData;
CREATE TABLE AttendanceLog (
    LogID INT IDENTITY(1,1) PRIMARY KEY,
    EmployeeID INT FOREIGN KEY REFERENCES Employees(EmployeeID),
    LogDate DATE NOT NULL,
    TimeIn TIME,
    TimeOut TIME
);
GO

--to view the face id encoding and name and role
USE AttendanceSystem;

SELECT e.EmployeeID, e.Name, e.Role, f.FaceID
FROM Employees e
JOIN FaceData f ON e.EmployeeID = f.EmployeeID;

--to view the the in and out time
USE AttendanceSystem;

SELECT a.LogID, e.Name, a.LogDate, a.TimeIn, a.TimeOut
FROM AttendanceLog a
JOIN Employees e ON a.EmployeeID = e.EmployeeID
ORDER BY a.LogDate DESC, a.TimeIn DESC;

SELECT * FROM Employees;

--detectionlog table
USE AttendanceSystem;
CREATE TABLE DetectionLog (
    DetectionID INT IDENTITY(1,1) PRIMARY KEY,
    EmployeeID INT FOREIGN KEY REFERENCES Employees(EmployeeID),
    DetectionTime DATETIME DEFAULT GETDATE()
);
GO

SELECT * FROM DetectionLog;

--to view the detection time of each employee
USE AttendanceSystem;
SELECT d.EmployeeID, e.Name, d.DetectionTime
FROM DetectionLog d
JOIN Employees e ON d.EmployeeID = e.EmployeeID
ORDER BY d.EmployeeID ASC, d.DetectionTime ASC;

SELECT * FROM FaceData;

SELECT * FROM AttendanceLog;

ALTER TABLE Employees ADD CreatedAt DATETIME DEFAULT GETDATE(), CreatedBy NVARCHAR(50);

DELETE FROM FaceData WHERE EmployeeID = 1;
DELETE FROM DetectionLog WHERE EmployeeID = 1;
DELETE FROM AttendanceLog WHERE EmployeeID = 1;
DELETE FROM Employees WHERE EmployeeID = 1;

DELETE FROM FaceData;
DELETE FROM DetectionLog;
DELETE FROM AttendanceLog;
DELETE FROM Employees;
DBCC CHECKIDENT ('Employees', RESEED, 0);

SELECT * FROM Employees WHERE Name LIKE '%hr%' OR Role = 'HR';

SELECT EmployeeID, Name, Role FROM Employees WHERE Name = 'hr-01';

INSERT INTO Employees (Name, Role, CreatedBy) VALUES ('hr-01', 'HR Manager', 'admin');


INSERT INTO Employees (Name, Role, CreatedBy) VALUES ('hr-02', 'HR Manager', 'admin');

INSERT INTO Employees (Name, Role, CreatedBy) VALUES ('Zainab', 'Developer', 'hr-02');

--run this once to add per-record policy snapshot columns to AttendanceLog
--(Late Grace / Early Grace / Office Start / Office End actually in effect
-- when each day's status was calculated, so changing policy later does not
-- rewrite history)
USE AttendanceSystem;
ALTER TABLE AttendanceLog ADD
    OfficeStartUsed TIME NULL,
    LateGraceUsed TIME NULL,
    OfficeEndUsed TIME NULL,
    EarlyGraceUsed TIME NULL;
GO


--run this once to let HR/Admin configure the max overtime cap themselves
--(instead of it being fixed at 4.5 hrs in code)
USE AttendanceSystem;
ALTER TABLE GlobalPolicy ADD MaxOvertimeMinutes INT NULL;
ALTER TABLE EmployeePolicy ADD MaxOvertimeMinutes INT NULL;
GO
