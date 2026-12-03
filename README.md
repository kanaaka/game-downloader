# FitGirl Companion

GUI kecil untuk mencari game di fitgirl-repacks.site dan mengunduhnya lewat
**FuckingFast** (default, paralel) atau **Torrent** (aria2c).

## Jalankan

```bash
~/Games/fitgirl-companion/fitgirl
```

Atau dari menu aplikasi: **FitGirl Companion**.

## Cara pakai

1. Ketik nama game → **Cari**
2. Klik hasilnya (detail muncul di bawah: ukuran, jumlah part)
3. Pilih folder tujuan — tombol **Pilih…** atau dropdown drive yang ter-mount
4. Pilih jalur: **FuckingFast** (default) atau **Torrent**
5. **Unduh**

Progres per part tampil langsung. Tombol **Batal** menghentikan unduhan tapi
mempertahankan file parsial — jalankan lagi dan dia melanjutkan dari titik
terakhir.

Setelah selesai, ekstrak manual dari `part1.rar` dengan WinRAR/7z.

## Struktur

```
fg/
  site.py        pencarian (WP REST API) + ambil detail game
  privatebin.py  dekripsi paste mirror (base58 → PBKDF2 → AES-GCM → zlib)
  fast.py        resolve CDN + unduh paralel via curl
  torrent.py     magnet → aria2c
  config.py      preferensi + deteksi drive
gui.py           antarmuka tkinter
```

## Catatan teknis

**Resolve FuckingFast** butuh `curl_cffi` dengan `impersonate="chrome"` untuk
melewati Cloudflare. Setelah dapat halaman file, URL CDN diambil dari header
`hx-redirect` hasil `POST /f/<id>/go` — bukan dari HTML.

**Unduhan memakai `curl` CLI**, bukan `curl_cffi`. Alasannya: loop streaming
sinkron di curl_cffi memblokir di dalam C dan tidak bisa diinterupsi dari
thread lain, jadi koneksi macet akan menggantung worker selamanya. Proses anak
selalu bisa di-terminate, dan curl memberi resume native (`-C -`) plus
watchdog kecepatan (`--speed-limit`/`--speed-time`).

**Paste mirror** hanya dipakai kalau halaman game tidak memuat link hoster
langsung. Kebanyakan judul sudah menyertakan FuckingFast di HTML-nya.

## Konfigurasi

Tersimpan di `~/.config/fitgirl-companion/config.json`:

| kunci | arti |
|---|---|
| `download_dir` | folder terakhir dipilih |
| `lane` | `fast` atau `torrent` |
| `connections` | jumlah part paralel (default 4) |

## Kalau rusak

Situs bisa berubah kapan saja. Kalau pencarian kosong, cek dulu apakah
`https://fitgirl-repacks.site/wp-json/wp/v2/posts?search=test` masih
mengembalikan JSON. Kalau hoster mengganti mekanisme tombol, `resolve_cdn_url`
di `fg/fast.py` yang perlu disesuaikan.
