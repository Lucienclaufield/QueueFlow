import streamlit as st
import sqlite3
import hmac
import html
import json
import csv
import io
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import streamlit.components.v1 as components

# =========================================================
# KONFIGURASI (ubah di sini untuk menyesuaikan instansi)
# =========================================================
APP_NAME = "SiLoket"
APP_TAGLINE = "Sistem loket pelayanan: ambil nomor, lalu tunggu panggilan."
# Setiap layanan punya kode sendiri. Nomor antrean = KODE-URUT, mis. A-001, A-002, P-001.
# Urutan dimulai lagi dari 001 setiap hari untuk tiap layanan.
# Kode: 1-3 huruf/angka, harus unik, tanpa spasi atau tanda "-".
SERVICE_CODES = {
    "Layanan Umum": "U",
    "Administrasi": "A",
    "Pembayaran": "P",
    "Konsultasi": "K",
    "Layanan Lainnya": "L",
}
SERVICES = list(SERVICE_CODES)
SPEAK_NAME = True          # True: pengumuman suara menyebut nama pengunjung
TICKET_COOLDOWN_SEC = 15   # jeda minimal antar pengambilan nomor dari satu perangkat

# Zona waktu WIB (UTC+7). Server Streamlit Cloud memakai UTC,
# jadi waktu diset manual supaya jam dan tanggal tiket sesuai WIB.
WIB = timezone(timedelta(hours=7))

st.set_page_config(
    page_title=APP_NAME,
    page_icon="🏛️",
    layout="wide",
    initial_sidebar_state="collapsed"
)

DB_PATH = Path(__file__).with_name("siloket.db")

# Migrasi otomatis: database lama (queueflow.db) dipindah ke nama baru tanpa kehilangan data.
_OLD_DB = Path(__file__).with_name("queueflow.db")
if not DB_PATH.exists() and _OLD_DB.exists():
    try:
        for _suffix in ("", "-wal", "-shm"):
            _old = _OLD_DB.with_name(_OLD_DB.name + _suffix)
            if _old.exists():
                _old.rename(DB_PATH.with_name(DB_PATH.name + _suffix))
    except OSError:
        DB_PATH = _OLD_DB   # gagal memindah: tetap pakai file lama agar data aman

HARI = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
BULAN = ["Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli",
         "Agustus", "September", "Oktober", "November", "Desember"]


# =========================================================
# DATABASE
# =========================================================
def connect():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db():
    with connect() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS counters(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            active INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS tickets(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            number TEXT NOT NULL UNIQUE,
            visitor_name TEXT NOT NULL,
            service TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'waiting',
            created_at TEXT NOT NULL,
            called_at TEXT,
            completed_at TEXT,
            counter_id INTEGER,
            FOREIGN KEY(counter_id) REFERENCES counters(id)
        );

        CREATE TABLE IF NOT EXISTS announcements(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            number TEXT NOT NULL,
            visitor_name TEXT NOT NULL,
            counter_name TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """)
        if con.execute("SELECT COUNT(*) FROM counters").fetchone()[0] == 0:
            con.executemany(
                "INSERT INTO counters(name) VALUES (?)",
                [("Loket 01",), ("Loket 02",)]
            )


def now():
    return datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S")


def today():
    return datetime.now(WIB).date()


def close_stale_tickets():
    """Tiket menunggu/dilayani dari hari sebelumnya ditutup otomatis (status: dibatalkan)."""
    today_str = today().isoformat()
    with connect() as con:
        stale = con.execute(
            "SELECT 1 FROM tickets WHERE status IN ('waiting','serving') "
            "AND substr(created_at,1,10) < ? LIMIT 1",
            (today_str,)
        ).fetchone()
        if not stale:
            return 0
        cur = con.execute(
            "UPDATE tickets SET status='cancelled', completed_at=? "
            "WHERE status IN ('waiting','serving') AND substr(created_at,1,10) < ?",
            (now(), today_str)
        )
        return cur.rowcount


def reset_queue():
    """Reset manual: batalkan semua tiket aktif hari ini dan mulai nomor lagi dari 001.

    Tiket hari ini tetap tersimpan di riwayat; nomornya diberi akhiran '~jam'
    agar nomor 001 bisa dipakai lagi. Mengembalikan jumlah tiket yang dibatalkan.
    """
    today_str = today().isoformat()
    prefix = "Q" + today().strftime("%Y%m%d") + "-"
    suffix = "~" + datetime.now(WIB).strftime("%H%M%S")
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        cur = con.execute(
            "UPDATE tickets SET status='cancelled', completed_at=? "
            "WHERE status IN ('waiting','serving')",
            (now(),)
        )
        cancelled = cur.rowcount
        con.execute(
            "UPDATE tickets SET number = number || ? "
            "WHERE number LIKE ? AND number NOT LIKE '%~%'",
            (suffix, prefix + "%")
        )
        con.execute(
            "DELETE FROM announcements WHERE substr(created_at,1,10)=?",
            (today_str,)
        )
        return cancelled


def get_state():
    close_stale_tickets()
    with connect() as con:
        counters = [
            dict(r) for r in con.execute(
                "SELECT * FROM counters WHERE active=1 ORDER BY id"
            )
        ]
        waiting = [
            dict(r) for r in con.execute(
                "SELECT * FROM tickets WHERE status='waiting' ORDER BY id"
            )
        ]
        serving = [
            dict(r) for r in con.execute("""
                SELECT t.*, c.name AS counter_name
                FROM tickets t
                LEFT JOIN counters c ON c.id=t.counter_id
                WHERE t.status='serving'
                ORDER BY t.called_at
            """)
        ]

        for counter in counters:
            current = con.execute("""
                SELECT * FROM tickets
                WHERE counter_id=? AND status='serving'
                ORDER BY called_at LIMIT 1
            """, (counter["id"],)).fetchone()
            counter["current"] = dict(current) if current else None

        today_str = today().isoformat()
        avg_wait = con.execute("""
            SELECT AVG((julianday(called_at) - julianday(created_at)) * 1440)
            FROM tickets
            WHERE called_at IS NOT NULL AND substr(created_at,1,10)=?
        """, (today_str,)).fetchone()[0]
        stats = {
            "total": con.execute(
                "SELECT COUNT(*) FROM tickets WHERE substr(created_at,1,10)=?",
                (today_str,)
            ).fetchone()[0],
            "waiting": len(waiting),
            "serving": len(serving),
            "completed": con.execute("""
                SELECT COUNT(*) FROM tickets
                WHERE status='completed' AND substr(completed_at,1,10)=?
            """, (today_str,)).fetchone()[0],
            "avg_wait": round(avg_wait) if avg_wait is not None else None,
        }
        return counters, waiting, serving, stats


def get_ticket_status(number):
    """Status satu tiket + jumlah antrean di depannya."""
    with connect() as con:
        row = con.execute("""
            SELECT t.*, c.name AS counter_name
            FROM tickets t
            LEFT JOIN counters c ON c.id=t.counter_id
            WHERE t.number=?
        """, (str(number),)).fetchone()
        if not row:
            return None
        ticket = dict(row)
        ticket["ahead"] = 0
        if ticket["status"] == "waiting":
            ticket["ahead"] = con.execute(
                "SELECT COUNT(*) FROM tickets WHERE status='waiting' AND id<?",
                (ticket["id"],)
            ).fetchone()[0]
        return ticket


def get_latest_announcement():
    """Panggilan terakhir hari ini (untuk panel 'Sedang Dipanggil' dan layar TV)."""
    with connect() as con:
        row = con.execute("""
            SELECT a.id, a.number, a.visitor_name, a.counter_name, t.status
            FROM announcements a
            LEFT JOIN tickets t ON t.number=a.number
            WHERE substr(a.created_at,1,10)=?
            ORDER BY a.id DESC LIMIT 1
        """, (today().isoformat(),)).fetchone()
        return dict(row) if row else None


def service_code(service):
    """Kode layanan (mis. Administrasi -> A). Layanan tak dikenal memakai huruf pertamanya."""
    code = str(SERVICE_CODES.get(service, "")).upper().replace("-", "").replace(" ", "")
    if code:
        return code
    letters = [ch for ch in str(service).upper() if ch.isalnum()]
    return letters[0] if letters else "X"


def create_ticket(name, service):
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        # Nomor internal: Q20261203-A-001 (yang ditampilkan ke pengunjung: A-001).
        prefix = f"Q{today().strftime('%Y%m%d')}-{service_code(service)}-"
        count = con.execute(
            "SELECT COUNT(*) FROM tickets WHERE number LIKE ? AND number NOT LIKE '%~%'",
            (prefix + "%",)
        ).fetchone()[0]
        number = f"{prefix}{count + 1:03d}"
        con.execute("""
            INSERT INTO tickets(number, visitor_name, service, status, created_at)
            VALUES(?,?,?,'waiting',?)
        """, (number, name.strip(), service, now()))
        return number


def add_counter(name):
    with connect() as con:
        try:
            con.execute("INSERT INTO counters(name) VALUES(?)", (name.strip(),))
        except sqlite3.IntegrityError:
            raise ValueError("Nama loket sudah digunakan.")


def call_next(counter_id):
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        counter = con.execute(
            "SELECT * FROM counters WHERE id=? AND active=1",
            (counter_id,)
        ).fetchone()
        if not counter:
            raise ValueError("Loket tidak ditemukan.")

        busy = con.execute(
            "SELECT id FROM tickets WHERE counter_id=? AND status='serving'",
            (counter_id,)
        ).fetchone()
        if busy:
            raise ValueError("Selesaikan pengunjung yang sedang dilayani terlebih dahulu.")

        # Antrean berikutnya = tiket menunggu dengan nomor urut terkecil.
        ticket = con.execute("""
            SELECT * FROM tickets
            WHERE status='waiting'
            ORDER BY id ASC LIMIT 1
        """).fetchone()

        if not ticket:
            raise ValueError("Tidak ada antrean yang menunggu.")

        con.execute("""
            UPDATE tickets
            SET status='serving', called_at=?, counter_id=?
            WHERE id=?
        """, (now(), counter_id, ticket["id"]))
        ann = con.execute("""
            INSERT INTO announcements(number, visitor_name, counter_name, created_at)
            VALUES(?,?,?,?)
        """, (ticket["number"], ticket["visitor_name"], counter["name"], now()))

        return dict(ticket) | {"counter_name": counter["name"], "ann_id": ann.lastrowid}


def recall_ticket(counter_id):
    """Panggil ulang pengunjung yang sedang dilayani di loket ini."""
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("""
            SELECT t.number, t.visitor_name, c.name AS counter_name
            FROM tickets t
            JOIN counters c ON c.id=t.counter_id
            WHERE t.counter_id=? AND t.status='serving'
            ORDER BY t.called_at LIMIT 1
        """, (counter_id,)).fetchone()
        if not row:
            raise ValueError("Tidak ada pengunjung yang sedang dilayani di loket ini.")
        ann = con.execute("""
            INSERT INTO announcements(number, visitor_name, counter_name, created_at)
            VALUES(?,?,?,?)
        """, (row["number"], row["visitor_name"], row["counter_name"], now()))
        return dict(row) | {"ann_id": ann.lastrowid}


def finish_ticket(counter_id, status):
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        ticket = con.execute("""
            SELECT * FROM tickets
            WHERE counter_id=? AND status='serving'
            ORDER BY called_at LIMIT 1
        """, (counter_id,)).fetchone()

        if not ticket:
            raise ValueError("Tidak ada pengunjung yang sedang dilayani di loket ini.")

        con.execute("""
            UPDATE tickets SET status=?, completed_at=?
            WHERE id=?
        """, (status, now(), ticket["id"]))
        return dict(ticket)


def complete_ticket(counter_id):
    return finish_ticket(counter_id, "completed")


def skip_ticket(counter_id):
    """Pengunjung tidak hadir saat dipanggil."""
    return finish_ticket(counter_id, "skipped")


def get_history():
    with connect() as con:
        return [
            dict(r) for r in con.execute("""
                SELECT t.number, t.visitor_name, t.service, t.status,
                       c.name AS counter_name, t.created_at,
                       t.called_at, t.completed_at
                FROM tickets t
                LEFT JOIN counters c ON c.id=t.counter_id
                WHERE t.status IN ('completed','skipped','cancelled')
                ORDER BY t.completed_at DESC
            """)
        ]


def _minutes(a, b):
    return f"(julianday({a}) - julianday({b})) * 1440"


def get_report_earliest():
    """Tanggal tiket paling awal di database (date), atau None bila kosong."""
    with connect() as con:
        r = con.execute("SELECT MIN(substr(created_at,1,10)) FROM tickets").fetchone()
    try:
        return datetime.strptime(r[0], "%Y-%m-%d").date() if r and r[0] else None
    except ValueError:
        return None


def get_report(start, end):
    """Rekap rentang tanggal (start dan end berformat 'YYYY-MM-DD', keduanya ikut dihitung):
    ringkasan, per layanan, per loket, per hari, dan rincian tiket."""
    with connect() as con:
        con.row_factory = sqlite3.Row
        summary = dict(con.execute(f"""
            SELECT COUNT(*) AS total,
                   SUM(status='completed') AS completed,
                   SUM(status='skipped') AS skipped,
                   SUM(status='cancelled') AS cancelled,
                   AVG(CASE WHEN called_at IS NOT NULL THEN {_minutes('called_at','created_at')} END) AS avg_wait,
                   AVG(CASE WHEN status='completed' AND called_at IS NOT NULL
                            THEN {_minutes('completed_at','called_at')} END) AS avg_service
            FROM tickets WHERE substr(created_at,1,10) BETWEEN ? AND ?
        """, (start, end)).fetchone())
        summary = {k: (v or 0) if k in ("total", "completed", "skipped", "cancelled") else v
                   for k, v in summary.items()}

        per_service = [dict(r) for r in con.execute(f"""
            SELECT service, COUNT(*) AS total,
                   SUM(status='completed') AS completed,
                   SUM(status='skipped') AS skipped,
                   SUM(status='cancelled') AS cancelled,
                   AVG(CASE WHEN called_at IS NOT NULL THEN {_minutes('called_at','created_at')} END) AS avg_wait
            FROM tickets WHERE substr(created_at,1,10) BETWEEN ? AND ?
            GROUP BY service ORDER BY total DESC, service
        """, (start, end))]

        per_counter = [dict(r) for r in con.execute(f"""
            SELECT c.name AS counter, COUNT(*) AS called,
                   SUM(t.status='completed') AS completed,
                   SUM(t.status='skipped') AS skipped,
                   AVG(CASE WHEN t.status='completed' THEN {_minutes('t.completed_at','t.called_at')} END) AS avg_service
            FROM tickets t JOIN counters c ON c.id=t.counter_id
            WHERE substr(t.created_at,1,10) BETWEEN ? AND ? AND t.called_at IS NOT NULL
            GROUP BY c.id ORDER BY c.id
        """, (start, end))]

        per_day = [dict(r) for r in con.execute("""
            SELECT substr(created_at,1,10) AS day, COUNT(*) AS total,
                   SUM(status='completed') AS completed,
                   SUM(status='skipped') AS skipped,
                   SUM(status='cancelled') AS cancelled
            FROM tickets WHERE substr(created_at,1,10) BETWEEN ? AND ?
            GROUP BY day ORDER BY day
        """, (start, end))]

        detail = [dict(r) for r in con.execute("""
            SELECT t.number, t.visitor_name, t.service, t.status,
                   c.name AS counter_name, t.created_at, t.called_at, t.completed_at
            FROM tickets t LEFT JOIN counters c ON c.id=t.counter_id
            WHERE substr(t.created_at,1,10) BETWEEN ? AND ? ORDER BY t.id
        """, (start, end))]
    return summary, per_service, per_counter, per_day, detail


# =========================================================
# UTILITAS TEKS
# =========================================================
def _e(x):
    """Escape teks dari pengguna agar aman dimasukkan ke HTML."""
    return html.escape(str(x))


def js_str(s):
    """String aman untuk disisipkan ke dalam <script>."""
    return json.dumps(s).replace("</", "<\\/")


def short_no(number):
    """Q20261203-A-001 -> A-001  (format lama Q20261203-012 -> 012)"""
    parts = str(number).split("-")
    return "-".join(parts[1:]) if len(parts) > 1 else str(number)


def mask_name(name):
    name = str(name).strip()
    if len(name) <= 2:
        return name[:1] + "•"
    return name[0] + "•" * min(len(name) - 2, 6) + name[-1]


def terbilang(n):
    sat = ["nol", "satu", "dua", "tiga", "empat", "lima", "enam",
           "tujuh", "delapan", "sembilan", "sepuluh", "sebelas"]
    if n < 12:
        return sat[n]
    if n < 20:
        return sat[n - 10] + " belas"
    if n < 100:
        return sat[n // 10] + " puluh" + ("" if n % 10 == 0 else " " + sat[n % 10])
    if n < 200:
        return "seratus" + ("" if n % 100 == 0 else " " + terbilang(n % 100))
    if n < 1000:
        return sat[n // 100] + " ratus" + ("" if n % 100 == 0 else " " + terbilang(n % 100))
    return " ".join(sat[int(d)] for d in str(n))


def spoken_number(number):
    """A-001 -> 'A, satu' ; 012 -> 'dua belas'"""
    short = short_no(number)
    letter, _, digits = short.rpartition("-")
    try:
        words = terbilang(int(digits))
    except ValueError:
        return short
    return f"{letter}, {words}" if letter else words


def spoken_text(number, name, counter):
    num = spoken_number(number)
    who = f", atas nama {name}" if (SPEAK_NAME and name) else ""
    return f"Nomor antrean {num}{who}. Silakan menuju {counter}."


def fmt_tanggal(ts):
    try:
        d = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        return f"{d.day} {BULAN[d.month - 1]} {d.year}", d.strftime("%H:%M")
    except (ValueError, TypeError):
        return str(ts), ""


def fmt_menit(x):
    return "—" if x is None else f"{x:.1f} mnt"


def fmt_tgl(d):
    """date -> '3 Desember 2026'"""
    return f"{d.day} {BULAN[d.month - 1]} {d.year}"


def fmt_periode(start, end):
    return fmt_tgl(start) if start == end else f"{fmt_tgl(start)} s.d. {fmt_tgl(end)}"


def csv_safe(value):
    """Cegah formula injection saat CSV dibuka di Excel."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


# =========================================================
# TEMA (otomatis / terang / gelap)
# =========================================================
LIGHT = {
    "bg": "#F4F8FF", "card": "#FFFFFF", "ink": "#0B2A5B", "muted": "#5B6B8C", "line": "#DCE6F7",
    "btn": "#1D4ED8", "btn-hover": "#1E40AF", "blue": "#1D4ED8", "blue-soft": "#E8F0FF",
    "green": "#15803D", "green-soft": "#E3F6EA", "amber": "#B45309", "amber-soft": "#FEF3DC",
    "red": "#B91C1C", "red-soft": "#FDE8E8", "gray": "#5B6B8C", "gray-soft": "#EEF1F6",
    "shadow": "rgba(29,78,216,.12)", "input": "#FFFFFF", "scheme": "light",
}
DARK = {
    "bg": "#0A1020", "card": "#111B31", "ink": "#E8EEFB", "muted": "#98A8C8", "line": "#23324F",
    "btn": "#3B66F0", "btn-hover": "#5B80F5", "blue": "#7FA2FF", "blue-soft": "rgba(127,162,255,.14)",
    "green": "#4ADE80", "green-soft": "rgba(74,222,128,.14)", "amber": "#FBBF24", "amber-soft": "rgba(251,191,36,.14)",
    "red": "#F87171", "red-soft": "rgba(248,113,113,.14)", "gray": "#98A8C8", "gray-soft": "rgba(152,168,200,.14)",
    "shadow": "rgba(0,0,0,.40)", "input": "#0D1629", "scheme": "dark",
}
THEME_LABELS = {"Otomatis": "auto", "Terang": "light", "Gelap": "dark"}


def _vars(p):
    return "".join(f"--{k}:{v};" for k, v in p.items() if k != "scheme") + f"color-scheme:{p['scheme']};"


def root_css(theme):
    if theme == "dark":
        return ":root{" + _vars(DARK) + "}"
    if theme == "light":
        return ":root{" + _vars(LIGHT) + "}"
    return (":root{" + _vars(LIGHT) + "}"
            "@media (prefers-color-scheme: dark){:root{" + _vars(DARK) + "}}")


def get_theme():
    label = st.session_state.get("theme_label")
    if label in THEME_LABELS:
        return THEME_LABELS[label]
    t = st.query_params.get("theme", "auto")
    return t if t in ("auto", "light", "dark") else "auto"


def theme_picker():
    keys = list(THEME_LABELS)
    inverse = {v: k for k, v in THEME_LABELS.items()}
    choice = st.radio(
        "Tema", keys, index=keys.index(inverse[get_theme()]),
        horizontal=True, key="theme_label", label_visibility="collapsed"
    )
    theme = THEME_LABELS.get(choice, "auto")
    if st.query_params.get("theme", "auto") != theme:
        st.query_params["theme"] = theme


# =========================================================
# STYLE
# =========================================================
CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap');
__ROOT__

/* ---------- Dasar ---------- */
.stApp, .stApp p, .stApp label, .stApp li, .stApp h1, .stApp h2, .stApp h3,
.stApp input, .stApp textarea, .stApp button, .stApp [data-testid="stMarkdownContainer"],
.stApp [data-testid="stCaptionContainer"], .stApp [data-baseweb="select"] div {
  font-family:'Plus Jakarta Sans', system-ui, sans-serif;
}
.stApp { background:var(--bg); color:var(--ink); }
.block-container { max-width:__MAXW__; padding-top:2rem; padding-bottom:3rem; }
[data-testid="stToolbar"], #MainMenu, footer { display:none !important; }
[data-testid="stHeader"] { background:transparent; }
[data-testid="stHeaderActionElements"], [data-testid="stHeadingActionElements"] { display:none !important; }
.stApp p, .stApp label, .stApp li, .stApp span { color:var(--ink); }
[data-testid="stCaptionContainer"] p { color:var(--muted); }
hr { border-color:var(--line) !important; }
::placeholder { color:var(--muted) !important; opacity:.8 !important; }

/* ---------- Header & judul ---------- */
.qf-brand { display:flex; align-items:center; gap:.85rem; margin-bottom:.25rem; }
.qf-logo { width:44px; height:44px; border-radius:12px; background:var(--btn); color:#fff;
  display:flex; align-items:center; justify-content:center; font-weight:800; font-size:1.4rem;
  box-shadow:0 6px 16px var(--shadow); }
.qf-title { font-size:1.7rem; font-weight:800; letter-spacing:-0.03em; color:var(--ink); line-height:1.1; }
.qf-sub { color:var(--muted); font-size:.95rem; margin:.1rem 0 1.4rem 0; }
.qf-h1 { font-size:2rem; font-weight:800; letter-spacing:-0.03em; color:var(--ink); margin:1.2rem 0 .1rem; }
.qf-section { font-size:1.2rem; font-weight:800; margin:1.8rem 0 .8rem; color:var(--ink); letter-spacing:-0.02em; }
.qf-foot { margin-top:2.4rem; padding-top:1rem; border-top:1px solid var(--line); color:var(--muted); font-size:.8rem; }

/* ---------- Form, input, dropdown ---------- */
[data-testid="stForm"] { background:var(--card); border:1px solid var(--line); border-radius:20px;
  padding:1.4rem 1.4rem 1.1rem; box-shadow:0 8px 30px var(--shadow); }
/* Semua lapisan kolom input & dropdown ikut tema (latar, teks, caret, autofill) */
[data-baseweb="input"], [data-baseweb="input"] > div, [data-baseweb="base-input"],
[data-baseweb="textarea"], [data-baseweb="textarea"] > div,
[data-baseweb="select"] > div, [data-baseweb="select"] > div > div,
[data-testid="stTextInput"] > div > div, [data-testid="stSelectbox"] > div > div {
  background:var(--input) !important; background-color:var(--input) !important; color:var(--ink) !important; }
[data-baseweb="input"], [data-baseweb="textarea"], [data-baseweb="select"] > div {
  border:1.5px solid var(--line) !important; border-radius:12px !important; }
[data-baseweb="input"] > div, [data-baseweb="base-input"], [data-baseweb="select"] > div > div {
  border:none !important; border-radius:12px !important; }
[data-baseweb="input"]:focus-within, [data-baseweb="textarea"]:focus-within, [data-baseweb="select"]:focus-within > div {
  border-color:var(--blue) !important; box-shadow:0 0 0 3px var(--blue-soft) !important; }
input, textarea, [data-baseweb="select"] input {
  color:var(--ink) !important; -webkit-text-fill-color:var(--ink) !important;
  caret-color:var(--ink) !important; background:transparent !important; }
input::placeholder, textarea::placeholder { color:var(--muted) !important; -webkit-text-fill-color:var(--muted) !important; opacity:.85 !important; }
input:disabled, textarea:disabled { -webkit-text-fill-color:var(--muted) !important; opacity:.7 !important; }
input:-webkit-autofill, input:-webkit-autofill:hover, input:-webkit-autofill:focus {
  -webkit-box-shadow:0 0 0 1000px var(--input) inset !important;
  -webkit-text-fill-color:var(--ink) !important; caret-color:var(--ink) !important;
  transition:background-color 9999s ease-out 0s; }
[data-baseweb="select"] div, [data-baseweb="select"] span { color:var(--ink) !important; }
[data-baseweb="select"] svg, [data-baseweb="input"] svg { fill:var(--muted) !important; color:var(--muted) !important; }
[data-baseweb="popover"], [data-baseweb="popover"] > div, [data-baseweb="popover"] ul,
[data-baseweb="menu"], [role="listbox"] {
  background:var(--card) !important; border-radius:12px !important; }
[data-baseweb="popover"] li, [role="option"], [role="option"] div {
  background:transparent !important; color:var(--ink) !important; }
[data-baseweb="popover"] li:hover, [role="option"]:hover, [role="option"][aria-selected="true"] {
  background:var(--blue-soft) !important; }
/* Kolom isian tanggal / rentang tanggal: latar dan teks selalu dipasangkan (mengikuti tema) */
[data-testid="stDateInput"] div:not([data-testid="stWidgetLabel"], [data-testid="stWidgetLabel"] *) {
  background-color:var(--input) !important; }
[data-testid="stDateInput"] :is(div, span, input, p):not([data-testid="stWidgetLabel"], [data-testid="stWidgetLabel"] *) {
  color:var(--ink) !important; -webkit-text-fill-color:var(--ink) !important; caret-color:var(--ink) !important; }
[data-testid="stDateInput"] input { background:transparent !important; }
[data-testid="stDateInput"] input::placeholder { color:var(--muted) !important; -webkit-text-fill-color:var(--muted) !important; }
[data-testid="stDateInput"] svg { fill:var(--muted) !important; color:var(--muted) !important; }

/* Kalender pop-up: selalu terang dengan warna tetap, supaya terbaca di tema apa pun */
[data-baseweb="calendar"], [data-testid="stDateInputCalendar"],
[data-baseweb="popover"]:has([data-baseweb="calendar"]),
[data-baseweb="popover"]:has([data-baseweb="calendar"]) > div {
  background:#F4F8FF !important; color:#0B2A5B !important; border-radius:12px !important; }
:is([data-baseweb="calendar"], [data-testid="stDateInputCalendar"]) :is(div, span, button, abbr, p) {
  color:#0B2A5B; -webkit-text-fill-color:#0B2A5B; }
:is([data-baseweb="calendar"], [data-testid="stDateInputCalendar"]) :is([data-baseweb="select"], [data-baseweb="select"] div) {
  background:transparent !important; color:#0B2A5B !important; -webkit-text-fill-color:#0B2A5B !important; }
:is([data-baseweb="calendar"], [data-testid="stDateInputCalendar"]) svg { fill:#0B2A5B !important; color:#0B2A5B !important; }
:is([data-baseweb="calendar"], [data-testid="stDateInputCalendar"]) [role="columnheader"],
:is([data-baseweb="calendar"], [data-testid="stDateInputCalendar"]) abbr {
  color:#5B6B8C !important; -webkit-text-fill-color:#5B6B8C !important; }
:is([data-baseweb="calendar"], [data-testid="stDateInputCalendar"]) [aria-disabled="true"],
:is([data-baseweb="calendar"], [data-testid="stDateInputCalendar"]) [aria-disabled="true"] div {
  color:#8FA0BD !important; -webkit-text-fill-color:#8FA0BD !important; }
:is([data-baseweb="calendar"], [data-testid="stDateInputCalendar"]) [aria-selected="true"],
:is([data-baseweb="calendar"], [data-testid="stDateInputCalendar"]) [aria-selected="true"] :is(div, span) {
  color:#FFFFFF !important; -webkit-text-fill-color:#FFFFFF !important; }
/* Sembunyikan "Press Enter to submit form" dan penghitung karakter (batas 40 tetap berlaku) */
[data-testid="InputInstructions"], [data-testid="stTextInput"] [data-testid*="nstructions"] { display:none !important; }
label p { font-weight:600; font-size:.9rem; }

/* ---------- Tombol: primary = isi biru, secondary = outline ---------- */
button[data-testid^="stBaseButton-primary"], button[kind="primary"], button[kind="primaryFormSubmit"] {
  background:var(--btn); border:1.5px solid var(--btn); border-radius:12px; padding:.65rem 1.3rem;
  box-shadow:0 4px 14px var(--shadow);
  transition:transform .15s ease, box-shadow .15s ease, background .15s ease; }
button[data-testid^="stBaseButton-primary"] p, button[kind="primary"] p, button[kind="primaryFormSubmit"] p {
  color:#fff !important; font-weight:700; }
button[data-testid^="stBaseButton-primary"]:hover, button[kind="primary"]:hover, button[kind="primaryFormSubmit"]:hover {
  background:var(--btn-hover); border-color:var(--btn-hover); transform:translateY(-2px);
  box-shadow:0 10px 22px var(--shadow); }
button[data-testid^="stBaseButton-secondary"], button[kind="secondary"], button[kind="secondaryFormSubmit"] {
  background:var(--card); border:1.5px solid var(--line); border-radius:12px; padding:.65rem 1.3rem;
  transition:transform .15s ease, box-shadow .15s ease, border-color .15s ease, background .15s ease; }
button[data-testid^="stBaseButton-secondary"] p, button[kind="secondary"] p, button[kind="secondaryFormSubmit"] p {
  color:var(--blue) !important; font-weight:700; }
button[data-testid^="stBaseButton-secondary"]:hover, button[kind="secondary"]:hover, button[kind="secondaryFormSubmit"]:hover {
  background:var(--blue-soft); border-color:var(--blue); transform:translateY(-2px); box-shadow:0 8px 18px var(--shadow); }
button:active { transform:translateY(0) !important; }
button:disabled { opacity:.45 !important; cursor:not-allowed !important; transform:none !important; box-shadow:none !important; }

/* ---------- Radio jadi pil (navigasi admin & pilihan tema) ---------- */
[data-testid="stRadio"] [role="radiogroup"] { gap:.5rem; flex-wrap:wrap; }
[data-testid="stRadio"] label { background:var(--card); border:1.5px solid var(--line); border-radius:999px;
  padding:.4rem 1.1rem; margin:0; cursor:pointer; transition:all .15s ease; }
[data-testid="stRadio"] label:has(> div:nth-of-type(2)) > div:first-of-type { display:none; }
[data-testid="stRadio"] label:hover { border-color:var(--blue); background:var(--blue-soft); }
[data-testid="stRadio"] label p { font-weight:700; color:var(--ink); }
[data-testid="stRadio"] label:has(input:checked) { background:var(--btn); border-color:var(--btn); }
[data-testid="stRadio"] label:has(input:checked) p { color:#fff !important; }

/* ---------- Notifikasi ---------- */
.qf-notice { border-radius:14px; padding:.8rem 1rem; margin:.6rem 0; font-weight:600; font-size:.92rem;
  border-left:4px solid currentColor; }
.qf-notice.success { background:var(--green-soft); color:var(--green); }
.qf-notice.warning { background:var(--amber-soft); color:var(--amber); }
.qf-notice.error { background:var(--red-soft); color:var(--red); }
.qf-notice.info { background:var(--blue-soft); color:var(--blue); }

/* ---------- Kartu tiket ---------- */
.qf-ticket { max-width:460px; margin:1.6rem auto 0; background:var(--card); border:1px solid var(--line);
  border-radius:22px; overflow:hidden; box-shadow:0 14px 40px var(--shadow); }
.qf-ticket-top { background:var(--btn); text-align:center; padding:1.5rem 1rem 1.5rem; }
.qf-ticket-label { font-size:.72rem; font-weight:700; letter-spacing:.16em; text-transform:uppercase; opacity:.85; color:#fff !important; }
.qf-ticket-number { font-size:clamp(3.2rem, 16vw, 4.6rem); font-weight:800; letter-spacing:-.02em; line-height:1.05;
  font-variant-numeric:tabular-nums; margin-top:.2rem; color:#fff !important; }
.qf-ticket-code { font-size:.8rem; letter-spacing:.08em; opacity:.8; color:#fff !important; font-variant-numeric:tabular-nums; }
.qf-ticket-cut { position:relative; border-top:2px dashed var(--line); }
.qf-ticket-cut::before, .qf-ticket-cut::after { content:""; position:absolute; top:-12px; width:22px; height:22px;
  border-radius:50%; background:var(--bg); border:1px solid var(--line); }
.qf-ticket-cut::before { left:-12px; } .qf-ticket-cut::after { right:-12px; }
.qf-ticket-info { display:grid; grid-template-columns:repeat(3,1fr); gap:.8rem; padding:1.3rem 1.4rem .6rem; }
.qf-ticket-info span { display:block; font-size:.68rem; font-weight:700; letter-spacing:.08em; text-transform:uppercase; color:var(--muted); }
.qf-ticket-info b { display:block; font-size:.95rem; margin-top:.15rem; color:var(--ink); word-break:break-word; }
.qf-ticket-note { text-align:center; color:var(--muted); font-size:.85rem; padding:.5rem 1rem 1.4rem; }
.qf-ticket-note .qf-badge { margin-bottom:.45rem; }

/* ---------- Panel "Sedang dipanggil" ---------- */
.qf-now { background:var(--card); border:1px solid var(--line); border-radius:20px; padding:1.2rem 1.4rem;
  display:flex; align-items:center; justify-content:space-between; gap:1rem; flex-wrap:wrap;
  box-shadow:0 8px 30px var(--shadow); margin-bottom:.4rem; }
.qf-now-label { font-size:.72rem; font-weight:700; letter-spacing:.12em; text-transform:uppercase; color:var(--muted); }
.qf-now-number { font-size:2.6rem; font-weight:800; line-height:1.1; color:var(--blue); font-variant-numeric:tabular-nums; letter-spacing:-0.02em; }
.qf-now-code { font-size:.75rem; color:var(--muted); font-variant-numeric:tabular-nums; }
.qf-now-loket { background:var(--blue-soft); color:var(--blue); font-weight:700; padding:.5rem 1rem; border-radius:999px; }
.qf-now-empty .qf-now-number { color:var(--muted); opacity:.6; }
.qf-dot { display:inline-block; width:9px; height:9px; border-radius:50%; background:var(--green);
  margin-right:.5rem; animation:qf-pulse 1.6s infinite; }
@keyframes qf-pulse { 0%{box-shadow:0 0 0 0 rgba(34,160,90,.5);} 70%{box-shadow:0 0 0 9px rgba(34,160,90,0);} 100%{box-shadow:0 0 0 0 rgba(34,160,90,0);} }

/* ---------- Metrik ---------- */
.qf-metrics { display:grid; grid-template-columns:repeat(auto-fit, minmax(160px,1fr)); gap:.9rem; margin:.6rem 0 .4rem; }
.qf-metric { background:var(--card); border:1px solid var(--line); border-radius:16px; padding:1rem 1.1rem;
  border-left:5px solid var(--blue); box-shadow:0 4px 16px var(--shadow); }
.qf-metric span { display:block; font-size:.78rem; font-weight:600; color:var(--muted); }
.qf-metric b { display:block; font-size:2rem; font-weight:800; line-height:1.15; margin-top:.15rem;
  font-variant-numeric:tabular-nums; color:var(--ink); }
.qf-metric.green { border-left-color:var(--green); } .qf-metric.amber { border-left-color:var(--amber); }
.qf-metric.gray { border-left-color:var(--gray); }

/* ---------- Badge, baris antrean, kartu loket ---------- */
.qf-badge { display:inline-block; font-size:.75rem; font-weight:700; padding:.28rem .7rem; border-radius:999px; }
.qf-badge.green { background:var(--green-soft); color:var(--green); }
.qf-badge.amber { background:var(--amber-soft); color:var(--amber); }
.qf-badge.gray  { background:var(--gray-soft);  color:var(--gray); }
.qf-badge.blue  { background:var(--blue-soft);  color:var(--blue); }
.qf-badge.red   { background:var(--red-soft);   color:var(--red); }

.qf-item { display:flex; align-items:center; gap:1rem; background:var(--card); border:1px solid var(--line);
  border-radius:16px; padding:.9rem 1.1rem; margin-bottom:.6rem; transition:transform .15s ease, box-shadow .15s ease; }
.qf-item:hover { transform:translateY(-2px); box-shadow:0 8px 20px var(--shadow); }
.qf-item-num { font-size:1.1rem; font-weight:800; color:var(--blue); font-variant-numeric:tabular-nums; min-width:165px; }
.qf-item-meta { flex:1; }
.qf-item-meta b { display:block; color:var(--ink); }
.qf-item-meta span { font-size:.8rem; color:var(--muted); }
.qf-item-pos { background:var(--blue-soft); color:var(--blue); font-weight:800; border-radius:10px; padding:.3rem .65rem; font-size:.85rem; }
.qf-empty { text-align:center; color:var(--muted); padding:1.6rem 1rem; border:1.5px dashed var(--line);
  border-radius:16px; background:var(--card); opacity:.9; }

.qf-loket { background:var(--card); border:1px solid var(--line); border-radius:18px; padding:1.1rem 1.2rem;
  box-shadow:0 4px 16px var(--shadow); margin-bottom:.6rem; }
.qf-loket-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:.7rem; }
.qf-loket-name { font-size:1.15rem; font-weight:800; color:var(--ink); }
.qf-loket-body { font-size:.9rem; color:var(--muted); min-height:1.4rem; line-height:1.5; }
.qf-loket-body b { color:var(--ink); font-size:1.05rem; }

/* ---------- Tabel riwayat ---------- */
.qf-table-wrap { overflow-x:auto; border:1px solid var(--line); border-radius:14px; background:var(--card); margin-bottom:.8rem; }
.qf-table { width:100%; border-collapse:collapse; font-size:.88rem; }
.qf-table th { text-align:left; font-size:.7rem; letter-spacing:.07em; text-transform:uppercase; color:var(--muted);
  padding:.75rem .9rem; border-bottom:1px solid var(--line); white-space:nowrap; }
.qf-table td { padding:.65rem .9rem; border-bottom:1px solid var(--line); color:var(--ink); white-space:nowrap; }
.qf-table tr:last-child td { border-bottom:0; }
.qf-table tbody tr:hover td { background:var(--blue-soft); }

/* ---------- Layar antrean (TV) ---------- */
.qf-clock { text-align:right; color:var(--muted); font-weight:600; margin-bottom:.8rem; font-variant-numeric:tabular-nums; }
.qf-disp { display:grid; grid-template-columns:2fr 1fr; gap:1.1rem; }
@media (max-width:820px) { .qf-disp { grid-template-columns:1fr; } }
.qf-disp-main { background:var(--btn); border-radius:28px; padding:2.2rem 2rem; text-align:center; box-shadow:0 18px 50px var(--shadow); }
.qf-disp-main * { color:#fff !important; }
.qf-disp-label { letter-spacing:.2em; font-size:.9rem; font-weight:700; opacity:.85; text-transform:uppercase; }
.qf-disp-num { font-size:clamp(4rem, 13vw, 8.5rem); font-weight:800; line-height:1; letter-spacing:-.03em;
  font-variant-numeric:tabular-nums; margin:.4rem 0; }
.qf-disp-loket { display:inline-block; background:rgba(255,255,255,.18); padding:.5rem 1.5rem; border-radius:999px; font-weight:700; font-size:1.5rem; }
.qf-disp-code { opacity:.7; font-size:.9rem; margin-top:.9rem; }
.qf-disp-side { background:var(--card); border:1px solid var(--line); border-radius:28px; padding:1.5rem; }
.qf-side-title { font-size:.75rem; font-weight:700; letter-spacing:.14em; text-transform:uppercase; color:var(--muted); margin-bottom:.8rem; }
.qf-chips { display:flex; flex-wrap:wrap; gap:.5rem; margin-bottom:1rem; }
.qf-chip { background:var(--blue-soft); color:var(--blue); font-weight:800; border-radius:12px; padding:.4rem .85rem;
  font-variant-numeric:tabular-nums; font-size:1.2rem; }
.qf-side-count { color:var(--muted); font-size:.9rem; }
.qf-dl-grid { display:grid; grid-template-columns:repeat(auto-fit, minmax(220px,1fr)); gap:.9rem; margin-top:1.1rem; }
.qf-dl { background:var(--card); border:1px solid var(--line); border-radius:20px; padding:1.1rem 1.3rem; }
.qf-dl-name { font-weight:700; color:var(--muted); font-size:.95rem; }
.qf-dl-num { font-size:2.6rem; font-weight:800; color:var(--blue); font-variant-numeric:tabular-nums; line-height:1.15; }
.qf-dl-idle { font-size:1.1rem; font-weight:700; color:var(--green); padding:.8rem 0; }
</style>
"""


def inject_css(max_width="1100px"):
    st.markdown(
        CSS.replace("__ROOT__", root_css(get_theme())).replace("__MAXW__", max_width),
        unsafe_allow_html=True
    )


# =========================================================
# KOMPONEN TAMPILAN
# =========================================================
def _md(h):
    st.markdown(h, unsafe_allow_html=True)


def app_header(title=APP_NAME, subtitle=""):
    _md(
        f'<div class="qf-brand"><div class="qf-logo">{_e(title[:1])}</div>'
        f'<div class="qf-title">{_e(title)}</div></div>'
        f'<div class="qf-sub">{_e(subtitle)}</div>'
    )


def page_title(title, subtitle=""):
    _md(f'<div class="qf-h1">{_e(title)}</div><div class="qf-sub">{_e(subtitle)}</div>')


def section(text):
    _md(f'<div class="qf-section">{_e(text)}</div>')


def notice(kind, message):
    _md(f'<div class="qf-notice {_e(kind)}">{_e(message)}</div>')


def badge(text, warna="blue"):
    return f'<span class="qf-badge {_e(warna)}">{_e(text)}</span>'


def ticket_card(nomor, nama, layanan, waktu="", status_html="", catatan=""):
    waktu_html = f'<div><span>Waktu</span><b>{_e(waktu)}</b></div>' if waktu else '<div></div>'
    note = f'<div class="qf-ticket-note">{status_html}<br>{_e(catatan)}</div>' if (status_html or catatan) else ""
    _md(
        '<div class="qf-ticket">'
        '<div class="qf-ticket-top"><div class="qf-ticket-label">Nomor Antrean Anda</div>'
        f'<div class="qf-ticket-number">{_e(short_no(nomor))}</div>'
        f'<div class="qf-ticket-code">{_e(nomor)}</div></div>'
        '<div class="qf-ticket-cut"></div>'
        f'<div class="qf-ticket-info"><div><span>Nama</span><b>{_e(nama)}</b></div>'
        f'<div><span>Layanan</span><b>{_e(layanan)}</b></div>{waktu_html}</div>'
        f'{note}</div>'
    )


def now_serving(nomor=None, loket=None, aktif=True):
    if nomor:
        label = "Sedang Dipanggil" if aktif else "Terakhir Dipanggil"
        dot = '<span class="qf-dot"></span>' if aktif else ""
        _md(
            f'<div class="qf-now"><div><div class="qf-now-label">{dot}{label}</div>'
            f'<div class="qf-now-number">{_e(short_no(nomor))}</div>'
            f'<div class="qf-now-code">{_e(nomor)}</div></div>'
            f'<div class="qf-now-loket">{_e(loket or "")}</div></div>'
        )
    else:
        _md(
            '<div class="qf-now qf-now-empty"><div><div class="qf-now-label">Sedang Dipanggil</div>'
            '<div class="qf-now-number">—</div></div>'
            f'{badge("Belum ada panggilan", "gray")}</div>'
        )


def metric_row(items):
    """items: list of (label, nilai, warna) — warna: blue | green | amber | gray"""
    cells = "".join(
        f'<div class="qf-metric {_e(c)}"><span>{_e(l)}</span><b>{_e(v)}</b></div>'
        for l, v, c in items
    )
    _md(f'<div class="qf-metrics">{cells}</div>')


def queue_item(nomor, nama, layanan, masuk, posisi=None):
    pos = f'<div class="qf-item-pos">#{posisi}</div>' if posisi else ""
    _md(
        f'<div class="qf-item"><div class="qf-item-num">{_e(nomor)}</div>'
        f'<div class="qf-item-meta"><b>{_e(nama)}</b><span>{_e(layanan)} · Masuk {_e(masuk)}</span></div>{pos}</div>'
    )


def empty_state(text):
    _md(f'<div class="qf-empty">{_e(text)}</div>')


def loket_card(nama, current=None):
    if current:
        warna, label = "amber", "Sedang melayani"
        body = (
            f'<b>{_e(current["number"])}</b><br>{_e(current["visitor_name"])}'
            f' · {_e(current["service"])}'
        )
    else:
        warna, label = "green", "Tersedia"
        body = "Siap menerima antrean berikutnya."
    _md(
        f'<div class="qf-loket"><div class="qf-loket-head"><div class="qf-loket-name">{_e(nama)}</div>'
        f'{badge(label, warna)}</div><div class="qf-loket-body">{body}</div></div>'
    )


def html_table(headers, rows):
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{_e(c)}</td>" for c in row) + "</tr>" for row in rows
    )
    _md(f'<div class="qf-table-wrap"><table class="qf-table"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>')


def flash(kind, message):
    """Simpan pesan agar tetap tampil setelah st.rerun()."""
    st.session_state["flash"] = (kind, message)


def show_flash():
    item = st.session_state.pop("flash", None)
    if item:
        notice(*item)


def grid(items, per_row, render):
    """Tampilkan item dalam grid kolom; render(item) dipanggil di dalam kolom."""
    per_row = max(1, per_row)
    for start in range(0, len(items), per_row):
        cols = st.columns(per_row)
        for col, item in zip(cols, items[start:start + per_row]):
            with col:
                render(item)


def render_footer():
    _md('<div class="qf-foot">Tampilan</div>')
    theme_picker()


# =========================================================
# SUARA & CETAK (komponen JavaScript)
# =========================================================
ENGINE_JS = r'''
  var P = window;
  try { if (window.parent && window.parent.speechSynthesis) P = window.parent; } catch (e) {}

  // Mesin suara dijalankan di halaman utama (bukan di iframe), karena Streamlit
  // membuang iframe setiap halaman dirender ulang. Dengan begitu bunyi dan
  // ucapan kedua tidak terputus dan panggilan berikutnya tetap berbunyi.
  function makeEngine() {
    var E = { v: 4, seq: 0, ctx: null, played: {} };
    var synth = window.speechSynthesis, UT = window.SpeechSynthesisUtterance;
    var AC = window.AudioContext || window.webkitAudioContext;

    // Pengaturan suara tersimpan di browser perangkat ini (diatur dari menu Pengaturan suara).
    function cfg() {
      var c = { voice: '', rate: 0.9 };
      try {
        c.voice = window.localStorage.getItem('qf_voice') || '';
        var r = parseFloat(window.localStorage.getItem('qf_rate'));
        if (r >= 0.5 && r <= 1.5) c.rate = r;
      } catch (e) {}
      return c;
    }
    E.cfg = cfg;
    E.voices = function () {
      try { return synth ? (synth.getVoices() || []) : []; } catch (e) { return []; }
    };
    function pickVoice() {
      var vs = E.voices(), want = cfg().voice, i;
      if (want) {
        for (i = 0; i < vs.length; i++) { if (vs[i].voiceURI === want || vs[i].name === want) return vs[i]; }
      }
      for (i = 0; i < vs.length; i++) { if (/^id/i.test(vs[i].lang)) return vs[i]; }
      return null;
    }

    function getCtx() {
      try {
        if (!AC) return null;
        if (!E.ctx || E.ctx.state === 'closed') E.ctx = new AC();
        return E.ctx;
      } catch (e) { return null; }
    }

    // "Ding-dong" ~1.6 detik; pengumuman dimulai setelah bunyi selesai.
    function chime(token, done) {
      var ctx = getCtx(), finished = false;
      function finish() { if (!finished) { finished = true; done(); } }
      if (!ctx) { finish(); return; }
      function start() {
        if (finished || token !== E.seq) return;
        if (ctx.state !== 'running') { finish(); return; }
        var t0 = ctx.currentTime + 0.08;
        [[880, 0], [659, 0.55]].forEach(function (n) {
          [[1, 0.28], [2, 0.07]].forEach(function (h) {
            var o = ctx.createOscillator(), g = ctx.createGain();
            o.type = 'sine'; o.frequency.value = n[0] * h[0];
            o.connect(g); g.connect(ctx.destination);
            var t = t0 + n[1];
            g.gain.setValueAtTime(0.0001, t);
            g.gain.exponentialRampToValueAtTime(h[1], t + 0.02);
            g.gain.exponentialRampToValueAtTime(0.0001, t + 0.95);
            o.start(t); o.stop(t + 1.0);
          });
        });
        setTimeout(finish, 1700);
      }
      try {
        var p = ctx.resume && ctx.resume();
        if (p && p.then) {
          p.then(start, finish);
          setTimeout(function () { if (!finished && ctx.state !== 'running') finish(); }, 800);
        } else { start(); }
      } catch (e) { finish(); }
    }

    // Ucapan berurutan: yang berikutnya mulai setelah yang sebelumnya selesai.
    function speakTimes(token, text, times, say) {
      if (!synth || !UT) { say('Browser tidak mendukung suara'); return; }
      try { synth.cancel(); } catch (e) {}
      setTimeout(function () {
        if (token !== E.seq) return;
        var voice = pickVoice(), rate = cfg().rate, n = 0;
        function one() {
          if (token !== E.seq) return;
          n++;
          var u = new UT(text), moved = false;
          u.lang = voice && voice.lang ? voice.lang : 'id-ID';
          u.rate = rate;
          if (voice) u.voice = voice;
          E.utt = u;
          function next() {
            if (moved) return; moved = true;
            if (token !== E.seq) return;
            if (n < times) setTimeout(one, 700);
            else say(times > 1 ? 'Selesai diumumkan ' + times + 'x' : 'Selesai');
          }
          u.onstart = function () { if (token === E.seq) say(times > 1 ? 'Pengumuman ' + n + ' dari ' + times : 'Memutar suara…'); };
          u.onend = next;
          u.onerror = function (e) {
            if (e && e.error === 'not-allowed') { moved = true; say('Browser memblokir suara. Klik tombol lagi.'); }
            else if (e && (e.error === 'interrupted' || e.error === 'canceled')) { moved = true; }
            else { next(); }
          };
          synth.speak(u);
          setTimeout(next, 15000);
        }
        one();
      }, 250);
    }

    // manual=true: selalu diputar (tombol). Otomatis: hanya sekali per cid.
    // opts: { times: jumlah ucapan (default 2), nochime: true untuk melewati bunyi }
    E.play = function (text, cid, manual, report, opts) {
      opts = opts || {};
      var times = opts.times || 2;
      function say(s) { try { if (report) report(s); } catch (e) {} }
      if (!manual && cid !== null && E.played[cid]) { say('Sudah diumumkan 2x'); return; }
      if (cid !== null) E.played[cid] = true;
      var token = ++E.seq;
      say('Memutar…');
      try { if (synth) synth.cancel(); } catch (e) {}
      if (opts.nochime) { speakTimes(token, text, times, say); return; }
      chime(token, function () { if (token === E.seq) speakTimes(token, text, times, say); });
    };
    return E;
  }

  var E = null;
  try {
    E = P.__qfEng;
    if (!E || E.v !== 4) {
      E = P.eval ? P.eval('(' + makeEngine.toString() + ')')() : makeEngine();
      P.__qfEng = E;
    }
  } catch (e) { E = makeEngine(); }
'''

SPEAK_TMPL = """<!doctype html><html><head><meta charset="utf-8"><style>
__ROOT__
html,body{margin:0;background:transparent;font-family:system-ui,-apple-system,'Segoe UI',sans-serif;color:var(--ink)}
.bar{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
  background:var(--card);border:1px solid var(--line);border-radius:16px;padding:9px 14px}
.t{font-size:.68rem;font-weight:700;letter-spacing:.12em;text-transform:uppercase;color:var(--muted)}
.n{font-size:1rem;font-weight:800;color:var(--ink)}
.r{display:flex;align-items:center;gap:12px}
.st{font-size:.8rem;color:var(--muted)}
button{background:var(--card);color:var(--blue);border:1.5px solid var(--line);border-radius:10px;padding:7px 14px;
  font-weight:700;cursor:pointer;transition:all .15s ease}
button:hover{background:var(--blue-soft);border-color:var(--blue);transform:translateY(-1px)}
</style></head><body>__BAR__<script>
(function () {
  var TEXT = __TEXT__;
  var CID = __CID__;
  var statusEl = document.getElementById('st');
  function setStatus(s) { if (statusEl) statusEl.textContent = s; }
__ENGINE__
  var btn = document.getElementById('re');
  if (btn) btn.addEventListener('click', function () { E.play(TEXT, CID, true, setStatus); });
  E.play(TEXT, CID, false, setStatus);
})();
</script></body></html>"""


def speak_component(text, title, visible=True, call_id=None):
    """Bunyi 'ding-dong' lalu pengumuman suara (2x). Otomatis sekali per panggilan (call_id)."""
    bar = ""
    if visible:
        bar = (
            '<div class="bar"><div><div class="t">Sedang memanggil</div>'
            f'<div class="n">{_e(title)}</div></div>'
            '<div class="r"><span id="st" class="st">Memutar suara…</span>'
            '<button id="re">Putar suara lagi</button></div></div>'
        )
    page = (SPEAK_TMPL
            .replace("__ROOT__", root_css(get_theme()))
            .replace("__BAR__", bar)
            .replace("__TEXT__", js_str(text))
            .replace("__CID__", js_str(call_id) if call_id is not None else "null")
            .replace("__ENGINE__", ENGINE_JS))
    components.html(page, height=64 if visible else 0)


VOICE_TMPL = """<!doctype html><html><head><meta charset="utf-8"><style>
__ROOT__
html,body{margin:0;background:transparent;font-family:system-ui,-apple-system,'Segoe UI',sans-serif;color:var(--ink)}
.box{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px 16px}
label{display:block;font-size:.8rem;font-weight:700;color:var(--muted);margin:0 0 6px}
select{width:100%;box-sizing:border-box;background:var(--input);color:var(--ink);border:1.5px solid var(--line);
  border-radius:10px;padding:9px 10px;font-size:.95rem}
.row{display:flex;align-items:center;gap:12px;margin-top:12px}
input[type=range]{flex:1;accent-color:var(--btn)}
.rv{min-width:42px;text-align:right;font-weight:700;font-variant-numeric:tabular-nums}
button{background:var(--card);color:var(--blue);border:1.5px solid var(--line);border-radius:10px;padding:8px 16px;
  font-weight:700;cursor:pointer;transition:all .15s ease}
button:hover{background:var(--blue-soft);border-color:var(--blue)}
.n{font-size:.8rem;color:var(--muted);margin-top:8px;min-height:1em}
</style></head><body><div class="box">
<label for="v">Suara pengumuman</label><select id="v"></select>
<div class="row"><label for="r" style="margin:0">Kecepatan</label><input id="r" type="range" min="0.6" max="1.3" step="0.05"><span class="rv" id="rv"></span></div>
<div class="row"><button id="t">Coba suara</button><span class="n" id="s"></span></div>
<div class="n" id="n"></div>
</div><script>
(function () {
  var TEST = __TEST__;
__ENGINE__
  var sel = document.getElementById('v'), rate = document.getElementById('r'), rv = document.getElementById('rv');
  var note = document.getElementById('n'), stat = document.getElementById('s'), btn = document.getElementById('t');
  function save(k, v) { try { P.localStorage.setItem(k, v); } catch (e) {} }
  function setStat(x) { stat.textContent = x; }

  function fill() {
    var vs = E.voices();
    if (!vs.length) { note.textContent = 'Memuat daftar suara…'; return false; }
    var saved = E.cfg().voice, id = [], other = [];
    vs.forEach(function (v) { (/^id/i.test(v.lang) ? id : other).push(v); });
    sel.innerHTML = '';
    function add(list, label) {
      if (!list.length) return;
      var g = document.createElement('optgroup'); g.label = label;
      list.forEach(function (v) {
        var o = document.createElement('option');
        o.value = v.voiceURI || v.name;
        o.textContent = v.name + ' (' + v.lang + ')';
        if (saved && (o.value === saved || v.name === saved)) o.selected = true;
        g.appendChild(o);
      });
      sel.appendChild(g);
    }
    add(id, 'Bahasa Indonesia'); add(other, 'Bahasa lain');
    note.textContent = id.length ? '' : 'Perangkat ini tidak punya suara Indonesia. Pasang suara Indonesia di pengaturan sistem, atau pilih suara lain.';
    return true;
  }

  var tries = 0;
  if (!fill()) {
    var iv = setInterval(function () { if (fill() || ++tries > 25) clearInterval(iv); }, 300);
  }
  try { P.speechSynthesis.addEventListener('voiceschanged', fill); } catch (e) {}

  rate.value = E.cfg().rate; rv.textContent = Number(rate.value).toFixed(2) + 'x';
  sel.addEventListener('change', function () { save('qf_voice', sel.value); setStat('Tersimpan'); });
  rate.addEventListener('input', function () { rv.textContent = Number(rate.value).toFixed(2) + 'x'; save('qf_rate', rate.value); });
  btn.addEventListener('click', function () { E.play(TEST, null, true, setStat, { times: 1, nochime: true }); });
})();
</script></body></html>"""


def voice_settings_component():
    """Pilihan suara + kecepatan untuk layar TV; tersimpan di browser perangkat itu."""
    page = (VOICE_TMPL
            .replace("__ROOT__", root_css(get_theme()))
            .replace("__TEST__", js_str(spoken_text("Q20261203-A-001", "Contoh", "Loket 01")))
            .replace("__ENGINE__", ENGINE_JS))
    components.html(page, height=215)



PRINT_TMPL = """<!doctype html><html><head><meta charset="utf-8"><style>
__ROOT__
html,body{margin:0;background:transparent;font-family:system-ui,-apple-system,'Segoe UI',sans-serif}
.wrap{max-width:460px;margin:0 auto;padding:4px 2px}
button{width:100%;background:var(--card);color:var(--blue);border:1.5px solid var(--line);border-radius:12px;
  padding:12px 16px;font-weight:700;font-size:.95rem;cursor:pointer;transition:all .15s ease}
button:hover{background:var(--blue-soft);border-color:var(--blue);transform:translateY(-2px)}
</style></head><body><div class="wrap"><button id="p">Cetak Tiket</button></div><script>
(function () {
  var RECEIPT = __RECEIPT__;
  document.getElementById('p').addEventListener('click', function () {
    var f = document.createElement('iframe');
    f.style.cssText = 'position:fixed;right:0;bottom:0;width:0;height:0;border:0;visibility:hidden';
    document.body.appendChild(f);
    var d = f.contentWindow.document;
    d.open(); d.write(RECEIPT); d.close();
    setTimeout(function () {
      try { f.contentWindow.focus(); f.contentWindow.print(); } catch (e) {}
      setTimeout(function () { if (f.parentNode) f.parentNode.removeChild(f); }, 2000);
    }, 300);
  });
})();
</script></body></html>"""


def receipt_html(number, name, service, created_at):
    tanggal, jam = fmt_tanggal(created_at)
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>Tiket {_e(number)}</title><style>
@page {{ size: 80mm auto; margin: 0; }}
body {{ margin:0; padding:6mm 5mm; width:70mm; font-family:Arial,Helvetica,sans-serif; color:#000; text-align:center; }}
.brand {{ font-size:15pt; font-weight:800; letter-spacing:.5px; }}
.line {{ border-top:1.5px dashed #000; margin:4mm 0; }}
.lbl {{ font-size:8pt; letter-spacing:2px; text-transform:uppercase; }}
.big {{ font-size:48pt; font-weight:800; line-height:1.05; margin:2mm 0 1mm; }}
.code {{ font-size:9.5pt; letter-spacing:1px; }}
.row {{ display:flex; justify-content:space-between; font-size:9.5pt; margin:1.4mm 0; text-align:left; gap:4mm; }}
.row b {{ text-align:right; word-break:break-word; }}
.foot {{ font-size:8.5pt; line-height:1.45; margin-top:1mm; }}
</style></head><body>
<div class="brand">{_e(APP_NAME)}</div>
<div class="line"></div>
<div class="lbl">Nomor Antrean</div>
<div class="big">{_e(short_no(number))}</div>
<div class="code">{_e(number)}</div>
<div class="line"></div>
<div class="row"><span>Nama</span><b>{_e(name)}</b></div>
<div class="row"><span>Layanan</span><b>{_e(service)}</b></div>
<div class="row"><span>Tanggal</span><b>{_e(tanggal)}</b></div>
<div class="row"><span>Pukul</span><b>{_e(jam)}</b></div>
<div class="line"></div>
<div class="foot">Mohon menunggu hingga nomor Anda dipanggil.<br>Simpan tiket ini sampai layanan selesai.</div>
</body></html>"""


def print_button(number, name, service, created_at):
    page = (PRINT_TMPL
            .replace("__ROOT__", root_css(get_theme()))
            .replace("__RECEIPT__", js_str(receipt_html(number, name, service, created_at))))
    components.html(page, height=60)


# =========================================================
# BAGIAN LIVE (refresh otomatis jika didukung Streamlit)
# =========================================================
def live(run_every=5):
    def decorator(fn):
        frag = getattr(st, "fragment", None) or getattr(st, "experimental_fragment", None)
        if frag is not None:
            try:
                return frag(run_every=run_every)(fn)
            except TypeError:
                return fn
        return fn
    return decorator


def visitor_ticket_ref():
    """Tiket yang sedang dipantau: dari sesi (baru diambil) atau dari ?t= di alamat."""
    saved = st.session_state.get("visitor_last_ticket")
    if saved:
        return saved["number"], saved["name"], True
    number = st.query_params.get("t")
    if number:
        return str(number), None, False
    return None, None, False


@live(5)
def live_now_serving():
    last = get_latest_announcement()
    if last:
        now_serving(last["number"], last["counter_name"], aktif=(last["status"] == "serving"))
    else:
        now_serving()


@live(5)
def live_ticket():
    number, saved_name, is_owner = visitor_ticket_ref()
    if not number:
        return
    info = get_ticket_status(number)
    # Setelah reset, nomor bisa dipakai ulang orang lain: pemilik lama tidak boleh melihat tiket itu.
    if info is not None and is_owner and saved_name and info["visitor_name"] != saved_name:
        info = None
    if info is None:
        notice("warning", "Nomor antrean tidak ditemukan atau antrean sudah direset. Silakan ambil nomor baru.")
        return
    name = saved_name if (is_owner and saved_name) else mask_name(info["visitor_name"])

    if info["status"] == "serving":
        status_html = badge(f"Dipanggil — silakan menuju {info['counter_name']}", "green")
        catatan = "Segera datang ke loket yang disebutkan."
    elif info["status"] == "completed":
        status_html = badge("Selesai dilayani", "gray")
        catatan = "Terima kasih telah menggunakan layanan kami."
    elif info["status"] == "cancelled":
        status_html = badge("Antrean dibatalkan", "red")
        catatan = "Antrean telah ditutup atau direset petugas. Silakan ambil nomor baru."
    elif info["status"] == "skipped":
        status_html = badge("Nomor dilewati", "red")
        catatan = "Anda tidak hadir saat dipanggil. Silakan ambil nomor baru."
    elif info["ahead"] == 0:
        status_html = badge("Giliran Anda berikutnya", "amber")
        catatan = "Mohon bersiap, nomor Anda akan segera dipanggil."
    else:
        status_html = badge(f"{info['ahead']} antrean di depan Anda", "blue")
        catatan = "Mohon tunggu hingga nomor Anda dipanggil."

    ticket_card(
        info["number"], name, info["service"],
        waktu=info["created_at"][11:16],
        status_html=status_html, catatan=catatan
    )


def render_print_button():
    number, saved_name, is_owner = visitor_ticket_ref()
    if not number:
        return
    info = get_ticket_status(number)
    if info is None or info["status"] not in ("waiting", "serving"):
        return
    if is_owner and saved_name and info["visitor_name"] != saved_name:
        return
    name = saved_name if (is_owner and saved_name) else mask_name(info["visitor_name"])
    print_button(info["number"], name, info["service"], info["created_at"])


@live(4)
def live_display():
    counters, waiting, serving, stats = get_state()
    ann = get_latest_announcement()
    t = datetime.now(WIB)
    _md(
        f'<div class="qf-clock">{HARI[t.weekday()]}, {t.day} {BULAN[t.month - 1]} {t.year} · {t.strftime("%H:%M")}</div>'
    )

    if ann:
        aktif = ann["status"] == "serving"
        label = "Sedang Dipanggil" if aktif else "Terakhir Dipanggil"
        main = (
            f'<div class="qf-disp-label">{label}</div>'
            f'<div class="qf-disp-num">{_e(short_no(ann["number"]))}</div>'
            f'<div class="qf-disp-loket">{_e(ann["counter_name"])}</div>'
            f'<div class="qf-disp-code">{_e(ann["number"])}</div>'
        )
    else:
        main = (
            '<div class="qf-disp-label">Sedang Dipanggil</div>'
            '<div class="qf-disp-num">—</div>'
            '<div class="qf-disp-code">Belum ada panggilan</div>'
        )

    chips = "".join(f'<div class="qf-chip">{_e(short_no(w["number"]))}</div>' for w in waiting[:8])
    if not chips:
        chips = '<div class="qf-side-count">Tidak ada antrean menunggu.</div>'
    count_line = f'<div class="qf-side-count">{len(waiting)} antrean menunggu</div>' if waiting else ""

    lokets = ""
    for c in counters:
        cur = c["current"]
        if cur:
            inner = f'<div class="qf-dl-num">{_e(short_no(cur["number"]))}</div>'
        else:
            inner = '<div class="qf-dl-idle">Tersedia</div>'
        lokets += f'<div class="qf-dl"><div class="qf-dl-name">{_e(c["name"])}</div>{inner}</div>'

    _md(
        f'<div class="qf-disp"><div class="qf-disp-main">{main}</div>'
        f'<div class="qf-disp-side"><div class="qf-side-title">Antrean berikutnya</div>'
        f'<div class="qf-chips">{chips}</div>{count_line}</div></div>'
        f'<div class="qf-dl-grid">{lokets}</div>'
    )

    # Suara otomatis di layar TV: hanya jika diaktifkan dan ada panggilan baru.
    if st.session_state.get("display_sound") and ann:
        seen = st.session_state.get("display_seen", ann["id"])
        if ann["id"] != seen:
            st.session_state["display_seen"] = ann["id"]
            speak_component(
                spoken_text(ann["number"], ann["visitor_name"], ann["counter_name"]),
                f'{ann["number"]} → {ann["counter_name"]}',
                visible=False, call_id=ann["id"]
            )


# =========================================================
# AUTHENTICATION
# =========================================================
def get_admin_credentials():
    # Diatur lewat Streamlit Secrets: ADMIN_USERNAME dan ADMIN_PASSWORD.
    try:
        username = st.secrets["ADMIN_USERNAME"]
        password = st.secrets["ADMIN_PASSWORD"]
        return str(username), str(password)
    except Exception:
        return None, None


def admin_is_logged_in():
    return st.session_state.get("admin_authenticated", False)


def admin_login():
    page_title("Login Admin", "Masuk untuk mengelola antrean.")

    with st.form("admin_login_form"):
        username = st.text_input("Username", placeholder="Masukkan username admin")
        password = st.text_input(
            "Password",
            type="password",
            placeholder="Masukkan password admin"
        )
        submitted = st.form_submit_button(
            "Masuk",
            type="primary",
            use_container_width=True
        )

    if submitted:
        correct_username, correct_password = get_admin_credentials()
        if correct_username is None:
            notice("error", "Login admin belum dikonfigurasi. Hubungi pengelola sistem.")
        elif (
            hmac.compare_digest(username, correct_username)
            and hmac.compare_digest(password, correct_password)
        ):
            st.session_state["admin_authenticated"] = True
            st.rerun()
        else:
            notice("error", "Username atau password salah.")


# =========================================================
# BAGIAN LIVE ADMIN (terbarui otomatis tanpa refresh halaman)
# =========================================================
ADMIN_REFRESH_SEC = 3   # seberapa sering data admin dicek ulang


def render_waiting_list(waiting, limit):
    if waiting:
        for i, ticket in enumerate(waiting[:limit], start=1):
            queue_item(
                ticket["number"], ticket["visitor_name"], ticket["service"],
                ticket["created_at"][11:16], posisi=i
            )
        if len(waiting) > limit:
            st.caption(f"+ {len(waiting) - limit} antrean lainnya")
    else:
        empty_state("Belum ada antrean yang menunggu.")


@live(ADMIN_REFRESH_SEC)
def admin_dashboard_live():
    counters, waiting, serving, stats = get_state()
    t = datetime.now(WIB)
    st.caption(f"Data hari ini: {HARI[t.weekday()]}, {t.day} {BULAN[t.month - 1]} {t.year} · otomatis mulai dari nol setiap ganti hari · rekap hari lain ada di menu Laporan")

    metric_row([
        ("Total Pengunjung", stats["total"], "blue"),
        ("Menunggu", stats["waiting"], "amber"),
        ("Sedang Dilayani", stats["serving"], "green"),
        ("Selesai", stats["completed"], "gray"),
        ("Rata-rata Tunggu", f"{stats['avg_wait']} mnt" if stats["avg_wait"] is not None else "—", "blue"),
    ])

    section("Antrean yang Menunggu")
    render_waiting_list(waiting, 10)

    section("Status Loket")
    if counters:
        grid(counters, min(len(counters), 3),
             lambda c: loket_card(c["name"], c["current"]))
    else:
        empty_state("Belum ada loket aktif.")


@live(ADMIN_REFRESH_SEC)
def admin_calling_live():
    counters, waiting, serving, stats = get_state()

    section("Menunggu")
    render_waiting_list(waiting, 8)

    section("Loket")
    if not counters:
        notice("warning", "Belum ada loket aktif.")

    def render_call(counter):
        current = counter["current"]
        loket_card(counter["name"], current)

        if current:
            if st.button(
                "Selesai",
                key=f"complete_{counter['id']}",
                type="primary",
                use_container_width=True
            ):
                try:
                    complete_ticket(counter["id"])
                    flash("success", "Antrean selesai dilayani.")
                except ValueError as e:
                    flash("warning", str(e))
                st.rerun()
            c1, c2 = st.columns(2)
            with c1:
                if st.button(
                    "Panggil Lagi",
                    key=f"recall_{counter['id']}",
                    use_container_width=True,
                    help="Umumkan lagi nomor ini di layar TV (suara 2x)."
                ):
                    try:
                        row = recall_ticket(counter["id"])
                        flash("success", f"Memanggil lagi {row['number']} — suara diputar di layar TV.")
                    except ValueError as e:
                        flash("warning", str(e))
                    st.rerun()
            with c2:
                if st.button(
                    "Lewati",
                    key=f"skip_{counter['id']}",
                    use_container_width=True,
                    help="Pengunjung tidak hadir saat dipanggil."
                ):
                    try:
                        skip_ticket(counter["id"])
                        flash("warning", "Nomor dilewati karena pengunjung tidak hadir.")
                    except ValueError as e:
                        flash("warning", str(e))
                    st.rerun()
        else:
            if st.button(
                "Panggil Antrean Berikutnya",
                key=f"call_{counter['id']}",
                type="primary",
                use_container_width=True,
                disabled=not waiting
            ):
                try:
                    ticket = call_next(counter["id"])
                    flash("success", f"Memanggil {ticket['number']} — {ticket['visitor_name']}. Suara diputar di layar TV.")
                    st.rerun()
                except ValueError as e:
                    notice("warning", str(e))

    grid(counters, min(len(counters), 3), render_call)


@live(ADMIN_REFRESH_SEC)
def admin_counters_live():
    counters, waiting, serving, stats = get_state()
    section("Daftar Loket")
    if counters:
        grid(counters, min(len(counters), 3),
             lambda c: loket_card(c["name"], c["current"]))
    else:
        empty_state("Belum ada loket aktif.")


# =========================================================
# ROUTING
# =========================================================
init_db()
close_stale_tickets()

mode = st.query_params.get("mode", "visitor").lower()
if mode not in ("visitor", "admin", "display"):
    mode = "visitor"

if mode == "visitor":
    # -----------------------------------------------------
    # HALAMAN PENGUNJUNG
    # -----------------------------------------------------
    inject_css("560px")
    app_header(APP_NAME, APP_TAGLINE)

    live_now_serving()

    section("Ambil Nomor Antrean")
    st.caption("Masukkan nama Anda dan pilih layanan yang dibutuhkan.")

    with st.form("visitor_ticket_form", clear_on_submit=True):
        visitor_name = st.text_input(
            "Nama Pengunjung",
            placeholder="Masukkan nama lengkap",
            max_chars=40
        )
        service = st.selectbox(
            "Pilih Layanan", SERVICES,
            format_func=lambda s: f"{s} ({service_code(s)})"
        )
        submitted = st.form_submit_button(
            "Ambil Nomor Antrean",
            type="primary",
            use_container_width=True
        )

    if submitted:
        clean_name = visitor_name.strip()
        last_time = st.session_state.get("last_ticket_time", 0)
        if not clean_name:
            notice("error", "Nama pengunjung wajib diisi.")
        elif time.time() - last_time < TICKET_COOLDOWN_SEC:
            notice("warning", "Mohon tunggu beberapa detik sebelum mengambil nomor lagi.")
        else:
            number = create_ticket(clean_name, service)
            st.session_state["last_ticket_time"] = time.time()
            st.session_state["visitor_last_ticket"] = {
                "number": number,
                "name": clean_name,
                "service": service
            }
            st.query_params["t"] = number
            notice("success", "Nomor antrean berhasil dibuat.")

    live_ticket()
    render_print_button()
    render_footer()

elif mode == "display":
    # -----------------------------------------------------
    # LAYAR ANTREAN (untuk TV / monitor ruang tunggu)
    # -----------------------------------------------------
    inject_css("1400px")
    app_header(APP_NAME, "Layar antrean")

    sound_on = st.toggle("Aktifkan suara pengumuman di layar ini", key="display_sound")
    if sound_on:
        if "display_seen" not in st.session_state:
            latest = get_latest_announcement()
            st.session_state["display_seen"] = latest["id"] if latest else 0
    else:
        st.session_state.pop("display_seen", None)

    with st.expander("Pengaturan suara (pilih suara dan kecepatan)"):
        voice_settings_component()

    live_display()
    render_footer()

else:
    # -----------------------------------------------------
    # HALAMAN ADMIN - WAJIB LOGIN
    # -----------------------------------------------------
    if not admin_is_logged_in():
        inject_css("480px")
        app_header(APP_NAME, "Panel petugas")
        admin_login()
        render_footer()
    else:
        inject_css("1100px")

        header_left, header_right = st.columns([5, 1])
        with header_left:
            app_header(f"{APP_NAME} Admin", "Panel khusus petugas untuk mengelola antrean.")
        with header_right:
            if st.button("Keluar", use_container_width=True):
                st.session_state["admin_authenticated"] = False
                st.rerun()

        menu = st.radio(
            "Menu Admin",
            ["Dashboard", "Pemanggilan Antrean", "Manajemen Loket", "Riwayat", "Laporan"],
            horizontal=True,
            label_visibility="collapsed"
        )

        show_flash()

        if menu == "Dashboard":
            page_title("Dashboard", "Ringkasan aktivitas antrean hari ini. Terbarui otomatis.")
            admin_dashboard_live()
            st.caption("Layar untuk TV ruang tunggu: tambahkan ?mode=display di akhir alamat aplikasi.")

        elif menu == "Pemanggilan Antrean":
            page_title("Pemanggilan Antrean", "Panggil antrean berikutnya di setiap loket.")
            st.caption("Suara pemanggilan diputar di layar TV (?mode=display), bukan di halaman admin.")
            admin_calling_live()

        elif menu == "Manajemen Loket":
            page_title("Manajemen Loket", "Tambahkan loket untuk melayani antrean.")

            with st.form("add_counter_form"):
                counter_name = st.text_input(
                    "Nama Loket",
                    placeholder="Contoh: Loket 03",
                    max_chars=30
                )
                add_submitted = st.form_submit_button("Tambah Loket", type="primary")
                if add_submitted:
                    if not counter_name.strip():
                        notice("error", "Nama loket harus diisi.")
                    else:
                        try:
                            add_counter(counter_name)
                            flash("success", "Loket berhasil ditambahkan.")
                            st.rerun()
                        except ValueError as e:
                            notice("error", str(e))

            admin_counters_live()

            section("Reset Antrean")
            _, _w, _s, _st = get_state()
            st.caption(
                "Membatalkan semua antrean yang masih menunggu atau sedang dilayani, lalu nomor "
                "tiap layanan mulai lagi dari 001. Riwayat tetap tersimpan. "
                f"Saat ini: {len(_w)} menunggu, {len(_s)} sedang dilayani."
            )

            def _do_reset():
                try:
                    n = reset_queue()
                    flash("success", f"Antrean direset. {n} tiket dibatalkan, nomor mulai lagi dari 001.")
                except Exception:
                    flash("error", "Reset gagal. Coba lagi.")
                st.session_state["confirm_reset"] = False

            st.checkbox("Saya yakin ingin mereset antrean hari ini", key="confirm_reset")
            st.button(
                "Reset Antrean Hari Ini",
                disabled=not st.session_state.get("confirm_reset", False),
                on_click=_do_reset
            )

        elif menu == "Riwayat":
            page_title("Riwayat Antrean", "Antrean yang sudah selesai, dilewati, atau dibatalkan.")
            history = get_history()
            if history:
                status_label = {"completed": "Selesai", "skipped": "Dilewati", "cancelled": "Dibatalkan"}
                headers = ["Nomor", "Nama", "Layanan", "Loket", "Status", "Masuk", "Dipanggil", "Selesai"]

                def row_values(r):
                    return [
                        r["number"], r["visitor_name"], r["service"], r["counter_name"] or "—",
                        status_label.get(r["status"], r["status"]),
                        (r["created_at"] or "")[:16], (r["called_at"] or "")[:16], (r["completed_at"] or "")[:16],
                    ]

                html_table(headers, [row_values(r) for r in history[:200]])
                if len(history) > 200:
                    st.caption(f"Menampilkan 200 terbaru dari {len(history)} riwayat. Unduh CSV untuk data lengkap.")

                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(headers)
                for r in history:
                    writer.writerow([csv_safe(v) for v in row_values(r)])
                st.download_button(
                    "Unduh Riwayat (CSV)",
                    data=buf.getvalue().encode("utf-8-sig"),
                    file_name="riwayat_siloket.csv",
                    mime="text/csv"
                )
            else:
                empty_state("Belum ada riwayat antrean.")

        elif menu == "Laporan":
            page_title("Laporan", "Pilih tanggal di kalender untuk melihat rekap hari, minggu, atau bulan tertentu, lalu unduh untuk laporan.")

            hari_ini = today()
            awal_bulan = hari_ini.replace(day=1)
            batas_min = min(get_report_earliest() or hari_ini, awal_bulan)

            # Nilai awal: dari tanggal 1 bulan ini sampai hari ini.
            # Bila nilai tersimpan di luar batas (mis. data dihapus), kembali ke nilai awal.
            tersimpan = st.session_state.get("lap_range")
            if not (isinstance(tersimpan, tuple) and tersimpan
                    and all(batas_min <= d <= hari_ini for d in tersimpan)):
                st.session_state["lap_range"] = (awal_bulan, hari_ini)

            def _atur_rentang(a, b):
                mulai = max(a, batas_min)            # tidak boleh sebelum data tertua
                akhir = max(min(b, hari_ini), mulai)  # dan tidak boleh melewati hari ini
                st.session_state["lap_range"] = (mulai, akhir)

            bulan_lalu_akhir = awal_bulan - timedelta(days=1)
            pilihan_cepat = [
                ("Hari ini", hari_ini, hari_ini),
                ("Kemarin", hari_ini - timedelta(days=1), hari_ini - timedelta(days=1)),
                ("7 hari terakhir", hari_ini - timedelta(days=6), hari_ini),
                ("Bulan ini", awal_bulan, hari_ini),
                ("Bulan lalu", bulan_lalu_akhir.replace(day=1), bulan_lalu_akhir),
            ]
            kolom_cepat = st.columns(len(pilihan_cepat))
            for kol, (nama, a, b) in zip(kolom_cepat, pilihan_cepat):
                with kol:
                    st.button(nama, key=f"cepat_{nama}", on_click=_atur_rentang,
                              args=(a, b), use_container_width=True)

            rentang = st.date_input(
                "Rentang tanggal (klik tanggal awal, lalu tanggal akhir)",
                key="lap_range", min_value=batas_min, max_value=hari_ini,
                format="DD/MM/YYYY"
            )
            # Baru satu tanggal dipilih = rekap untuk satu hari itu.
            if isinstance(rentang, (tuple, list)):
                start, end = rentang[0], rentang[-1]
            else:
                start = end = rentang
            label_periode = fmt_periode(start, end)
            st.caption(f"Periode: {label_periode}")

            summary, per_service, per_counter, per_day, detail = get_report(
                start.isoformat(), end.isoformat()
            )

            if summary["total"] == 0:
                empty_state(f"Belum ada data antrean pada periode {label_periode}.")
            else:
                metric_row([
                    ("Total Masuk", summary["total"], "blue"),
                    ("Selesai", summary["completed"], "green"),
                    ("Dilewati", summary["skipped"], "amber"),
                    ("Dibatalkan", summary["cancelled"], "gray"),
                    ("Rata-rata Tunggu", fmt_menit(summary["avg_wait"]), "blue"),
                    ("Rata-rata Layanan", fmt_menit(summary["avg_service"]), "blue"),
                ])

                section("Per Layanan")
                html_table(
                    ["Layanan", "Kode", "Masuk", "Selesai", "Dilewati", "Dibatalkan", "Rata-rata tunggu"],
                    [[r["service"], service_code(r["service"]), r["total"], r["completed"] or 0,
                      r["skipped"] or 0, r["cancelled"] or 0, fmt_menit(r["avg_wait"])]
                     for r in per_service]
                )

                section("Per Loket")
                if per_counter:
                    html_table(
                        ["Loket", "Dipanggil", "Selesai", "Dilewati", "Rata-rata layanan"],
                        [[r["counter"], r["called"], r["completed"] or 0, r["skipped"] or 0,
                          fmt_menit(r["avg_service"])] for r in per_counter]
                    )
                else:
                    empty_state("Belum ada antrean yang dipanggil pada bulan ini.")

                section("Per Hari")
                html_table(
                    ["Tanggal", "Masuk", "Selesai", "Dilewati", "Dibatalkan"],
                    [[fmt_tanggal(r["day"] + " 00:00:00")[0], r["total"], r["completed"] or 0,
                      r["skipped"] or 0, r["cancelled"] or 0] for r in per_day]
                )

                # --- Unduhan CSV ---
                label = {"completed": "Selesai", "skipped": "Dilewati", "cancelled": "Dibatalkan",
                         "waiting": "Menunggu", "serving": "Dilayani"}
                rekap = io.StringIO()
                w = csv.writer(rekap)
                w.writerow([f"Laporan Antrean {APP_NAME}", label_periode])
                w.writerow([])
                w.writerow(["RINGKASAN"])
                w.writerow(["Total masuk", "Selesai", "Dilewati", "Dibatalkan", "Rata-rata tunggu (mnt)", "Rata-rata layanan (mnt)"])
                w.writerow([summary["total"], summary["completed"], summary["skipped"], summary["cancelled"],
                            "" if summary["avg_wait"] is None else round(summary["avg_wait"], 1),
                            "" if summary["avg_service"] is None else round(summary["avg_service"], 1)])
                w.writerow([])
                w.writerow(["PER LAYANAN"])
                w.writerow(["Layanan", "Kode", "Masuk", "Selesai", "Dilewati", "Dibatalkan", "Rata-rata tunggu (mnt)"])
                for r in per_service:
                    w.writerow([csv_safe(r["service"]), service_code(r["service"]), r["total"], r["completed"] or 0,
                                r["skipped"] or 0, r["cancelled"] or 0,
                                "" if r["avg_wait"] is None else round(r["avg_wait"], 1)])
                w.writerow([])
                w.writerow(["PER LOKET"])
                w.writerow(["Loket", "Dipanggil", "Selesai", "Dilewati", "Rata-rata layanan (mnt)"])
                for r in per_counter:
                    w.writerow([csv_safe(r["counter"]), r["called"], r["completed"] or 0, r["skipped"] or 0,
                                "" if r["avg_service"] is None else round(r["avg_service"], 1)])
                w.writerow([])
                w.writerow(["PER HARI"])
                w.writerow(["Tanggal", "Masuk", "Selesai", "Dilewati", "Dibatalkan"])
                for r in per_day:
                    w.writerow([r["day"], r["total"], r["completed"] or 0, r["skipped"] or 0, r["cancelled"] or 0])

                rinci = io.StringIO()
                w2 = csv.writer(rinci)
                w2.writerow(["Nomor", "Nama", "Layanan", "Loket", "Status", "Masuk", "Dipanggil", "Selesai"])
                for r in detail:
                    w2.writerow([csv_safe(r["number"]), csv_safe(r["visitor_name"]), csv_safe(r["service"]),
                                 csv_safe(r["counter_name"] or ""), label.get(r["status"], r["status"]),
                                 r["created_at"] or "", r["called_at"] or "", r["completed_at"] or ""])

                d1, d2 = st.columns(2)
                with d1:
                    st.download_button(
                        "Unduh Rekap (CSV)",
                        data=rekap.getvalue().encode("utf-8-sig"),
                        file_name=f"rekap_{start.isoformat()}_{end.isoformat()}.csv", mime="text/csv",
                        use_container_width=True, type="primary"
                    )
                with d2:
                    st.download_button(
                        "Unduh Rincian Tiket (CSV)",
                        data=rinci.getvalue().encode("utf-8-sig"),
                        file_name=f"rincian_{start.isoformat()}_{end.isoformat()}.csv", mime="text/csv",
                        use_container_width=True
                    )

        render_footer()
