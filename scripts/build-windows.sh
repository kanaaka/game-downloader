#!/usr/bin/env bash
# Bangun paket Windows (installer + portabel) dari Linux.
#
# Kenapa bukan PyInstaller: PyInstaller hanya bisa menghasilkan .exe kalau
# dijalankan DI Windows. Supaya build tetap bisa diulang dari mesin ini, yang
# dipakai adalah runtime Windows asli (python-build-standalone, membawa Tcl/Tk
# 8.6) plus wheel win_amd64. Yang berjalan di Windows nanti adalah interpreter
# Python asli dengan kode aplikasi di sampingnya — tidak ada kompilasi silang,
# jadi tidak ada kelas bug "cross-compiled binary".
#
# Butuh: wine, 7z, makensis, zip, curl.
set -euo pipefail

PYVER="3.13.18"
PBS_TAG="20261201"
APPVER="1.0.0"
NAME="GameDownloader"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="${WORK:-/home/kanaka/winbuild}"
OUT="$ROOT/dist"

command -v wine >/dev/null || { echo "wine tidak ada" >&2; exit 1; }
command -v makensis >/dev/null || { echo "makensis (NSIS) tidak ada" >&2; exit 1; }

export WINEDEBUG=-all

mkdir -p "$WORK" "$OUT"
cd "$WORK"

# ---- runtime Windows ---------------------------------------------------- #
if [ ! -d "$WORK/pbs/python" ]; then
  echo "==> Unduh Python $PYVER (windows amd64, dengan Tcl/Tk)"
  curl -sL -o pbs.tar.gz \
    "https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}/cpython-${PYVER}%2B${PBS_TAG}-x86_64-pc-windows-msvc-install_only.tar.gz"
  rm -rf pbs && mkdir pbs && tar xzf pbs.tar.gz -C pbs
fi

rm -rf app && cp -a "$WORK/pbs/python" app
cd app
rm -f python*.pdb
rm -rf include libs

echo "==> Pasang dependensi (wheel win_amd64)"
cp "$ROOT/requirements.txt" .
wine python.exe -m pip install --quiet --no-warn-script-location -r requirements.txt

echo "==> Salin kode aplikasi"
cp "$ROOT/gui.py" .
cp -r "$ROOT/fg" .
rm -rf fg/__pycache__
cp "$ROOT/LICENSE" .

echo "==> Bundel aria2c.exe"
if [ ! -f aria2c.exe ]; then
  curl -sL -o ../aria2.zip \
    "https://github.com/aria2/aria2/releases/download/release-1.37.0/aria2-1.37.0-win-64bit-build1.zip"
  ( cd .. && rm -rf aria2x && mkdir aria2x && cd aria2x && unzip -q ../aria2.zip
    cp "$(find . -name aria2c.exe | head -1)" "$WORK/app/" )
fi

# Paket pengembangan dan cache tidak ikut: pip tidak dibutuhkan saat runtime,
# dan __pycache__ hanya menambah ukuran tanpa manfaat.
rm -rf Lib/site-packages/pip Lib/site-packages/pip-* \
       Lib/site-packages/setuptools* Lib/site-packages/pkg_resources* 2>/dev/null || true
find . -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
find . -name '*.pyc' -delete 2>/dev/null || true

# Launcher: pythonw.exe supaya tidak ada jendela konsol hitam.
cat > "Game Downloader.bat" <<'BAT'
@echo off
cd /d "%~dp0"
start "" "%~dp0pythonw.exe" "%~dp0gui.py"
BAT

echo "==> Ikon"
"$ROOT/.venv/bin/python" - "$ROOT" "$WORK" <<'PY'
import sys
from PIL import Image
root, work = sys.argv[1], sys.argv[2]
src = f"{root}/build/AppDir/usr/share/icons/hicolor/256x256/apps/game-downloader.png"
im = Image.open(src).convert("RGBA")
im.save(f"{work}/icon.ico",
        sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])
print(f"    icon.ico {im.size}")
PY
cp "$WORK/icon.ico" .

# ---- paket -------------------------------------------------------------- #
cd "$WORK"
rm -rf stage && cp -a app stage
cd stage
rm -f README.txt
cat > README.txt <<'TXT'
Game Downloader 1.0.0 — Windows
==============================

Installer: klik dua kali GameDownloader-1.0.0-setup.exe lalu ikuti langkahnya.

Portabel:  ekstrak folder ini di mana saja, lalu klik dua kali
           "Game Downloader.bat". Tidak ada instalasi.

Python, Tk, dan aria2c sudah dibundel — tidak perlu memasang apa pun.

Preferensi disimpan di %USERPROFILE%\.config\game-downloader\config.json
dan sengaja TIDAK dihapus saat uninstall.

Windows SmartScreen bisa memperingatkan karena file belum ditandatangani.
Pilih "More info" lalu "Run anyway".
TXT
cd "$WORK"

echo "==> Installer NSIS"
( cd "$WORK" && makensis -V1 installer.nsi >/dev/null )
mv -f "$WORK/${NAME}-${APPVER}-setup.exe" "$OUT/"

echo "==> ZIP portabel"
rm -f "$OUT/${NAME}-${APPVER}-windows-portable.zip"
( cd stage && zip -qr "$OUT/${NAME}-${APPVER}-windows-portable.zip" . -x '*.pyc' )

cd "$OUT"
sha256sum "${NAME}-${APPVER}-setup.exe" "${NAME}-${APPVER}-windows-portable.zip" \
  > WINDOWS-SHA256SUMS.txt

echo
echo "Selesai:"
ls -lh "${NAME}-${APPVER}-setup.exe" "${NAME}-${APPVER}-windows-portable.zip"
