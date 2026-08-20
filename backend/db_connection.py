import pyodbc

def get_connection():
    conn = pyodbc.connect(
        'DRIVER={ODBC Driver 17 for SQL Server};'
        'SERVER=DESKTOP-LAS3NVH\\SQLEXPRESS;'
        'DATABASE=AttendanceSystem;'
        'Trusted_Connection=yes;'
    )
    return conn

if __name__ == "__main__":
    try:
        conn = get_connection()
        print("Connected to SQL Server successfully!")
        conn.close()
    except Exception as e:
        print("Connection failed:", e)
