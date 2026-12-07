<div align="center">

# 📚 DoujinHub

**Self-hosted Doujin & Manga Reader built with Flask, Bootstrap 5, Chart.js & MySQL**  
เว็บอ่านโดจินและมังงะแบบ Self-hosted พร้อมระบบ Admin, Auto-Scraper และ Dark/Light Mode

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/Flask-3.0-000000?logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![Bootstrap](https://img.shields.io/badge/Bootstrap-5.3-7952B3?logo=bootstrap&logoColor=white)](https://getbootstrap.com/)
[![MySQL](https://img.shields.io/badge/MySQL-8.0%20%2F%20utf8mb4-4479A1?logo=mysql&logoColor=white)](https://www.mysql.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-ec4899.svg)](LICENSE)
[![Live](https://img.shields.io/badge/Live-anime.nutthawut.dev-ec4899?logo=cloudflare&logoColor=white)](https://anime.nutthawut.dev)

[🇹🇭 ภาษาไทย](#-ภาษาไทย) • [🇬🇧 English](#-english) • [📸 Screenshots](#-screenshots) • [🚀 Quick Start](#-quick-start--วิธีติดตั้ง) • [🌐 Live Demo](https://anime.nutthawut.dev)

</div>

---

## 📸 Screenshots

> *หมายเหตุ: ภาพปกในตัวอย่างถูกเบลอไว้เพื่อความเหมาะสมบน GitHub Public / Cover thumbnails in these previews are blurred for SFW public display.*

| 🌙 Dark Mode (Default) | ☀️ Light Mode |
| :---: | :---: |
| ![Homepage Dark Mode](docs/screenshots/home-dark.png) | ![Homepage Light Mode](docs/screenshots/home-light.png) |

| 📊 Admin Dashboard (Chart.js) | 🤖 Live Scraper Control Panel |
| :---: | :---: |
| ![Admin Dashboard](docs/screenshots/admin-dashboard.png) | ![Admin Scraper](docs/screenshots/admin-scraper.png) |

---

## 🇹🇭 ภาษาไทย

### ทำไมถึงทำโปรเจกต์นี้
โปรเจกต์นี้ทำขึ้นมาเพื่อใช้เป็นเว็บอ่านโดจินส่วนตัว (Self-hosted) ที่โหลดไว ไม่มีโฆษณากวนใจ จัดหมวดหมู่/ศิลปิน/ซีรีส์ได้เป็นระเบียบ และมีหน้า Admin สำหรับคุมการดึงข้อมูลแบบเห็นสถานะ Real-time ไม่ต้องมานั่งรันสคริปต์เองทุกครั้ง

### ฟีเจอร์หลัก
- **หน้าเว็บ UI ทันสมัย & Responsive**: ออกแบบด้วย Bootstrap 5 + Custom CSS (Inter font, Liquid Glass navbar, smooth hover cards, ปุ่ม Scroll-to-Top มุมขวาล่าง) รองรับทั้ง Dark Mode (ค่าเริ่มต้น) และ Light Mode รวมถึงหน้า Error (`403` / `404` / `500`) แบบ Custom Glass
- **บุ๊กมาร์ก, ประวัติการอ่าน & สุ่มเรื่อง**: บันทึกเรื่องโปรด (`/favorites`), บันทึกหน้าล่าสุดที่อ่านอัตโนมัติพร้อมแถบ **อ่านต่อ (Continue Reading)** บนหน้าแรกและหน้าประวัติ (`/history`), และปุ่ม **สุ่มเรื่อง (`/random`)**
- **ค้นหาด่วนแบบ Real-time (`⌘K` / `Ctrl+K`)**: หน้าต่าง Quick Search สไตล์ Spotlight ค้นหาเรื่องได้ทันทีจากทุกหน้าด้วยคีย์ลัด พร้อมการนำทางด้วยคีย์บอร์ด
- **ตัวอ่านการ์ตูน (Reader)**: รองรับทั้งแบบเลื่อนยาว (Strip) และทีละหน้า (Single Page), สไลเดอร์เลื่อนหน้า (HUD Scrubber), โหลดรูปล่วงหน้า, บันทึกความคืบหน้าอัตโนมัติ, ปรับขนาด Fit Width และกดคีย์บอร์ดเปลี่ยนหน้าได้
- **จัดหมวดหมู่อัตโนมัติ**: แยก **Tags (หมวดหมู่ + ศิลปิน)** และ **Series (Parody)** อัตโนมัติจากชื่อเรื่อง พร้อมระบบค้นหาและเรียงลำดับ (ใหม่ล่าสุด / ยอดนิยม / วันที่ลงเว็บต้นทาง / จำนวนหน้า)
- **Admin Zone & Dashboard**: แสดงสถิติภาพรวมครบครัน (จำนวนเรื่อง, หน้า, ยอดวิว, ผู้ใช้, รายการโปรด, คิวรอ Scrape) พร้อมกราฟ Chart.js ที่สลับธีม Dark/Light ตามทันที, ตัวกรองสถานะ + **Bulk Actions** (เผยแพร่/ซ่อน/ลบหลายเรื่องพร้อมกัน), จัดการหมวดหมู่/ซีรีส์/ผู้ใช้ (พร้อมระบบป้องกันการลบหรือลดสิทธิ์ตัวเอง)
- **ระบบ Scraper แบบ Real-time**:
  - รองรับ Quick Scrape, Full Crawl, ดึงเฉพาะเรื่องที่เลือก และสั่งหยุดงานกลางคันได้ (Cancel)
  - มี Progress Bar อัปเดตสดแบบ Thread-safe ไม่ค้างแคช
  - ตั้งเวลา Auto-update อัตโนมัติด้วย APScheduler (ค่าเริ่มต้นทุก 60 นาที)
  - มี Danger Zone สำหรับเคลียร์งานที่ค้าง (Stuck Jobs) หรือล้างฐานข้อมูลทั้งหมดพร้อมยืนยัน 2 ชั้น
- **Hybrid Image Storage**: ดึงลิงก์รูปจากต้นทาง (ตั้ง `referrerpolicy="no-referrer"` ให้แล้ว) และมีปุ่ม **Cache** ในหน้า Admin เผื่ออยากโหลดรูปเก็บลงเครื่องตัวเอง

---

## 🇬🇧 English

### About the Project
**DoujinHub** is a lightweight, self-hosted doujin/manga reader built with Python (Flask) and MySQL. It was built for a clean, ad-free reading experience with automatic tag/series organization, an analytics-driven admin panel, and a real-time background scraper.

### Key Features
- **Modern Responsive UI**: Built on Bootstrap 5 with a custom Liquid Glass design system (Inter typography, glassmorphism sticky navbar, animated manga cards, floating scroll-to-top button), instant Dark/Light theme switching, and custom glass `403`/`404`/`500` error pages.
- **Bookmarks, Reading History & Random**: One-click **Favorites** (`/favorites`), automatic **Reading History** (`/history`) with a homepage **Continue Reading** strip, and a **Random** (`/random`) discovery shortcut.
- **Instant Live Search (`⌘K` / `Ctrl+K`)**: Spotlight-style quick search modal accessible from any page with debounced live results and full keyboard navigation.
- **Full-Featured Reader**: Supports vertical strip and single-page reading modes, bottom HUD page scrubber, image preloading, automatic reading-progress sync, fit-width toggle, and keyboard navigation.
- **Smart Categorization & Search**: Automatically extracts **Genres**, **Artists**, and **Series / Parody** tags, with full-text search and multi-mode sorting (newest added, posted date, most viewed, page count).
- **Upgraded Admin Zone & Dashboard**: Interactive theme-reactive Chart.js visualizations, expanded KPI cards (manga, pages, views, users, favorites, pending queue), status filtering & **Bulk Actions** (publish/unpublish/delete), instant tag/series filtering & deletion, and user management with self-demote/self-delete safeguards.
- **Real-Time Scraper Control**:
  - Supports Quick Scrape, Full-Site Crawl, selective fetching, and safe mid-run cancellation.
  - Thread-safe live progress tracking with cache-busted polling.
  - Background scheduled updates via APScheduler (configurable interval, default 60 minutes).
  - Built-in Danger Zone to clean up stuck jobs or reset database tables with two-step confirmation.
- **Hybrid Storage**: Serves remote image links with `referrerpolicy="no-referrer"` by default, with an optional per-title **Cache** action in Admin to download images locally.

---

## 📁 Project Structure / โครงสร้างโปรเจกต์

```text
doujin-hub/
├─ app/
│  ├─ __init__.py          # Flask app factory & blueprints
│  ├─ config.py            # Environment-based configuration (.env)
│  ├─ extensions.py        # SQLAlchemy & Flask-Login setup
│  ├─ models.py            # Database models (Manga, Page, Tag, Series, User, Favorite, ReadingHistory, ScrapeLog)
│  ├─ routes/              # main, auth, reader, admin, api blueprints
│  ├─ scraper/             # Web scraper (thread-safe progress) + APScheduler
│  ├─ templates/           # Jinja2 templates (frontend + admin shell)
│  └─ static/              # Custom CSS design system, JS, uploads/
├─ docs/
│  └─ screenshots/         # UI previews for README
├─ scripts/
│  ├─ init_db.py           # Create tables & initial admin user
│  ├─ scrape_now.py        # CLI runner for manual scraping
│  └─ fix_charset.py       # Helper to enforce utf8mb4 charset
├─ schema.sql              # Reference MySQL schema (utf8mb4)
├─ requirements.txt
├─ run.py                  # Local development entry point (port 9000)
└─ .env.example            # Environment variable template
```

---

## 🚀 Quick Start / วิธีติดตั้ง

### 1. Clone & Install Dependencies
```bash
git clone https://github.com/nutthawut10/doujin-hub.git
cd doujin-hub

python -m venv venv
# Windows (PowerShell)
.\venv\Scripts\Activate.ps1
# macOS / Linux
source venv/bin/activate

pip install -r requirements.txt
```

### 2. Configure Environment (`.env`)
```bash
# Windows
copy .env.example .env
# macOS / Linux
cp .env.example .env
```

Edit `.env` with your MySQL credentials and a strong `SECRET_KEY`:
```env
SECRET_KEY=your-random-secret-key
DB_HOST=localhost
DB_PORT=3306
DB_USER=root
DB_PASSWORD=your_db_password
DB_NAME=doujin
ADMIN_USERNAME=admin
ADMIN_PASSWORD=your_strong_admin_password
```

### 3. Initialize Database & Admin Account
```bash
python scripts/init_db.py
```
> Creates all tables automatically (UTF-8mb4) and seeds the initial admin user defined in `.env`.

### 4. Run the App
```bash
python run.py
```
- **Web App**: `http://localhost:9000`
- **Admin Login**: `http://localhost:9000/auth/login`

### 5. First Scrape (Optional CLI)
```bash
python scripts/scrape_now.py --pages 3
```
Or log in to **Admin → Scraper** and start a job directly from the web UI with live progress tracking.

---

## 🛠️ Production Notes / ข้อแนะนำเมื่อขึ้น Production

- Run behind a WSGI server such as **Gunicorn** (Linux) or **Waitress** (Windows) instead of Flask's built-in dev server.
- Always generate a strong random `SECRET_KEY` and change default admin credentials.
- If running multiple WSGI workers, move `SCRAPE_PROGRESS` from in-memory state to a shared store (e.g., Redis) or use a dedicated worker queue (Celery / RQ).

---

## ⚠️ Disclaimer / คำเตือน

This project is intended for **educational and personal self-hosted use only**. Please respect the `robots.txt`, rate limits, and Terms of Service of any source website.

โปรเจกต์นี้จัดทำขึ้นเพื่อการศึกษาและใช้งานส่วนตัวเท่านั้น โปรดเคารพ `robots.txt` และข้อกำหนดการใช้งานของเว็บไซต์ต้นทาง

---

## 📄 License

Distributed under the [MIT License](LICENSE).
