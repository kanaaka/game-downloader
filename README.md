# Game Downloader

GUI kecil untuk mencari game repack dan mengunduhnya lewat **FuckingFast**
(default, paralel) atau **Torrent** (aria2c).

Mencari langsung dari situs sumber, mengambil link hoster, lalu mengunduh
paralel dengan resume otomatis.

## Instalasi

Butuh Python 3.10+ dan Linux (tkinter, curl).

```bash
# dependensi sistem
sudo dnf install python3-tkinter curl      # Fedora
sudo apt install python3-tk curl           # Debian/Ubuntu

# clone & siapkan venv
git clone https://github.com/kanaaka/game-downloader.git
cd game-downloader
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Torrent lane juga butuh `aria2c` (`sudo dnf install aria2` / `sudo apt install aria2`).

## Jalankan

```bash
./gamedownloader
```

Buat launcher menu aplikasi (opsional):

```bash
cat > ~/.local/share/applications/game-downloader.desktop <<EOF
[Desktop Entry]
Type=Application
Name=Game Downloader
Exec=$PWD/gamedownloader
Icon=folder-download
Terminal=false
Categories=Network;FileTransfer;
EOF
```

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

**Catatan ruang:** label "Sisa" menunjukkan ruang kosong di folder tujuan,
bukan ukuran unduhan. Pastikan ruang kosong ≥ ukuran repack sebelum mulai,
karena arsip multi-part yang tidak lengkap tidak bisa diekstrak.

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
langsung. Kebanyakan judul sudah menyertakan link langsung di HTML-nya.

## Konfigurasi

Tersimpan di `~/.config/game-downloader/config.json`:

| kunci | arti |
|---|---|
| `download_dir` | folder terakhir dipilih |
| `lane` | `fast` atau `torrent` |
| `connections` | jumlah part paralel (default 4) |

## Kalau rusak

Situs sumber bisa berubah kapan saja. Kalau pencarian kosong, cek dulu apakah
endpoint WP REST API-nya masih mengembalikan JSON (lihat `BASE` di
`fg/site.py`). Kalau hoster mengganti mekanisme tombol, `resolve_cdn_url`
di `fg/fast.py` yang perlu disesuaikan.
