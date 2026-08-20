-- Migration: shift activate/deactivate + calendar activate/deactivate + saved calendar config
-- Run this once against your existing database before deploying the updated backend.

ALTER TABLE Shifts ADD IsActive BIT NOT NULL DEFAULT 1;
ALTER TABLE Shifts ADD IsCalendarActive BIT NOT NULL DEFAULT 1;
ALTER TABLE Shifts ADD CalendarConfigJSON NVARCHAR(MAX) NULL;
