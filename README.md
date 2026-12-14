# RTmbot Social Fetcher (IG/Threads anti-429)

Deteksi postingan Instagram & Threads dari GitHub Actions, hasil masuk antrean
MongoDB. Bot RTmbot di Railway membaca antrean tiap ±45 detik dan menerbitkan
ke Discord. IP Railway tidak lagi menembak IG/Threads untuk deteksi.

Aturan: hanya postingan berumur ≤30 menit yang diantrekan; yang lebih tua
dicatat sebagai sudah lewat. Satu request ringan per target per siklus.
Kena 429 tiga kali beruntun, jalur itu jeda 15, lalu 30, lalu 60 menit.

## Langkah pasang (sekali saja)

1. Buat repo **publik** baru di GitHub, misalnya `rtmbot-social-fetcher`
   (pola sama seperti `watchdogii`). Push isi folder ini ke repo itu:
   `fetcher.py`, `requirements.txt`, `.github/workflows/social-fetcher.yml`,
   `README.md`.
2. Di repo itu: **Settings → Secrets and variables → Actions → New repository
   secret**, buat secret dengan nama persis ini (isi nilainya sendiri, jangan
   pernah commit nilai secret ke kode):
   - `MONGO_URI` — wajib, URI MongoDB Atlas yang sama dengan bot.
   - `IG_SESSION_ID` — opsional, hanya bila memakai session akun khusus bot.
3. Uji manual: tab **Actions → social-fetcher → Run workflow**. Log harus
   berakhir `selesai: N target, M antre baru` dan `SELF-TEST OK`.
4. Buat pemicu tiap 5 menit di cron-job.org (pola watchdogii):
   - URL: `https://api.github.com/repos/<username>/<repo>/actions/workflows/social-fetcher.yml/dispatches`
   - Method: `POST`, body JSON: `{"ref":"main"}`
   - Header: `Authorization: Bearer <PAT>`, `Accept: application/vnd.github+json`,
     `Content-Type: application/json`
   - PAT: fine-grained, hanya repo fetcher ini, izin **Actions: Read and write**.
   - Jadwal: tiap 5 menit.
5. Deploy bot RTmbot versi baru ke Railway (kode social yang sudah diperbaiki).
   Urutan aman: fetcher jalan dulu (langkah 3–4), baru deploy bot, supaya
   antrean sudah terisi saat polling Railway dimatikan.
6. Pantau: log Actions tiap 5 menit, dan log bot. Bila fetcher mati >15 menit
   bot mencetak peringatan heartbeat di log Railway.

## Rollback

Matikan cron-job fetcher, lalu kembalikan kode bot dari backup
`rtmbot-backup-20261214-210524.zip` dan deploy ulang. Antrean Mongo
(`social_post_queue`) boleh dibiarkan; bot lama mengabaikannya.
