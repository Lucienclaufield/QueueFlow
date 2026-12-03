import streamlit as st
import sqlite3
import hmac
import html
from datetime import datetime, date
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
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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

        today = date.today().isoformat()
        stats = {
            "total": con.execute(
                "SELECT COUNT(*) FROM tickets WHERE substr(created_at,1,10)=?",
                (today,)
            ).fetchone()[0],
            "waiting": len(waiting),
            "serving": len(serving),
            "completed": con.execute("""
                SELECT COUNT(*) FROM tickets
                WHERE status='completed' AND substr(completed_at,1,10)=?
            """, (today,)).fetchone()[0],
        }
        return counters, waiting, serving, stats


def create_ticket(name, service):
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        prefix = "Q" + date.today().strftime("%Y%m%d") + "-"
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


def announce(number, visitor, counter):
    # Escape teks agar aman dimasukkan ke JavaScript.
    safe_number = html.escape(str(number))
    safe_visitor = html.escape(str(visitor))
    safe_counter = html.escape(str(counter))
    spoken_text = (
        f"Nomor antrean {safe_number}, atas nama {safe_visitor}. "
        f"Silakan menuju {safe_counter}."
    )
    safe_js_text = spoken_text.replace("\\", "\\\\").replace("'", "\\'")
    page = f"""
    <div style="font-family:Arial;padding:8px 0">
      <button onclick="let u=new SpeechSynthesisUtterance('{safe_js_text}');
        u.lang='id-ID';speechSynthesis.cancel();speechSynthesis.speak(u);"
        style="background:#2563eb;color:white;border:0;padding:11px 16px;
        border-radius:9px;cursor:pointer;font-weight:600">
        🔊 Putar pengumuman suara
      </button>
    </div>
    """
    components.html(page, height=55)


# =========================================================
# STYLE
# =========================================================
st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700;800&family=Space+Grotesk:wght@500;600;700&display=swap');

.stApp {
    background: var(--background-color);
    color: var(--text-color);
}
[data-testid="stHeader"] {
    background: var(--background-color);
}
.block-container {
    max-width: 1250px;
    padding-top: 2.2rem;
    padding-bottom: 3rem;
}
h1, h2, h3 {
    font-family: 'Space Grotesk', sans-serif !important;
}
div[data-testid="stMetric"] {
    background: var(--secondary-background-color);
    border: 1px solid var(--secondary-background-color);
    padding: 16px;
    border-radius: 14px;
}
div.stButton > button, div.stFormSubmitButton > button {
    border-radius: 10px;
    font-weight: 650;
    min-height: 43px;
}
.ticket-box {
    background: var(--secondary-background-color);
    border: 1px solid var(--secondary-background-color);
    border-radius: 18px;
    padding: 28px;
    text-align: center;
    margin: 18px 0;
}
.ticket-number {
    font-family: 'Space Grotesk', sans-serif;
    font-size: clamp(2rem, 7vw, 3.6rem);
    font-weight: 700;
    color: var(--primary-color);
    letter-spacing: 1px;
}
.small-muted {
    opacity: .7;
    font-size: .9rem;
}
footer {visibility: hidden;}
</style>
""", unsafe_allow_html=True)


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
    st.title("Login Admin")
    st.caption("Masuk untuk mengakses pengelolaan antrean QueueFlow.")
    _, center, _ = st.columns([1, 1.2, 1])

    with center:
        with st.form("admin_login_form"):
            username = st.text_input("Username", placeholder="Masukkan username admin")
            password = st.text_input(
                "Password",
                type="password",
                placeholder="Masukkan password admin"
            )
            submitted = st.form_submit_button(
                "Masuk ke Dashboard Admin",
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
    st.markdown("## 🎫 QueueFlow")
    st.caption("Sistem antrean digital — ambil nomor, lalu tunggu panggilan.")

    st.markdown("### Ambil Nomor Antrean")
    st.write("Isi data berikut untuk mendapatkan nomor antrean.")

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
            "🎫 Ambil Nomor Antrean",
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

    last_ticket = st.session_state.get("visitor_last_ticket")
    if last_ticket:
        st.markdown("---")
        st.success("Nomor antrean berhasil dibuat!")
        st.markdown(
            f"""
            <div class="ticket-box">
                <div class="small-muted">NOMOR ANTREAN ANDA</div>
                <div class="ticket-number">{html.escape(last_ticket['number'])}</div>
                <div><b>{html.escape(last_ticket['name'])}</b></div>
                <div class="small-muted">{html.escape(last_ticket['service'])}</div>
                <p class="small-muted">Mohon tunggu hingga nomor Anda dipanggil.</p>
            </div>
            """,
            unsafe_allow_html=True
        )

    st.markdown("---")
    st.caption("QueueFlow • Sistem Antrean Digital")

else:
    # -----------------------------------------------------
    # HALAMAN ADMIN - WAJIB LOGIN
    # -----------------------------------------------------
    if not admin_is_logged_in():
        st.markdown("## 🎫 QueueFlow")
        admin_login()
    else:
        header_left, header_right = st.columns([5, 1])
        with header_left:
            st.markdown("## 🎫 QueueFlow Admin")
            st.caption("Panel khusus petugas untuk mengelola antrean.")
        with header_right:
            if st.button("Keluar", use_container_width=True):
                st.session_state["admin_authenticated"] = False
                st.rerun()

        st.divider()
        menu = st.sidebar.radio(
            "MENU ADMIN",
            ["Dashboard", "Pemanggilan Antrean", "Manajemen Loket", "Riwayat"]
        )

        counters, waiting, serving, stats = get_state()

        if menu == "Dashboard":
            st.title("Dashboard Admin")
            st.caption("Ringkasan aktivitas antrean hari ini.")

            col1, col2, col3, col4 = st.columns(4)
            col1.metric("Total Pengunjung", stats["total"])
            col2.metric("Menunggu", stats["waiting"])
            col3.metric("Sedang Dilayani", stats["serving"])
            col4.metric("Selesai", stats["completed"])

            st.divider()
            st.subheader("Antrean yang Menunggu")

            if waiting:
                for ticket in waiting[:10]:
                    with st.container(border=True):
                        a, b = st.columns([1, 3])
                        a.markdown(f"### {ticket['number']}")
                        b.write(f"**{ticket['visitor_name']}**")
                        b.caption(f"Layanan: {ticket['service']} • Masuk: {ticket['created_at']}")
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
                                st.markdown(f"**{current['number']}**")
                                st.write(current["visitor_name"])
                            else:
                                st.info("Loket tersedia")

        elif menu == "Pemanggilan Antrean":
            st.title("Pemanggilan Antrean")
            st.caption("Panggil nomor berdasarkan urutan FIFO: yang lebih dahulu mengambil tiket akan dilayani lebih dahulu.")

            st.subheader("Daftar Menunggu")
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
                st.info("Tidak ada antrean yang menunggu.")

            st.divider()
            st.subheader("Panggilan per Loket")
            if not counters:
                st.warning("Belum ada loket aktif.")
            for counter in counters:
                with st.container(border=True):
                    st.markdown(f"### {counter['name']}")
                    current = counter["current"]

                    if current:
                        st.success("Sedang melayani")
                        st.markdown(f"### {current['number']}")
                        st.write(f"Nama: {current['visitor_name']}")
                        st.write(f"Layanan: {current['service']}")

                        c1, c2 = st.columns(2)
                        with c1:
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
                        with c2:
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
                                    f"Memanggil {ticket['number']} — {ticket['visitor_name']}"
                                )
                                st.rerun()
                            except ValueError as e:
                                st.warning(str(e))

        elif menu == "Manajemen Loket":
            st.title("Manajemen Loket")
            st.caption("Tambahkan loket untuk melayani antrean.")

            with st.expander("➕ Tambahkan Loket"):
                with st.form("add_counter_form"):
                    counter_name = st.text_input(
                        "Nama Loket",
                        placeholder="Contoh: Loket 03"
                    )
                    add_submitted = st.form_submit_button("Tambah Loket")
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

            for counter in counters:
                with st.container(border=True):
                    st.markdown(f"**{counter['name']}**")
                    if counter["current"]:
                        st.write(f"Sedang melayani: {counter['current']['number']}")
                    else:
                        st.caption("Loket tersedia.")

        elif menu == "Riwayat":
            st.title("Riwayat Antrean")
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
                    "⬇️ Download Riwayat CSV",
                    data=csv,
                    file_name="riwayat_queueflow.csv",
                    mime="text/csv"
                )
            else:
                st.info("Belum ada riwayat antrean.")

        st.sidebar.divider()
        st.sidebar.caption("QueueFlow • Admin Panel")
