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
:root{color-scheme:dark}
.stApp{background:#090e1a;color:#edf3ff}
[data-testid="stSidebar"]{background:#0d1424;border-right:1px solid #1d2a40}
.block-container{padding-top:2rem;padding-bottom:2rem;max-width:1500px}
h1,h2,h3{font-family:'Space Grotesk',sans-serif!important}
h1{font-size:2rem!important}
div[data-testid="stMetric"]{background:linear-gradient(145deg,#15233a,#101a2a);border:1px solid #293a55;padding:17px 18px;border-radius:13px}
div[data-testid="stMetricLabel"]{color:#9aabc4}
div[data-testid="stMetricValue"]{color:#f1f5ff}
.panel{background:linear-gradient(145deg,#142139,#101a2b);border:1px solid #293a55;padding:18px;border-radius:14px;margin-bottom:12px}
.muted{color:#8d9db7;font-size:.88rem}
.ticket{font-family:'Space Grotesk';font-size:1.65rem;font-weight:700;color:#8bb2ff}
.pill{display:inline-block;padding:4px 9px;border-radius:30px;background:#3b301b;color:#f4c56b;font-size:.72rem}
div.stButton>button{border-radius:9px;font-weight:650}
[data-testid="stDataFrame"]{border:1px solid #263750;border-radius:10px}
</style>
""", unsafe_allow_html=True)

with st.sidebar:
    st.markdown("## 🎫 QueueFlow")
    st.caption("SMART QUEUE MANAGEMENT")
    page = st.radio("MENU UTAMA", ["Dashboard", "Antrean", "Manajemen Loket", "Riwayat"], label_visibility="visible")
    st.divider()
    st.markdown("🟢 **Sistem berjalan**")
    st.caption("FIFO · Python + Streamlit")

st.markdown("<span style='color:#6f8bb6;letter-spacing:2px;font-size:11px;font-weight:700'>SMART SERVICE PLATFORM</span>", unsafe_allow_html=True)
st.title(page)

counters, waiting, serving, stats = get_state()

if page == "Dashboard":
    st.markdown("Pantau aktivitas antrean loket secara langsung.")
    cols = st.columns(4)
    for col, label, value in zip(cols, ["Total pengunjung hari ini", "Menunggu", "Sedang dilayani", "Selesai dilayani"],
                                 [stats["total"], stats["waiting"], stats["serving"], stats["completed"]]):
        col.metric(label, value)
    left, right = st.columns([1.35, 1])
    with left:
        st.markdown("### Antrean berikutnya")
        st.caption("Urutan pengunjung berdasarkan waktu kedatangan · FIFO")
        if waiting:
            for t in waiting[:8]:
                st.markdown(f"""<div class="panel"><span class="ticket">{t['number']}</span>
                &nbsp; **{t['visitor_name']}** <span class="pill">MENUNGGU</span><br>
                <span class="muted">{t['service']} · {t['created_at'][11:16]}</span></div>""", unsafe_allow_html=True)
        else:
            st.info("Belum ada pengunjung yang menunggu.")
    with right:
        st.markdown("### Status loket")
        for c in counters:
            if c["current"]:
                st.markdown(f"""<div class="panel">**▤ {c['name']}** <span style="color:#f4c56b">● SIBUK</span><br>
                <span class="ticket">{c['current']['number']}</span><br>{c['current']['visitor_name']}</div>""", unsafe_allow_html=True)
            else:
                st.markdown(f"""<div class="panel">**▤ {c['name']}** <span style="color:#54d6a7">● SIAP</span><br>
                <span class="muted">Belum ada pengunjung yang dilayani.</span></div>""", unsafe_allow_html=True)

elif page == "Antrean":
    st.markdown("Daftarkan pengunjung untuk mendapatkan nomor antrean otomatis.")
    col1, col2 = st.columns([.85, 1.15])
    with col1:
        with st.form("ticket_form", clear_on_submit=True):
            name = st.text_input("Nama pengunjung", placeholder="Contoh: Ammar")
            service = st.selectbox("Jenis pelayanan", ["Pelayanan Umum", "Administrasi", "Pembayaran", "Pengaduan", "Informasi"])
            submitted = st.form_submit_button("＋ Ambil Nomor Antrean", use_container_width=True)
            if submitted:
                if not name.strip():
                    st.error("Nama pengunjung wajib diisi.")
                else:
                    number = create_ticket(name, service)
                    st.session_state["last_ticket"] = (number, name, service)
                    st.success(f"Nomor antrean berhasil dibuat: {number}")
        if "last_ticket" in st.session_state:
            number, visitor, service = st.session_state["last_ticket"]
            st.markdown(f"""<div class="panel" style="text-align:center">
            <span class="muted">NOMOR ANTREAN ANDA</span><div class="ticket">{number}</div>
            **{visitor}**<br><span class="muted">{service}</span></div>""", unsafe_allow_html=True)
    with col2:
        st.markdown("### Daftar antrean")
        st.caption(f"{len(waiting)} pengunjung sedang menunggu")
        if waiting:
            df = pd.DataFrame([{"Nomor":t["number"],"Nama":t["visitor_name"],"Layanan":t["service"],"Waktu":t["created_at"][11:16]} for t in waiting])
            st.dataframe(df, hide_index=True, use_container_width=True)
        else:
            st.info("Tidak ada antrean yang menunggu.")

elif page == "Manajemen Loket":
    st.markdown("Panggil pengunjung berikutnya dan selesaikan pelayanan di masing-masing loket.")
    with st.expander("＋ Tambah loket pelayanan"):
        with st.form("counter_form", clear_on_submit=True):
            new_name = st.text_input("Nama loket", placeholder="Contoh: Loket 03")
            add = st.form_submit_button("Tambah Loket")
            if add:
                if not new_name.strip():
                    st.error("Nama loket wajib diisi.")
                else:
                    try:
                        add_counter(new_name)
                        st.success("Loket berhasil ditambahkan.")
                        st.rerun()
                    except ValueError as e:
                        st.error(str(e))
    counters, waiting, serving, stats = get_state()
    grid = st.columns(2)
    for i, c in enumerate(counters):
        with grid[i % 2]:
            with st.container(border=True):
                st.markdown(f"### ▤ {c['name']}")
                current = c["current"]
                if current:
                    st.caption("SEDANG MELAYANI")
                    st.markdown(f"<div class='ticket'>{current['number']}</div>**{current['visitor_name']}** · {current['service']}", unsafe_allow_html=True)
                    a, b = st.columns(2)
                    with a:
                        if st.button("✓ Selesaikan", key=f"done_{c['id']}", use_container_width=True):
                            try:
                                complete_ticket(c["id"])
                                st.success("Pelayanan selesai.")
                                st.rerun()
                            except ValueError as e:
                                st.error(str(e))
                    with b:
                        if st.button("🔊 Panggil ulang", key=f"recall_{c['id']}", use_container_width=True):
                            announce(current["number"], current["visitor_name"], c["name"])
                else:
                    st.info("Loket siap menerima pengunjung.")
                if st.button("↗ Panggil berikutnya", key=f"call_{c['id']}", type="primary", use_container_width=True):
                    try:
                        t = call_next(c["id"])
                        st.session_state["called_ticket"] = (t["number"], t["visitor_name"], c["name"])
                        st.rerun()
                    except ValueError as e:
                        st.warning(str(e))
    if "called_ticket" in st.session_state:
        number, visitor, counter = st.session_state["called_ticket"]
        st.markdown("### Pengumuman nomor antrean")
        announce(number, visitor, counter)

elif page == "Riwayat":
    st.markdown("Daftar pengunjung yang telah menyelesaikan pelayanan.")
    history = get_history()
    if history:
        df = pd.DataFrame([{
            "Nomor":t["number"],"Nama pengunjung":t["visitor_name"],"Layanan":t["service"],
            "Loket":t["counter_name"] or "-","Waktu datang":t["created_at"],
            "Waktu dipanggil":t["called_at"] or "-","Waktu selesai":t["completed_at"] or "-"
        } for t in history])
        st.dataframe(df, hide_index=True, use_container_width=True)
        st.download_button("⬇ Download riwayat CSV", df.to_csv(index=False).encode("utf-8-sig"),
                           file_name="queueflow_riwayat.csv", mime="text/csv")
    else:
        st.info("Belum ada riwayat pelayanan yang selesai.")
