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

# ==============================
# QUEUEFLOW USER INTERFACE
# ==============================

st.sidebar.title("🎫 QueueFlow")
st.sidebar.caption("Sistem Manajemen Antrean")

menu = st.sidebar.radio(
    "MENU UTAMA",
    [
        "Dashboard",
        "Ambil Antrean",
        "Antrean",
        "Manajemen Loket",
        "Riwayat"
    ]
)

counters, waiting, serving, stats = get_state()

# ==============================
# DASHBOARD
# ==============================

if menu == "Dashboard":
    st.title("Dashboard")
    st.caption("Ringkasan aktivitas antrean hari ini.")

    col1, col2, col3, col4 = st.columns(4)

    col1.metric("Total Pengunjung", stats["total"])
    col2.metric("Menunggu", stats["waiting"])
    col3.metric("Sedang Dilayani", stats["serving"])
    col4.metric("Selesai", stats["completed"])

    st.divider()

    st.subheader("Antrean yang Menunggu")

    if waiting:
        for ticket in waiting[:5]:
            with st.container(border=True):
                col1, col2 = st.columns([2, 3])
                col1.markdown(
                    f"### {ticket['number']}"
                )
                col2.write(
                    f"**{ticket['visitor_name']}**"
                )
                st.caption(f"Layanan: {ticket['service']}")
    else:
        st.info("Belum ada antrean yang menunggu.")

    st.subheader("Status Loket")

    if counters:
        cols = st.columns(min(len(counters), 3))

        for i, counter in enumerate(counters):
            with cols[i % len(cols)]:
                with st.container(border=True):
                    st.markdown(f"### {counter['name']}")

                    current = counter["current"]

                    if current:
                        st.success("Sedang melayani")
                        st.markdown(
                            f"**{current['number']}**"
                        )
                        st.write(current["visitor_name"])
                    else:
                        st.info("Loket tersedia")

# ==============================
# AMBIL ANTREAN
# ==============================

elif menu == "Ambil Antrean":
    st.title("Ambil Nomor Antrean")
    st.caption("Silakan isi data pengunjung.")

    with st.form("ticket_form"):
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
            "🎫 Ambil Nomor Antrean",
            use_container_width=True
        )

        if submitted:
            if not visitor_name.strip():
                st.error("Nama pengunjung wajib diisi.")
            else:
                number = create_ticket(visitor_name, service)
                st.session_state["last_ticket"] = number
                st.rerun()

    if st.session_state.get("last_ticket"):
        st.divider()
        st.success("Nomor antrean berhasil dibuat!")

        st.markdown(
            f"<div class='panel'>"
            f"<p>Nomor Antrean Anda</p>"
            f"<div class='ticket'>{st.session_state['last_ticket']}</div>"
            f"<p>Mohon tunggu hingga nomor Anda dipanggil.</p>"
            f"</div>",
            unsafe_allow_html=True
        )

# ==============================
# ANTREAN
# ==============================

elif menu == "Antrean":
    st.title("Manajemen Antrean")
    st.caption("Sistem FIFO: yang datang lebih dahulu dilayani lebih dahulu.")

    st.subheader("Daftar Antrean Menunggu")

    if waiting:
        for ticket in waiting:
            with st.container(border=True):
                col1, col2 = st.columns([1, 3])

                col1.markdown(
                    f"### {ticket['number']}"
                )

                col2.write(
                    f"**{ticket['visitor_name']}**"
                )
                col2.caption(
                    f"Layanan: {ticket['service']} | "
                    f"Masuk: {ticket['created_at']}"
                )
    else:
        st.info("Tidak ada antrean yang menunggu.")

    st.divider()
    st.subheader("Pengunjung Sedang Dilayani")

    if serving:
        for ticket in serving:
            with st.container(border=True):
                st.markdown(f"### {ticket['number']}")
                st.write(f"Nama: {ticket['visitor_name']}")
                st.write(f"Loket: {ticket['counter_name']}")
    else:
        st.info("Belum ada pengunjung yang sedang dilayani.")

# ==============================
# MANAJEMEN LOKET
# ==============================

elif menu == "Manajemen Loket":
    st.title("Manajemen Loket")
    st.caption("Panggil dan selesaikan antrean di setiap loket.")

    with st.expander("➕ Tambahkan Loket"):
        with st.form("add_counter_form"):
            counter_name = st.text_input(
                "Nama Loket",
                placeholder="Contoh: Loket 03"
            )

            add_submitted = st.form_submit_button(
                "Tambah Loket"
            )

            if add_submitted:
                if not counter_name.strip():
                    st.error("Nama loket harus diisi.")
                else:
                    try:
                        add_counter(counter_name)
                        st.success("Loket berhasil ditambahkan.")
                        st.rerun()
                    except ValueError as e:
                        st.error(str(e))

    st.divider()

    if not counters:
        st.info("Belum ada loket aktif.")

    for counter in counters:
        with st.container(border=True):
            st.subheader(counter["name"])

            current = counter["current"]

            if current:
                st.success("Sedang melayani")

                st.markdown(
                    f"<div class='ticket'>{current['number']}</div>",
                    unsafe_allow_html=True
                )

                st.write(f"Nama: {current['visitor_name']}")
                st.write(f"Layanan: {current['service']}")

                col1, col2 = st.columns(2)

                with col1:
                    if st.button(
                        "🔊 Panggil Ulang",
                        key=f"recall_{counter['id']}",
                        use_container_width=True
                    ):
                        announce(
                            current["number"],
                            current["visitor_name"],
                            counter["name"]
                        )

                with col2:
                    if st.button(
                        "✅ Selesaikan",
                        key=f"complete_{counter['id']}",
                        use_container_width=True
                    ):
                        complete_ticket(counter["id"])
                        st.success("Antrean selesai dilayani.")
                        st.rerun()

            else:
                st.info("Loket tersedia.")

                if st.button(
                    "📢 Panggil Antrean Berikutnya",
                    key=f"call_{counter['id']}",
                    use_container_width=True
                ):
                    try:
                        ticket = call_next(counter["id"])
                        st.success(
                            f"Memanggil {ticket['number']} - "
                            f"{ticket['visitor_name']}"
                        )
                        st.rerun()
                    except ValueError as e:
                        st.warning(str(e))

# ==============================
# RIWAYAT
# ==============================

elif menu == "Riwayat":
    st.title("Riwayat Antrean")
    st.caption("Daftar pengunjung yang telah selesai dilayani.")

    history = get_history()

    if history:
        df = pd.DataFrame(history)

        df = df.rename(columns={
            "number": "Nomor Antrean",
            "visitor_name": "Nama Pengunjung",
            "service": "Layanan",
            "counter_name": "Loket",
            "created_at": "Waktu Masuk",
            "called_at": "Waktu Dipanggil",
            "completed_at": "Waktu Selesai"
        })

        st.dataframe(
            df,
            use_container_width=True,
            hide_index=True
        )

        csv = df.to_csv(index=False).encode("utf-8-sig")

        st.download_button(
            "⬇️ Download Riwayat CSV",
            data=csv,
            file_name="riwayat_queueflow.csv",
            mime="text/csv"
        )
    else:
        st.info("Belum ada riwayat antrean.")

# ==============================
# FOOTER
# ==============================

st.sidebar.divider()
st.sidebar.caption("QueueFlow • FIFO Queue System")
st.sidebar.caption("Built with Python & Streamlit")

