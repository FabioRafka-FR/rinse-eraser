# Rinse Eraser

**Bilas watermark dari respons LLM.** Satu proxy lokal, berlaku untuk semua router yang bicara format OpenAI.

```
client  →  Rinse (:8080)  →  upstream
                             ├─ xrouter    http://127.0.0.1:20128/v1
                             ├─ 9router    http://127.0.0.1:<port>/v1
                             ├─ router lain http://127.0.0.1:<port>/v1
                             ├─ provider   https://llm.contoh.id/v1
                             └─ apa pun berformat OpenAI
```

Tidak ada yang spesifik terhadap satu router: Rinse meneruskan request apa adanya
(header auth ikut lewat), lalu membuang baris watermark dari jawaban sebelum sampai ke client.

## Kenapa

Banyak provider sekarang menempelkan baris promosi di output, mis:

```
🛡 ACME | Key resmi hanya dari @acme_ai. Beli dari pihak lain = key tidak sah.
```

Watermark itu teks biasa, jadi bisa dibersihkan di sisi client. Ini **bukan** bypass auth,
bukan pencurian kuota: request tetap ke akun sendiri dan limit tetap dihitung normal.
Yang berubah cuma teksnya.

## Mulai cepat

```bash
# 1. jalankan (upstream = router yang kamu pakai)
python3 rinse.py --listen 8080 --upstream http://127.0.0.1:20128/v1

# 2. arahkan client ke Rinse, bukan langsung ke router
#    base URL: http://127.0.0.1:8080/v1
```

Tidak ada dependensi: Python 3.9+ stdlib saja.

## Pola

Semua pola ada di `patterns.txt`, satu regex per baris, reload otomatis tanpa restart:

```
# contoh: baris brand
(?:\n\s*)?🛡?\ufe0f?\s*ACME\s*\|[^\n]*

# provider lain tinggal tambah
# (?i)^\s*powered by [^\n]*$
```

Pola yang sifatnya pribadi taruh di `patterns.local.txt` (sudah di-gitignore,
contoh formatnya ada di `patterns.local.example.txt`). Kedua file dimuat bersama.

Prinsip menulis pola: **ikat ke bentuk khas** (emoji, handle, awalan baris), jangan ke satu
kata umum, nanti jawaban yang menyebut nama provider ikut terhapus.

## Mode belajar

Kalau watermark provider baru belum dikenal:

```bash
python3 rinse.py --listen 8080 --upstream ... --learn candidates.txt
```

Setiap baris yang muncul di ≥3 respons dan belum cocok pola akan dicatat ke
`candidates.txt`. Tinjau, ambil yang benar, jadikan pola.

## Cara kerja

```
1. request diteruskan ke upstream, header auth apa adanya
2. respons dibaca per baris:
     content / reasoning_content   (non-stream: message, stream: delta)
3. tiap baris dicocokkan ke pola, dalam bentuk dinormalisasi NFKC
   -> baris yang cocok dibuang, sisanya diteruskan
4. zero-width & karakter Cf dibuang dari teks yang lolos
5. streaming: baris terakhir yang belum utuh ditahan sampai newline berikutnya,
   jadi watermark yang terpecah antar chunk tetap terdeteksi utuh
```

## Batas

- Hanya membersihkan **watermark berbentuk teks baris**. Watermark semantik
  (pilihan kata, akrostik, pola kalimat) tidak bisa dihapus regex.
- `tool_calls.arguments` belum difilter (langka, tapi bisa ditambah).
- Kalau upstream mengompres respons (gzip/br), Rinse sudah meminta `identity`.
- Watermark bukan suspend: kalau akun kena batas karena dipakai banyak jaringan,
  itu urusan lain (limit IP / multi-user), bukan ini.

## Tes

```bash
python3 selftest.py
# OK  non-stream: watermark hilang, teks lain utuh
# OK  stream:     watermark hilang, teks lain utuh
```

## Opsional: systemd

```ini
# /etc/systemd/system/rinse.service
[Unit]
Description=Rinse Eraser proxy
After=network.target

[Service]
ExecStart=/usr/bin/python3 /home/USER/rinse/rinse.py --listen 8080 --upstream http://127.0.0.1:20128/v1
Restart=always
User=USER

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now rinse
```

## Keamanan

- Bind ke `127.0.0.1` (default). Jangan buka ke publik tanpa auth.
- Jangan pernah menaruh API key di repo ini atau membagikan link share akun.

## Lisensi

MIT - lihat [LICENSE](LICENSE).
