import streamlit as st
import sqlite3
from datetime import datetime, date
from pathlib import Path
import pandas as pd
import streamlit.components.v1 as components

DB_PATH = Path(__file__).with_name("queueflow.db")

st.set_page_config(page_title="QueueFlow", page_icon="🎫", layout="wide", initial_sidebar_state="expanded")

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
            con.executemany("INSERT INTO counters(name) VALUES (?)", [("Loket 01",), ("Loket 02",)])

def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def get_state():
    with connect() as con:
        counters = [dict(r) for r in con.execute("SELECT * FROM counters WHERE active=1 ORDER BY id")]
        waiting = [dict(r) for r in con.execute("SELECT * FROM tickets WHERE status='waiting' ORDER BY id")]
        serving = [dict(r) for r in con.execute("""
            SELECT t.*, c.name AS counter_name FROM tickets t
            LEFT JOIN counters c ON c.id=t.counter_id
            WHERE t.status='serving' ORDER BY t.called_at
        """)]
        for c in counters:
            current = con.execute("""
                SELECT * FROM tickets WHERE counter_id=? AND status='serving'
                ORDER BY called_at LIMIT 1
            """, (c["id"],)).fetchone()
            c["current"] = dict(current) if current else None
        today = date.today().isoformat()
        stats = {
            "total": con.execute("SELECT COUNT(*) FROM tickets WHERE substr(created_at,1,10)=?", (today,)).fetchone()[0],
            "waiting": len(waiting),
            "serving": len(serving),
            "completed": con.execute("SELECT COUNT(*) FROM tickets WHERE status='completed' AND substr(completed_at,1,10)=?", (today,)).fetchone()[0],
        }
        return counters, waiting, serving, stats

def create_ticket(name, service):
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        prefix = "Q" + date.today().strftime("%Y%m%d") + "-"
        count = con.execute("SELECT COUNT(*) FROM tickets WHERE number LIKE ?", (prefix + "%",)).fetchone()[0]
        number = f"{prefix}{count+1:03d}"
        con.execute("""INSERT INTO tickets(number,visitor_name,service,status,created_at)
                       VALUES(?,?,?,'waiting',?)""", (number, name.strip(), service, now()))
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
        counter = con.execute("SELECT * FROM counters WHERE id=? AND active=1", (counter_id,)).fetchone()
        if not counter:
            raise ValueError("Loket tidak ditemukan.")
        busy = con.execute("SELECT id FROM tickets WHERE counter_id=? AND status='serving'", (counter_id,)).fetchone()
        if busy:
            raise ValueError("Selesaikan pengunjung yang sedang dilayani terlebih dahulu.")
        # FIFO global: id terkecil adalah tiket yang masuk lebih dahulu.
        ticket = con.execute("SELECT * FROM tickets WHERE status='waiting' ORDER BY id ASC LIMIT 1").fetchone()
        if not ticket:
            raise ValueError("Tidak ada antrean yang menunggu.")
        con.execute("UPDATE tickets SET status='serving',called_at=?,counter_id=? WHERE id=?",
                    (now(), counter_id, ticket["id"]))
        return dict(ticket) | {"counter_name": counter["name"]}

def complete_ticket(counter_id):
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        ticket = con.execute("""SELECT * FROM tickets WHERE counter_id=? AND status='serving'
                                ORDER BY called_at LIMIT 1""", (counter_id,)).fetchone()
        if not ticket:
            raise ValueError("Tidak ada pengunjung yang sedang dilayani di loket ini.")
        con.execute("UPDATE tickets SET status='completed',completed_at=? WHERE id=?", (now(), ticket["id"]))
        return dict(ticket)

def get_history():
    with connect() as con:
        return [dict(r) for r in con.execute("""
            SELECT t.number,t.visitor_name,t.service,c.name AS counter_name,
                   t.created_at,t.called_at,t.completed_at
            FROM tickets t LEFT JOIN counters c ON c.id=t.counter_id
            WHERE t.status='completed' ORDER BY t.completed_at DESC
        """)]

def announce(number, visitor, counter):
    # Speech synthesis dijalankan di browser ketika pengguna menekan tombol.
    safe = " ".join([str(number), str(visitor), str(counter)])
    html = f"""
    <div style="font-family:Arial;color:#dce8ff;background:#111c30;padding:12px;border-radius:10px">
      <button onclick="let u=new SpeechSynthesisUtterance('Nomor antrean {safe}. Silakan menuju {counter}.');u.lang='id-ID';speechSynthesis.cancel();speechSynthesis.speak(u);"
      style="background:#3978ed;color:white;border:0;padding:10px 15px;border-radius:8px;cursor:pointer">
      🔊 Putar pengumuman suara
      </button>
    </div>"""
    components.html(html, height=58)

init_db()

st.markdown("""
<style>

@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700;800&family=Space+Grotesk:wght@500;600;700&display=swap');

.stApp {
    background-color: var(--background-color);
    color: var(--text-color);
}

[data-testid="stSidebar"] {
    background-color: var(--secondary-background-color);
}

[data-testid="stHeader"] {
    background-color: var(--background-color);
}

.block-container {
    padding-top: 3rem;
    padding-bottom: 2rem;
    max-width: 1500px;
}

h1, h2, h3 {
    font-family: 'Space Grotesk', sans-serif !important;
}

h1 {
    font-size: 2rem !important;
}

div[data-testid="stMetric"] {
    background: var(--secondary-background-color);
    border: 1px solid var(--secondary-background-color);
    padding: 17px 18px;
    border-radius: 13px;
}

div[data-testid="stMetricLabel"],
div[data-testid="stMetricValue"] {
    color: var(--text-color);
}

.panel {
    background: var(--secondary-background-color);
    border: 1px solid var(--secondary-background-color);
    padding: 18px;
    border-radius: 14px;
    margin-bottom: 12px;
}

.muted {
    color: var(--text-color);
    opacity: 0.65;
    font-size: .88rem;
}

.ticket {
    font-family: 'Space Grotesk';
    font-size: 1.65rem;
    font-weight: 700;
    color: var(--primary-color);
}

.pill {
    display: inline-block;
    padding: 4px 9px;
    border-radius: 30px;
    background: var(--secondary-background-color);
    color: var(--primary-color);
    font-size: .72rem;
}

div.stButton > button {
    border-radius: 9px;
    font-weight: 650;
}

[data-testid="stDataFrame"] {
    border: 1px solid var(--secondary-background-color);
    border-radius: 10px;
}
</style>
""", unsafe_allow_html=True)
