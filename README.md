# QueueFlow — Streamlit

Aplikasi simulasi antrean loket pelayanan dengan algoritma FIFO (First In, First Out).

## Fitur
- Dashboard statistik harian.
- Nomor antrean otomatis.
- Antrean FIFO global lintas loket.
- Multi-loket dan tambah loket.
- Penyelesaian layanan dan riwayat.
- Pengumuman suara text-to-speech di browser.
- Ekspor riwayat ke CSV.

## Jalankan lokal
```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
# source .venv/bin/activate

pip install -r requirements.txt
streamlit run app.py
```

Buka URL lokal yang ditampilkan Streamlit, biasanya http://localhost:8501.

## Deploy ke GitHub + Streamlit Community Cloud
1. Buat repository GitHub baru bernama `queueflow`.
2. Upload `app.py`, `requirements.txt`, `README.md`, dan folder `.streamlit` (opsional).
3. Buka https://share.streamlit.io/ dan masuk menggunakan akun GitHub.
4. Pilih **Create app**.
5. Pilih repository `queueflow`, branch `main`, dan file utama `app.py`.
6. Klik **Deploy**.

## Catatan deployment
SQLite cocok untuk demo dan simulasi ringan. Pada Streamlit Community Cloud, penyimpanan lokal tidak dijamin persisten saat aplikasi direstart atau redeploy. Untuk penggunaan sungguhan atau data yang harus permanen, pindahkan database ke layanan PostgreSQL terkelola.
