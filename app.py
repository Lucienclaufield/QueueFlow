import streamlit as st
import sqlite3
import hmac
import html
import json
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
import pandas as pd
import streamlit.components.v1 as components

# =========================================================
# KONFIGURASI
# =========================================================
st.set_page_config(
    page_title="QueueFlow",
    page_icon="🎫",
    layout="wide",
    initial_sidebar_state="collapsed"
)

DB_PATH = Path(__file__).with_name("queueflow.db")

# Zona waktu WIB (UTC+7). Server Streamlit Cloud memakai UTC,
# jadi waktu diset manual supaya jam dan tanggal tiket sesuai WIB.
WIB = timezone(timedelta(hours=7))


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


def get_state():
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
        }
        return counters, waiting, serving, stats


def get_ticket_status(number):
    """Status satu tiket + jumlah antrean di depannya (untuk layar pengunjung)."""
    with connect() as con:
        row = con.execute("""
            SELECT t.*, c.name AS counter_name
            FROM tickets t
            LEFT JOIN counters c ON c.id=t.counter_id
            WHERE t.number=?
        """, (number,)).fetchone()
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


def get_last_called():
    """Tiket yang paling akhir dipanggil (untuk panel 'Sedang Dipanggil')."""
    with connect() as con:
        row = con.execute("""
            SELECT t.number, t.status, c.name AS counter_name
            FROM tickets t
            LEFT JOIN counters c ON c.id=t.counter_id
            WHERE t.called_at IS NOT NULL
            ORDER BY t.called_at DESC, t.id DESC LIMIT 1
        """).fetchone()
        return dict(row) if row else None


def create_ticket(name, service):
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        prefix = "Q" + today().strftime("%Y%m%d") + "-"
        count = con.execute(
            "SELECT COUNT(*) FROM tickets WHERE number LIKE ?",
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

        # FIFO global: tiket dengan ID terkecil dipanggil lebih dahulu.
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

        return dict(ticket) | {"counter_name": counter["name"]}


def complete_ticket(counter_id):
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
            UPDATE tickets SET status='completed', completed_at=?
            WHERE id=?
        """, (now(), ticket["id"]))
        return dict(ticket)


def get_history():
    with connect() as con:
        return [
            dict(r) for r in con.execute("""
                SELECT t.number, t.visitor_name, t.service,
                       c.name AS counter_name, t.created_at,
                       t.called_at, t.completed_at
                FROM tickets t
                LEFT JOIN counters c ON c.id=t.counter_id
                WHERE t.status='completed'
                ORDER BY t.completed_at DESC
            """)
        ]


# =========================================================
# STYLE (tema putih-biru)
# =========================================================
CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap');

:root{
  --bg:#F4F8FF; --card:#FFFFFF; --ink:#0B2A5B; --muted:#5B6B8C; --line:#DCE6F7;
  --blue:#1D4ED8; --blue-dark:#1E40AF; --blue-soft:#E8F0FF;
  --green:#15803D; --green-soft:#E3F6EA;
  --amber:#B45309; --amber-soft:#FEF3DC;
  --gray:#5B6B8C; --gray-soft:#EEF1F6;
}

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
h1, h2, h3 { color:var(--ink); font-weight:800; letter-spacing:-0.02em; }
.stApp p, .stApp label { color:var(--ink); }
[data-testid="stCaptionContainer"] p { color:var(--muted); }
hr { border-color:var(--line) !important; }
[data-testid="stAlert"] { border-radius:14px; }
[data-testid="stDataFrame"] { border:1px solid var(--line); border-radius:14px; overflow:hidden; }
[data-testid="stExpander"] details { background:var(--card); border:1px solid var(--line); border-radius:16px; }

/* ---------- Header & judul ---------- */
.qf-brand { display:flex; align-items:center; gap:.85rem; margin-bottom:.25rem; }
.qf-logo { width:44px; height:44px; border-radius:12px; background:var(--blue); color:#fff;
  display:flex; align-items:center; justify-content:center; font-weight:800; font-size:1.4rem;
  box-shadow:0 6px 16px rgba(29,78,216,.28); }
.qf-title { font-size:1.7rem; font-weight:800; letter-spacing:-0.03em; color:var(--ink); line-height:1.1; }
.qf-sub { color:var(--muted); font-size:.95rem; margin:.1rem 0 1.4rem 0; }
.qf-h1 { font-size:2rem; font-weight:800; letter-spacing:-0.03em; color:var(--ink); margin:1.2rem 0 .1rem; }
.qf-section { font-size:1.2rem; font-weight:800; margin:1.8rem 0 .8rem; color:var(--ink); letter-spacing:-0.02em; }

/* ---------- Form & input ---------- */
[data-testid="stForm"] { background:var(--card); border:1px solid var(--line); border-radius:20px;
  padding:1.4rem 1.4rem 1.1rem; box-shadow:0 8px 30px rgba(29,78,216,.07); }
[data-baseweb="input"] > div, [data-baseweb="base-input"], [data-baseweb="select"] > div {
  background:#fff !important; border:1.5px solid var(--line) !important; border-radius:12px !important; }
[data-baseweb="input"]:focus-within > div, [data-baseweb="select"]:focus-within > div {
  border-color:var(--blue) !important; box-shadow:0 0 0 3px rgba(29,78,216,.15) !important; }
input, textarea { color:var(--ink) !important; }
label p { font-weight:600; font-size:.9rem; }

/* ---------- Tombol: primary = isi biru, secondary = outline ---------- */
button[data-testid^="stBaseButton-primary"], button[kind="primary"], button[kind="primaryFormSubmit"] {
  background:var(--blue); border:1.5px solid var(--blue); border-radius:12px; padding:.65rem 1.3rem;
  box-shadow:0 4px 14px rgba(29,78,216,.25);
  transition:transform .15s ease, box-shadow .15s ease, background .15s ease; }
button[data-testid^="stBaseButton-primary"] p, button[kind="primary"] p, button[kind="primaryFormSubmit"] p {
  color:#fff !important; font-weight:700; }
button[data-testid^="stBaseButton-primary"]:hover, button[kind="primary"]:hover, button[kind="primaryFormSubmit"]:hover {
  background:var(--blue-dark); border-color:var(--blue-dark); transform:translateY(-2px);
  box-shadow:0 10px 22px rgba(29,78,216,.32); }

button[data-testid^="stBaseButton-secondary"], button[kind="secondary"], button[kind="secondaryFormSubmit"] {
  background:#fff; border:1.5px solid var(--line); border-radius:12px; padding:.65rem 1.3rem;
  transition:transform .15s ease, box-shadow .15s ease, border-color .15s ease, background .15s ease; }
button[data-testid^="stBaseButton-secondary"] p, button[kind="secondary"] p, button[kind="secondaryFormSubmit"] p {
  color:var(--blue) !important; font-weight:700; }
button[data-testid^="stBaseButton-secondary"]:hover, button[kind="secondary"]:hover, button[kind="secondaryFormSubmit"]:hover {
  background:var(--blue-soft); border-color:var(--blue); transform:translateY(-2px);
  box-shadow:0 8px 18px rgba(29,78,216,.15); }
button:active { transform:translateY(0) !important; }

/* ---------- Navigasi admin (radio horizontal jadi pil) ---------- */
[data-testid="stRadio"] [role="radiogroup"] { gap:.5rem; flex-wrap:wrap; }
[data-testid="stRadio"] label { background:#fff; border:1.5px solid var(--line); border-radius:999px;
  padding:.4rem 1.1rem; margin:0; cursor:pointer; transition:all .15s ease; }
[data-testid="stRadio"] label:has(> div:nth-of-type(2)) > div:first-of-type { display:none; }
[data-testid="stRadio"] label:hover { border-color:var(--blue); background:var(--blue-soft); }
[data-testid="stRadio"] label p { font-weight:700; color:var(--ink); }
[data-testid="stRadio"] label:has(input:checked) { background:var(--blue); border-color:var(--blue); }
[data-testid="stRadio"] label:has(input:checked) p { color:#fff !important; }

/* ---------- Kartu tiket ---------- */
.qf-ticket { max-width:460px; margin:1.6rem auto 0; background:#fff; border:1px solid var(--line);
  border-radius:22px; overflow:hidden; box-shadow:0 14px 40px rgba(29,78,216,.15); }
.qf-ticket-top { background:var(--blue); color:#fff; text-align:center; padding:1.5rem 1rem 1.6rem; }
.qf-ticket-label { font-size:.72rem; font-weight:700; letter-spacing:.14em; text-transform:uppercase; opacity:.85; color:#fff; }
.qf-ticket-number { font-size:clamp(1.7rem, 7vw, 2.5rem); font-weight:800; letter-spacing:.02em;
  font-variant-numeric:tabular-nums; margin-top:.35rem; color:#fff; }
.qf-ticket-cut { position:relative; border-top:2px dashed var(--line); }
.qf-ticket-cut::before, .qf-ticket-cut::after { content:""; position:absolute; top:-12px; width:22px; height:22px;
  border-radius:50%; background:var(--bg); border:1px solid var(--line); }
.qf-ticket-cut::before { left:-12px; } .qf-ticket-cut::after { right:-12px; }
.qf-ticket-info { display:grid; grid-template-columns:repeat(3,1fr); gap:.8rem; padding:1.3rem 1.4rem .6rem; }
.qf-ticket-info span { display:block; font-size:.68rem; font-weight:700; letter-spacing:.08em;
  text-transform:uppercase; color:var(--muted); }
.qf-ticket-info b { display:block; font-size:.95rem; margin-top:.15rem; color:var(--ink); word-break:break-word; }
.qf-ticket-note { text-align:center; color:var(--muted); font-size:.85rem; padding:.5rem 1rem 1.4rem; }
.qf-ticket-note .qf-badge { margin-bottom:.45rem; }

/* ---------- Panel "Sedang dipanggil" ---------- */
.qf-now { background:var(--card); border:1px solid var(--line); border-radius:20px; padding:1.2rem 1.4rem;
  display:flex; align-items:center; justify-content:space-between; gap:1rem; flex-wrap:wrap;
  box-shadow:0 8px 30px rgba(29,78,216,.07); margin-bottom:.4rem; }
.qf-now-label { font-size:.72rem; font-weight:700; letter-spacing:.12em; text-transform:uppercase; color:var(--muted); }
.qf-now-number { font-size:2rem; font-weight:800; color:var(--blue); font-variant-numeric:tabular-nums; letter-spacing:-0.01em; }
.qf-now-loket { background:var(--blue-soft); color:var(--blue); font-weight:700; padding:.5rem 1rem; border-radius:999px; }
.qf-now-empty .qf-now-number { color:#9AA9C4; }
.qf-dot { display:inline-block; width:9px; height:9px; border-radius:50%; background:var(--green);
  margin-right:.5rem; animation:qf-pulse 1.6s infinite; }
@keyframes qf-pulse { 0%{box-shadow:0 0 0 0 rgba(21,128,61,.5);} 70%{box-shadow:0 0 0 9px rgba(21,128,61,0);} 100%{box-shadow:0 0 0 0 rgba(21,128,61,0);} }

/* ---------- Metrik ---------- */
.qf-metrics { display:grid; grid-template-columns:repeat(auto-fit, minmax(160px,1fr)); gap:.9rem; margin:.6rem 0 .4rem; }
.qf-metric { background:var(--card); border:1px solid var(--line); border-radius:16px; padding:1rem 1.1rem;
  border-left:5px solid var(--blue); box-shadow:0 4px 16px rgba(29,78,216,.05); }
.qf-metric span { display:block; font-size:.78rem; font-weight:600; color:var(--muted); }
.qf-metric b { display:block; font-size:2rem; font-weight:800; line-height:1.15; margin-top:.15rem;
  font-variant-numeric:tabular-nums; color:var(--ink); }
.qf-metric.green { border-left-color:var(--green); } .qf-metric.amber { border-left-color:#D97706; }
.qf-metric.gray { border-left-color:#94A3B8; }

/* ---------- Badge, baris antrean, kartu loket ---------- */
.qf-badge { display:inline-block; font-size:.75rem; font-weight:700; padding:.28rem .7rem; border-radius:999px; }
.qf-badge.green { background:var(--green-soft); color:var(--green); }
.qf-badge.amber { background:var(--amber-soft); color:var(--amber); }
.qf-badge.gray  { background:var(--gray-soft);  color:var(--gray); }
.qf-badge.blue  { background:var(--blue-soft);  color:var(--blue); }

.qf-item { display:flex; align-items:center; gap:1rem; background:var(--card); border:1px solid var(--line);
  border-radius:16px; padding:.9rem 1.1rem; margin-bottom:.6rem; transition:transform .15s ease, box-shadow .15s ease; }
.qf-item:hover { transform:translateY(-2px); box-shadow:0 8px 20px rgba(29,78,216,.10); }
.qf-item-num { font-size:1.1rem; font-weight:800; color:var(--blue); font-variant-numeric:tabular-nums; min-width:150px; }
.qf-item-meta { flex:1; }
.qf-item-meta b { display:block; color:var(--ink); }
.qf-item-meta span { font-size:.8rem; color:var(--muted); }
.qf-item-pos { background:var(--blue-soft); color:var(--blue); font-weight:800; border-radius:10px; padding:.3rem .65rem; font-size:.85rem; }
.qf-empty { text-align:center; color:var(--muted); padding:1.6rem 1rem; border:1.5px dashed var(--line);
  border-radius:16px; background:rgba(255,255,255,.6); }

.qf-loket { background:var(--card); border:1px solid var(--line); border-radius:18px; padding:1.1rem 1.2rem;
  box-shadow:0 4px 16px rgba(29,78,216,.05); margin-bottom:.6rem; }
.qf-loket-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:.7rem; }
.qf-loket-name { font-size:1.15rem; font-weight:800; color:var(--ink); }
.qf-loket-body { font-size:.9rem; color:var(--muted); min-height:1.4rem; line-height:1.5; }
.qf-loket-body b { color:var(--ink); font-size:1.05rem; }
</style>
"""


def inject_css(max_width="1100px"):
    st.markdown(CSS.replace("__MAXW__", max_width), unsafe_allow_html=True)


def _e(x):
    """Escape teks dari pengguna agar aman dimasukkan ke HTML."""
    return html.escape(str(x))


def _md(h):
    st.markdown(h, unsafe_allow_html=True)


def app_header(title="QueueFlow", subtitle=""):
    _md(
        f'<div class="qf-brand"><div class="qf-logo">Q</div>'
        f'<div class="qf-title">{_e(title)}</div></div>'
        f'<div class="qf-sub">{_e(subtitle)}</div>'
    )


def page_title(title, subtitle=""):
    _md(f'<div class="qf-h1">{_e(title)}</div><div class="qf-sub">{_e(subtitle)}</div>')


def section(text):
    _md(f'<div class="qf-section">{_e(text)}</div>')


def badge(text, warna="blue"):
    return f'<span class="qf-badge {_e(warna)}">{_e(text)}</span>'


def ticket_card(nomor, nama, layanan, waktu="", status_html="", catatan=""):
    waktu_html = f'<div><span>Waktu</span><b>{_e(waktu)}</b></div>' if waktu else '<div></div>'
    note = f'<div class="qf-ticket-note">{status_html}<br>{_e(catatan)}</div>' if (status_html or catatan) else ""
    _md(
        '<div class="qf-ticket">'
        '<div class="qf-ticket-top"><div class="qf-ticket-label">Nomor Antrean Anda</div>'
        f'<div class="qf-ticket-number">{_e(nomor)}</div></div>'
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
            f'<div class="qf-now-number">{_e(nomor)}</div></div>'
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


def loket_card(nama, current=None, tutup=False):
    if tutup:
        warna, label = "gray", "Tutup"
        body = "—"
    elif current:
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


def flash(kind, message):
    """Simpan pesan agar tetap tampil setelah st.rerun()."""
    st.session_state["flash"] = (kind, message)


def show_flash():
    item = st.session_state.pop("flash", None)
    if item:
        kind, message = item
        {"success": st.success, "warning": st.warning, "error": st.error}.get(kind, st.info)(message)


def grid(items, per_row, render):
    """Tampilkan item dalam grid kolom; render(item) dipanggil di dalam kolom."""
    per_row = max(1, per_row)
    for start in range(0, len(items), per_row):
        cols = st.columns(per_row)
        for col, item in zip(cols, items[start:start + per_row]):
            with col:
                render(item)


# =========================================================
# PENGUMUMAN SUARA
# =========================================================
_DIGITS = ["nol", "satu", "dua", "tiga", "empat", "lima", "enam", "tujuh", "delapan", "sembilan"]


def announce(number, visitor, counter):
    suffix = str(number).split("-")[-1]
    spoken_number = "Q " + " ".join(_DIGITS[int(d)] for d in suffix if d.isdigit())
    spoken_text = (
        f"Nomor antrean {spoken_number}, atas nama {visitor}. "
        f"Silakan menuju {counter}."
    )
    js_text = json.dumps(spoken_text).replace("</", "<\\/")
    page = f"""
    <div style="padding:4px 0">
      <button id="speak" style="background:#1D4ED8;color:#fff;border:0;padding:11px 18px;
        border-radius:12px;cursor:pointer;font-weight:700;font-family:system-ui,sans-serif;
        box-shadow:0 4px 14px rgba(29,78,216,.25)">
        Putar pengumuman suara
      </button>
    </div>
    <script>
      document.getElementById('speak').addEventListener('click', function () {{
        var u = new SpeechSynthesisUtterance({js_text});
        u.lang = 'id-ID';
        speechSynthesis.cancel();
        speechSynthesis.speak(u);
      }});
    </script>
    """
    components.html(page, height=62)


# =========================================================
# BAGIAN LIVE (refresh otomatis tiap 5 detik jika didukung)
# =========================================================
def live(run_every=5):
    def decorator(fn):
        if hasattr(st, "fragment"):
            try:
                return st.fragment(run_every=run_every)(fn)
            except TypeError:
                return fn
        return fn
    return decorator


@live(5)
def live_now_serving():
    last = get_last_called()
    if last:
        now_serving(last["number"], last["counter_name"], aktif=(last["status"] == "serving"))
    else:
        now_serving()


@live(5)
def live_ticket():
    saved = st.session_state.get("visitor_last_ticket")
    if not saved:
        return
    info = get_ticket_status(saved["number"])
    if info is None:
        return

    if info["status"] == "serving":
        status_html = badge(f"Dipanggil — silakan menuju {info['counter_name']}", "green")
        catatan = "Segera datang ke loket yang disebutkan."
    elif info["status"] == "completed":
        status_html = badge("Selesai dilayani", "gray")
        catatan = "Terima kasih telah menggunakan layanan kami."
    elif info["ahead"] == 0:
        status_html = badge("Giliran Anda berikutnya", "amber")
        catatan = "Mohon bersiap, nomor Anda akan segera dipanggil."
    else:
        status_html = badge(f"{info['ahead']} antrean di depan Anda", "blue")
        catatan = "Mohon tunggu hingga nomor Anda dipanggil."

    ticket_card(
        saved["number"], saved["name"], saved["service"],
        waktu=info["created_at"][11:16],
        status_html=status_html, catatan=catatan
    )


# =========================================================
# AUTHENTICATION
# =========================================================
def get_admin_credentials():
    try:
        username = st.secrets["ADMIN_USERNAME"]
        password = st.secrets["ADMIN_PASSWORD"]
        return str(username), str(password)
    except Exception:
        return None, None


def admin_is_logged_in():
    return st.session_state.get("admin_authenticated", False)


def admin_login():
    page_title("Login Admin", "Masuk untuk mengakses pengelolaan antrean QueueFlow.")

    with st.form("admin_login_form"):
        username = st.text_input("Username", placeholder="Masukkan username admin")
        password = st.text_input(
            "Password",
            type="password",
            placeholder="Masukkan password admin"
        )
        submitted = st.form_submit_button(
            "Masuk ke Dashboard Admin",
            type="primary",
            use_container_width=True
        )

    if submitted:
        correct_username, correct_password = get_admin_credentials()
        if correct_username is None:
            st.error(
                "Kredensial admin belum diatur. Tambahkan "
                "ADMIN_USERNAME dan ADMIN_PASSWORD di Streamlit Secrets."
            )
        elif (
            hmac.compare_digest(username, correct_username)
            and hmac.compare_digest(password, correct_password)
        ):
            st.session_state["admin_authenticated"] = True
            st.rerun()
        else:
            st.error("Username atau password salah.")


# =========================================================
# ROUTING
# =========================================================
init_db()

mode = st.query_params.get("mode", "visitor").lower()
if mode not in ("visitor", "admin"):
    mode = "visitor"

if mode == "visitor":
    # -----------------------------------------------------
    # HALAMAN PENGUNJUNG - TANPA MENU ADMIN
    # -----------------------------------------------------
    inject_css("560px")
    app_header("QueueFlow", "Sistem antrean digital — ambil nomor, lalu tunggu panggilan.")

    live_now_serving()

    section("Ambil Nomor Antrean")
    st.caption("Isi data berikut untuk mendapatkan nomor antrean.")

    with st.form("visitor_ticket_form", clear_on_submit=True):
        visitor_name = st.text_input(
            "Nama Pengunjung",
            placeholder="Masukkan nama lengkap"
        )
        service = st.selectbox(
            "Pilih Layanan",
            [
                "Layanan Umum",
                "Administrasi",
                "Pembayaran",
                "Konsultasi",
                "Layanan Lainnya"
            ]
        )
        submitted = st.form_submit_button(
            "Ambil Nomor Antrean",
            type="primary",
            use_container_width=True
        )

    if submitted:
        if not visitor_name.strip():
            st.error("Nama pengunjung wajib diisi.")
        else:
            number = create_ticket(visitor_name, service)
            st.session_state["visitor_last_ticket"] = {
                "number": number,
                "name": visitor_name.strip(),
                "service": service
            }
            st.success("Nomor antrean berhasil dibuat!")

    live_ticket()

else:
    # -----------------------------------------------------
    # HALAMAN ADMIN - WAJIB LOGIN
    # -----------------------------------------------------
    if not admin_is_logged_in():
        inject_css("480px")
        app_header("QueueFlow", "Panel petugas")
        admin_login()
    else:
        inject_css("1100px")

        header_left, header_right = st.columns([5, 1])
        with header_left:
            app_header("QueueFlow Admin", "Panel khusus petugas untuk mengelola antrean.")
        with header_right:
            if st.button("Keluar", use_container_width=True):
                st.session_state["admin_authenticated"] = False
                st.rerun()

        menu = st.radio(
            "Menu Admin",
            ["Dashboard", "Pemanggilan Antrean", "Manajemen Loket", "Riwayat"],
            horizontal=True,
            label_visibility="collapsed"
        )

        counters, waiting, serving, stats = get_state()
        show_flash()

        if menu == "Dashboard":
            page_title("Dashboard", "Ringkasan aktivitas antrean hari ini.")

            metric_row([
                ("Total Pengunjung", stats["total"], "blue"),
                ("Menunggu", stats["waiting"], "amber"),
                ("Sedang Dilayani", stats["serving"], "green"),
                ("Selesai", stats["completed"], "gray"),
            ])

            section("Antrean yang Menunggu")
            if waiting:
                for i, ticket in enumerate(waiting[:10], start=1):
                    queue_item(
                        ticket["number"], ticket["visitor_name"], ticket["service"],
                        ticket["created_at"][11:16], posisi=i
                    )
                if len(waiting) > 10:
                    st.caption(f"+ {len(waiting) - 10} antrean lainnya")
            else:
                empty_state("Belum ada antrean yang menunggu.")

            section("Status Loket")
            if counters:
                grid(counters, min(len(counters), 3),
                     lambda c: loket_card(c["name"], c["current"]))
            else:
                empty_state("Belum ada loket aktif.")

        elif menu == "Pemanggilan Antrean":
            page_title(
                "Pemanggilan Antrean",
                "Panggil nomor berdasarkan urutan FIFO: yang lebih dahulu mengambil tiket dilayani lebih dahulu."
            )

            announcement = st.session_state.pop("announce", None)
            if announcement:
                announce(announcement["number"], announcement["visitor"], announcement["counter"])

            section("Daftar Menunggu")
            if waiting:
                df_waiting = pd.DataFrame([
                    {
                        "Nomor": t["number"],
                        "Nama": t["visitor_name"],
                        "Layanan": t["service"],
                        "Waktu Ambil": t["created_at"]
                    } for t in waiting
                ])
                st.dataframe(df_waiting, use_container_width=True, hide_index=True)
            else:
                empty_state("Tidak ada antrean yang menunggu.")

            section("Panggilan per Loket")
            if not counters:
                st.warning("Belum ada loket aktif.")

            def render_call(counter):
                current = counter["current"]
                loket_card(counter["name"], current)

                if current:
                    c1, c2 = st.columns(2)
                    with c1:
                        if st.button(
                            "Panggil Ulang",
                            key=f"recall_{counter['id']}",
                            use_container_width=True
                        ):
                            st.session_state["announce"] = {
                                "number": current["number"],
                                "visitor": current["visitor_name"],
                                "counter": counter["name"],
                            }
                            st.rerun()
                    with c2:
                        if st.button(
                            "Selesaikan",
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
                else:
                    if st.button(
                        "Panggil Antrean Berikutnya",
                        key=f"call_{counter['id']}",
                        type="primary",
                        use_container_width=True
                    ):
                        try:
                            ticket = call_next(counter["id"])
                            st.session_state["announce"] = {
                                "number": ticket["number"],
                                "visitor": ticket["visitor_name"],
                                "counter": counter["name"],
                            }
                            flash("success", f"Memanggil {ticket['number']} — {ticket['visitor_name']}")
                            st.rerun()
                        except ValueError as e:
                            st.warning(str(e))

            grid(counters, min(len(counters), 3), render_call)

        elif menu == "Manajemen Loket":
            page_title("Manajemen Loket", "Tambahkan loket untuk melayani antrean.")

            with st.expander("Tambah Loket"):
                with st.form("add_counter_form"):
                    counter_name = st.text_input(
                        "Nama Loket",
                        placeholder="Contoh: Loket 03"
                    )
                    add_submitted = st.form_submit_button("Tambah Loket", type="primary")
                    if add_submitted:
                        if not counter_name.strip():
                            st.error("Nama loket harus diisi.")
                        else:
                            try:
                                add_counter(counter_name)
                                flash("success", "Loket berhasil ditambahkan.")
                                st.rerun()
                            except ValueError as e:
                                st.error(str(e))

            section("Daftar Loket")
            if counters:
                grid(counters, min(len(counters), 3),
                     lambda c: loket_card(c["name"], c["current"]))
            else:
                empty_state("Belum ada loket aktif.")

        elif menu == "Riwayat":
            page_title("Riwayat Antrean", "Semua antrean yang sudah selesai dilayani.")
            history = get_history()
            if history:
                df = pd.DataFrame(history).rename(columns={
                    "number": "Nomor Antrean",
                    "visitor_name": "Nama Pengunjung",
                    "service": "Layanan",
                    "counter_name": "Loket",
                    "created_at": "Waktu Masuk",
                    "called_at": "Waktu Dipanggil",
                    "completed_at": "Waktu Selesai"
                })
                st.dataframe(df, use_container_width=True, hide_index=True)
                csv = df.to_csv(index=False).encode("utf-8-sig")
                st.download_button(
                    "Download Riwayat CSV",
                    data=csv,
                    file_name="riwayat_queueflow.csv",
                    mime="text/csv"
                )
            else:
                empty_state("Belum ada riwayat antrean.")
