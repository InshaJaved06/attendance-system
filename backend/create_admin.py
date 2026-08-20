import sys
sys.path.append(r'c:\Users\user\Desktop\backup\backend')

from db_connection import get_connection


def main():
    conn = get_connection()
    cursor = conn.cursor()

    # Check if admin already exists
    cursor.execute("SELECT EmployeeID FROM Employees WHERE LOWER(Name) = 'admin'")
    row = cursor.fetchone()

    if row is None:
        cursor.execute(
            "INSERT INTO Employees (Name, Role, CreatedBy, IsActive) VALUES (?, ?, ?, ?)",
            'admin', 'System Admin', 'system', 1
        )
        conn.commit()
        print("Created 'admin' account in database.")
    else:
        print(f"'admin' account already exists with ID {row.EmployeeID}.")

    conn.close()


if __name__ == "__main__":
    main()