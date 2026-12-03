# Game Downloader

[![Rilis terbaru](https://img.shields.io/github/v/release/kanaaka/game-downloader?label=rilis)](https://github.com/kanaaka/game-downloader/releases/latest)
[![Tes](https://img.shields.io/badge/tes-45%20lulus-brightgreen)](#pengujian)

GUI kecil untuk mencari game repack dan mengunduhnya lewat **FuckingFast**
(default, paralel) atau **Torrent** (aria2c).

Mencari langsung dari situs sumber, mengambil link hoster, lalu mengunduh
paralel dengan resume otomatis.

Rilis terbaru: [v1.0.0](https://github.com/kanaaka/game-downloader/releases/tag/v1.0.0)

## Unduh siap pakai

Dari [halaman rilis](https://github.com/kanaaka/game-downloader/releases/latest):

**AppImage** — tidak perlu instal apa pun, Python dan Tk sudah dibungkus:

```bash
chmod +x game-downloader-1.0.0-linux-x86_64.AppImage
./game-downloader-1.0.0-linux-x86_64.AppImage
```

**ZIP sumber** — launcher menyiapkan venv sendiri saat pertama dijalankan,
butuh `python3` dan `python3-tk` dari distro:

```bash
unzip game-downloader-1.0.0-linux-x86_64.zip
cd game-downloader-1.0.0 && ./gamedownloader
```

Keduanya disertai `SHA256SUMS.txt` di halaman rilis.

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
.venv/bin/python -m pip install -r requirements.txt
```

Pakai `python -m pip`, bukan `.venv/bin/pip`: kalau folder venv pernah
dipindah atau di-clone ulang, shebang di dalam skrip `pip` masih menunjuk
ke path lama dan gagal dengan `bad interpreter`.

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

### Resume unduhan

Aplikasi mencatat progres di `<folder tujuan>/.fgstate.json`: ukuran total dan
posisi terakhir tiap part. Ini bukan hiasan — URL CDN FuckingFast mati bersama
token resolve-nya, jadi setelah internet putus aplikasi tidak bisa lagi menebak
ukuran file lewat probe `Range`. Tanpa state file, progress bar jadi tak-tentu
dan resume terlihat seperti mulai dari nol.

Yang terjadi saat kamu membuka aplikasi lagi dan menekan Unduh:

- part yang sudah lengkap ditandai `selesai` (hijau di dialog pilih part)
- part setengah jadi menampilkan `22% (114.4 MB)` dan dilanjutkan dari byte itu
- part yang hilang dari disk otomatis dikembalikan ke status `partial`

State file aman dihapus kapan saja; aplikasi akan menganggap semuanya belum
pernah diunduh dan memindai ulang file yang ada di disk.

### Pilih part tertentu

Tombol **Pilih Part…** membuka checklist semua part dengan status masing-masing.
Default yang dicentang: **hanya part yang belum selesai**. Berguna kalau
unduhan putus di 7/12 dan resume menghasilkan data yang tidak mau disatukan —
tinggal centang ulang part yang masih kurang, atau pakai **Semua** untuk
mengulang dari awal.

Part diidentifikasi lewat ID FuckingFast, bukan nama file, supaya mengganti nama
file lokal tidak mengacaukan status.

## Struktur

```
fg/
  site.py        pencarian (WP REST API) + ambil detail game
  privatebin.py  dekripsi paste mirror (base58 → PBKDF2 → AES-GCM → zlib)
  fast.py        resolve CDN + unduh paralel via curl
  torrent.py     magnet → aria2c, progress + klasifikasi exit code
  state.py       .fgstate.json: total & posisi tiap part (resume)
  partselect.py  dialog checklist pilih part
  config.py      preferensi + deteksi drive
gui.py           antarmuka tkinter
tests/           tes unit (tanpa jaringan)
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

**Resume torrent** diserahkan ke aria2c lewat `.aria2` control file +
`--continue=true` dan `--check-integrity=true`. Bug lama: kalau aria2c menolak
start (mis. bentrok `--allow-overwrite=false`), exit code 0 membuat aplikasi
melaporkan "SELESAI" untuk unduhan yang tidak pernah jalan. Sekarang setiap exit
code dipetakan ke pesan yang jelas (`torrent.explain_exit`) dan status akhir
tidak pernah berbohong soal sukses.

## Pengujian

```bash
.venv/bin/python -m unittest discover -s tests -v
```

45 tes, tidak menyentuh jaringan: tiap kasus membangun folder sementara sendiri.

Verifikasi GUI dikerjakan pada Xvfb 1200x820 dengan **pengukuran numerik**
(geometri tile, status label, pixel-diff) — bukan dengan melihat screenshot.
Angka yang dipakai di catatan rilis diambil dari pengukuran itu.

## Konfigurasi

Tersimpan di `~/.config/game-downloader/config.json`:

| kunci | arti |
|---|---|
| `download_dir` | folder terakhir dipilih |
| `lane` | `fast` atau `torrent` |
| `connections` | jumlah part paralel (default 4) |

## Windows

Aplikasi ini **belum sepenuhnya portabel**. Bagian unduhan, pencarian, dan
antarmuka sudah lintas platform, tapi ada tiga tempat di kode yang masih
memakai API khusus Linux. Kalau kamu mau build versi Windows, **kerjakan dulu
bagian [Porting](#porting-yang-diperlukan)** di bawah — tanpa itu, aplikasi akan
crash saat dibuka.

### Yang sudah portabel

- `tkinter` — sudah termasuk di installer Python resmi untuk Windows
- `curl_cffi`, `cryptography`, `lxml` — semuanya punya wheel Windows di PyPI
- Semua `subprocess` dipanggil dengan argumen berupa list, **tanpa `shell=True`** — jadi tidak ada masalah quoting di `cmd.exe`
- `threading`, `tempfile`, `pathlib` — netral

### Porting yang diperlukan

**1. `os.statvfs()` → `shutil.disk_usage()`** — `fg/config.py`, fungsi `free_bytes()`

`os.statvfs` tidak ada di Windows dan akan melempar `AttributeError`. Ganti dengan:

```python
def free_bytes(path: str) -> int:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0
```

Tambahkan `import shutil` di bagian atas file.

**2. Deteksi drive** — `fg/config.py`, fungsi `writable_mounts()`

Fungsi ini membaca `/proc/mounts` dan memindai `/media`, `/run/media`, `/mnt`.
Di Windows semuanya tidak ada, jadi dropdown folder tujuan akan kosong.
Tambahkan cabang untuk Windows:

```python
def _windows_drives() -> list[str]:
    import string
    out = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        if os.path.isdir(root):
            out.append(root)
    return out

def writable_mounts() -> list[str]:
    if os.name == "nt":
        return [str(Path.home() / "Downloads")] + _windows_drives()
    # ... kode Linux yang sudah ada ...
```

Python 3.12+ juga punya `os.listdrives()` yang lebih rapi, kalau mau pakai itu.

**3. `curl` dan `aria2c` harus tersedia di PATH**

Aplikasi memanggil `curl` (jalur FuckingFast) dan `aria2c` (jalur Torrent)
sebagai program eksternal. Di Windows keduanya tidak terpasang secara default:

- `curl` — **sudah ada** di Windows 10 build 1803 ke atas (`C:\Windows\System32\curl.exe`). Tidak perlu install apa-apa.
- `aria2c` — perlu diunduh manual dari <https://aria2.github.io/>, lalu folder `aria2-x.y.z-win-64bit` dimasukkan ke `PATH`. Tanpa ini, hanya jalur **FuckingFast** yang bisa dipakai; jalur Torrent akan menampilkan pesan `aria2c tidak ditemukan`.

Kalau `curl` tetap tidak ditemukan, `shutil.which("curl")` akan `None` dan kode jatuh ke `/usr/bin/curl` (`fg/fast.py` baris 32) — path itu tidak ada di Windows. Ubah fallback-nya jadi `"curl"` saja supaya Windows mencarinya di `PATH`.

**4. `start_new_session=True`** — `fg/fast.py`, `fg/torrent.py`

Di Windows argumen ini **diabaikan**, tapi tidak error. `terminate()` dan
`kill()` tetap berfungsi, jadi tombol **Batal** tetap bekerja. Tidak perlu diubah.

### Build `.exe` dengan PyInstaller

Jalankan **di mesin Windows**, bukan di Linux — PyInstaller tidak bisa
menghasilkan `.exe` dari Linux tanpa Wine.

```powershell
# 1. Siapkan environment
py -3.11 -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
pip install pyinstaller

# 2. Build
pyinstaller --noconfirm --windowed --name "Game Downloader" ^
  --onedir ^
  --collect-all curl_cffi ^
  gui.py

# 3. Hasilnya di
.\dist\Game Downloader\Game Downloader.exe
```

Catatan penting:

- **Pakai `--onedir`, bukan `--onefile`.** Mode `--onefile` mengekstrak seluruh
  isi ke folder temp setiap kali dijalankan — startup jadi 3-5 detik dan kadang
  diblokir antivirus.
- **`--collect-all curl_cffi` wajib.** Paket itu membawa library native
  (`.pyd` + `.dll`) yang tidak terdeteksi otomatis oleh PyInstaller. Tanpa flag
  ini, aplikasi akan crash saat `import curl_cffi`.
- Kalau `cryptography` ikut bermasalah, tambahkan `--collect-all cryptography`.
- Setelah build, **uji `.exe`-nya di mesin lain** yang belum ada Python — untuk
  memastikan tidak ada dependensi yang tertinggal.

### Build otomatis lewat GitHub Actions

Cara paling bersih: biarkan GitHub yang build, kamu tinggal unduh hasilnya.
Buat file `.github/workflows/build-windows.yml`:

```yaml
name: Build Windows

on:
  push:
    tags: ["v*"]
  workflow_dispatch:

jobs:
  build:
    runs-on: windows-latest
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install dependencies
        run: |
          python -m pip install --upgrade pip
          pip install -r requirements.txt
          pip install pyinstaller

      - name: Build
        run: |
          pyinstaller --noconfirm --windowed --name "Game Downloader" `
            --onedir `
            --collect-all curl_cffi `
            gui.py

      - uses: actions/upload-artifact@v4
        with:
          name: Game-Downloader-Windows
          path: dist/Game Downloader/
```

Workflow ini **belum ada di repo**. Setelah dikomit, setiap push tag `v*` atau
menekan *Run workflow* manual akan menghasilkan `.exe` sebagai artifact.

### Alternatif: jalankan tanpa compile

Kalau hanya ingin memakainya di Windows tanpa repot build, cukup install Python
3.10+ lalu:

```powershell
git clone https://github.com/kanaaka/game-downloader.git
cd game-downloader
py -3.11 -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
python gui.py
```

Tetap perlu menyelesaikan bagian [Porting](#porting-yang-diperlukan) di atas
lebih dulu (poin 1 dan 2), karena tanpa itu aplikasi crash di Windows.

---

Dipersembahkan untuk yang suka ngoprek. Kalau kamu berhasil build versi Windows
yang jalan, kabari lewat issue — nanti panduan ini bisa diperbarui.

## Kalau rusak

Situs sumber bisa berubah kapan saja. Kalau pencarian kosong, cek dulu apakah
endpoint WP REST API-nya masih mengembalikan JSON (lihat `BASE` di
`fg/site.py`). Kalau hoster mengganti mekanisme tombol, `resolve_cdn_url`
di `fg/fast.py` yang perlu disesuaikan.
