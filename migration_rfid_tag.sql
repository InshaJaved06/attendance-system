-- Adds RFID tag support to Employees, so a scanned tag can be matched to a
-- person the same way a recognized face already is. Nullable + unique: not
-- every employee needs a tag issued, but no two employees can share one.

ALTER TABLE Employees ADD RfidTagID VARCHAR(50) NULL;
GO

ALTER TABLE Employees
    ADD CONSTRAINT UQ_Employees_RfidTagID UNIQUE (RfidTagID);
GO
