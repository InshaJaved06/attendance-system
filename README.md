<div align="center">

# 👁️ Smart Attendance System
### Face Recognition · Real-Time Detection · Zero Manual Entry

**A full-stack attendance platform that watches, recognizes, and logs — so you don't have to.**

![Python](https://img.shields.io/badge/Python-3.11-3776AB?style=for-the-badge&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?style=for-the-badge&logo=fastapi&logoColor=white)
![SQL Server](https://img.shields.io/badge/SQL_Server-Database-CC2927?style=for-the-badge&logo=microsoftsqlserver&logoColor=white)
![HTML5](https://img.shields.io/badge/HTML5-Frontend-E34F26?style=for-the-badge&logo=html5&logoColor=white)
![Status](https://img.shields.io/badge/Status-Active_Development-yellow?style=for-the-badge)

</div>

---

## 🚀 What Is This?

Forget punch cards, forget sign-in sheets, forget buddy-punching. This system uses **live facial recognition** to detect employees the moment they walk into frame, confirms their identity across multiple consecutive frames to avoid false positives, and logs attendance automatically — all through a browser-based admin dashboard with real-time bounding boxes drawn straight onto the video feed.

Point a camera at a doorway. Walk past it. You're marked present. That's it.

---

## ✨ Features

| Feature | Description |
|---|---|
| 🎯 **Live Face Detection** | Continuous camera stream with real-time bounding boxes around detected faces |
| 🧠 **Multi-Frame Confirmation** | Requires consecutive frame matches before confirming identity — kills false positives |
| ⏱️ **Smart Cooldown System** | Prevents duplicate attendance logs from the same face within a configurable window |
| 👤 **Admin Enrollment** | Simple web UI to enroll new employees straight into the recognition system |
| 📊 **Real-Time Dashboard** | View employee lists, detection logs, and attendance history live |
| 🖥️ **Kiosk Mode** | Packaged standalone kiosk app (PyInstaller) for dedicated attendance stations |
| 🌐 **LAN-Ready** | Runs on your local network — any device can hit the dashboard via host IP |
| 🔌 **REST API** | Clean FastAPI endpoints for detection, enrollment, and employee data |

---

## 🏗️ Architecture

```
┌─────────────────┐        ┌──────────────────┐        ┌─────────────────┐
│   Camera Feed    │  ───▶  │   FastAPI Backend │  ───▶  │   SQL Server DB  │
│  (Browser/Kiosk) │        │  Face Recognition  │        │ Employees + Logs │
└─────────────────┘        └──────────────────┘        └─────────────────┘
         │                          │
         ▼                          ▼
   Live Bounding Boxes      Admin Dashboard
   (Real-Time Overlay)      (HTML/JS Frontend)
```

**Backend** — Python + FastAPI serving recognition, enrollment, and employee endpoints
**Database** — SQL Server storing employee records and detection logs
**Frontend** — Static HTML/JS admin dashboard with live detection overlays
**Kiosk** — Standalone desktop build for always-on attendance stations

---

## 🛠️ Tech Stack

- **Backend:** Python, FastAPI, Uvicorn
- **Face Recognition:** Python-based recognition pipeline (frame-by-frame confidence matching)
- **Database:** Microsoft SQL Server
- **Frontend:** HTML, CSS, JavaScript
- **Packaging:** PyInstaller (kiosk build)

---

## 📦 Getting Started

### Prerequisites
- Python 3.11+
- SQL Server instance
- A webcam 📸

### Installation

```bash
# Clone the repo
git clone https://github.com/<your-username>/attendance-system.git
cd attendance-system/backend

# Set up virtual environment
python -m venv venv
venv\Scripts\activate        # Windows
source venv/bin/activate     # macOS/Linux

# Install dependencies
pip install -r requirements.txt
```

### Configuration
Create a `config.json` in the backend directory with your database connection details (this file is git-ignored — never commit real credentials).

### Run It

```bash
uvicorn main:app --host 0.0.0.0 --port 8000
```

Running with `--host 0.0.0.0` exposes it across your local network — access the dashboard from any device using your machine's local IP:

```
http://<your-local-ip>:8000
```

---

## 📡 API Highlights

| Endpoint | Method | Description |
|---|---|---|
| `/api/detect` | `POST` | Send a webcam frame, get back recognition results |
| `/api/employees` | `GET` | List all enrolled employees |
| `/api/employees/{id}/detections` | `GET` | Get detection history for a specific employee |
| `/admin-enrollment.html` | — | Enroll new employees via the browser |

---

## 🎥 How Detection Works

1. Camera captures a frame and sends it to `/api/detect`
2. Backend runs face recognition against enrolled employees
3. A match must repeat across `CONFIRM_FRAMES` consecutive frames before it's confirmed
4. Once confirmed, a bounding box turns **green** on the live feed and attendance is logged
5. A cooldown window prevents the same face from re-triggering a log immediately after

---

## 🗺️ Roadmap

- [ ] Server-side MJPEG streaming for smoother live detection
- [ ] Attendance analytics dashboard (charts, trends, lateness tracking)
- [ ] Multi-camera support
- [ ] Mobile-responsive admin UI

---

## 🤝 Contributing

Got ideas or found a bug? Open an issue or submit a PR — contributions are always welcome.

---

## 📄 License

This project is open for personal and educational use. Add a formal license (MIT, Apache 2.0, etc.) here if you plan to distribute it.

---

<div align="center">

**Built with 🧠, ☕, and way too many `git commit` messages.**

</div>
