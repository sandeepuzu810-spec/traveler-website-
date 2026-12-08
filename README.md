# Mewar Tour & Travels – Python Backend (Flask + SQLite)

## Chalane ka tarika
```bash
pip install -r requirements.txt
cp .env.example .env      # Windows: copy .env.example .env  -> phir .env me apni values bharo
python app.py             # http://localhost:5000
```
- Website: http://localhost:5000
- Admin panel: http://localhost:5000/admin (login: ADMIN_USER / ADMIN_PASSWORD from .env)

## Kya-kya milta hai
| Route | Kaam |
|---|---|
| `GET /` | Website (frontend/index.html), .env se WhatsApp/phone/email apne-aap lag jaate hain |
| `POST /api/bookings` | Booking save (server-side validation, rate limit, honeypot) |
| `GET /api/cars`, `/api/cities` | Cars (seats ke saath) aur cities |
| `GET /admin` | Saari bookings, status filter, status badalna (New/Confirmed/Completed/Cancelled) |
| `GET /admin/export.csv` | Excel ke liye CSV download |
| `GET /api/admin/bookings` | JSON (admin login zaroori) |

Bookings `bookings.db` (SQLite) me save hoti hain. Cars/prices badalne ho to `app.py` me `CARS` aur
`frontend/index.html` ke `CARS` dono update karo.

## Deploy (production)
`gunicorn app:app` (Render / Railway / PythonAnywhere par chalega). Hamesha HTTPS use karo
kyunki admin login Basic Auth hai, aur `.env` ko kabhi GitHub par upload mat karo.
