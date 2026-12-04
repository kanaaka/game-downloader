#!/usr/bin/env bash
# Bangun rilis: ZIP sumber + AppImage mandiri.
#
# Kenapa AppImage ini menyertakan Python sendiri: AppImage berjalan di distro
# apa pun, dan tiap distro punya versi Python serta Tk yang berbeda. Kalau
# binary-nya menumpang Python sistem, aplikasi ini akan gagal di Fedora,
# atau di distro yang Tk-nya tidak terpasang. Jadi runtime Python, Tk, dan
# semua dependensi ikut dibungkus.
#
# Pakai:  ./scripts/build-release.sh
# Hasil:  dist/game-downloader-<versi>-linux-x86_64.zip
#         dist/game-downloader-<versi>-linux-x86_64.AppImage
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# The version comes from build-windows.sh when present, so Linux and Windows
# artifacts of one release can never disagree about their number.
_APPVER="$(sed -n 's/^APPVER="\(.*\)"$/\1/p' "$(dirname "$0")/build-windows.sh" 2>/dev/null | head -1)"
VERSION="${_APPVER:-$(git describe --tags --abbrev=0 2>/dev/null | sed 's/^v//' || echo "0.0.0")}"
ARCH="x86_64"
NAME="game-downloader"
DIST="$ROOT/dist"
BUILD="$ROOT/build"
APP="$BUILD/AppDir"

echo "==> versi $VERSION ($ARCH)"

rm -rf "$APP" "$BUILD"/*.AppImage
mkdir -p "$DIST" "$APP/usr/bin" "$APP/usr/lib" "$APP/usr/share/applications" "$APP/usr/share/icons/hicolor/256x256/apps"

# ---------------------------------------------------------------- 1. ZIP sumber
echo "==> ZIP sumber"
ZIP="$DIST/$NAME-$VERSION-linux-$ARCH.zip"
rm -f "$ZIP"
STAGE="$(mktemp -d)"
mkdir -p "$STAGE/$NAME-$VERSION"
git ls-files -z \
  | grep -zvE '^\.(venv|git)/' \
  | while IFS= read -r -d '' f; do
      mkdir -p "$STAGE/$NAME-$VERSION/$(dirname "$f")"
      cp -p "$f" "$STAGE/$NAME-$VERSION/$f"
    done
# Launcher di dalam zip harus menyiapkan venv sendiri saat pertama dijalankan.
cat > "$STAGE/$NAME-$VERSION/gamedownloader" <<'LAUNCH'
#!/usr/bin/env bash
# Jalankan aplikasi. Kalau .venv belum ada, siapkan otomatis.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"
if [ ! -x .venv/bin/python ]; then
  echo "Menyiapkan venv untuk pertama kali…"
  PY=$(command -v python3 || true)
  [ -n "$PY" ] || { echo "Python 3 tidak ditemukan. Pasang python3 dulu." >&2; exit 1; }
  "$PY" -m venv .venv
  .venv/bin/python -m pip install --upgrade pip >/dev/null
  .venv/bin/python -m pip install -r requirements.txt
fi
exec .venv/bin/python "$HERE/gui.py" "$@"
LAUNCH
chmod +x "$STAGE/$NAME-$VERSION/gamedownloader"
( cd "$STAGE" && zip -qr "$ZIP" "$NAME-$VERSION" )
rm -rf "$STAGE"
echo "    $(basename "$ZIP")  $(du -h "$ZIP" | cut -f1)"

# ------------------------------------------------------------ 2. isi AppImage
echo "==> Menyalin aplikasi"
cp "$ROOT"/gui.py "$ROOT"/requirements.txt "$ROOT"/LICENSE "$ROOT"/README.md "$APP/usr/bin/" 2>/dev/null || true
chmod +x "$APP/usr/bin/gui.py" 2>/dev/null || true
cp -r "$ROOT/fg" "$APP/usr/bin/fg"
find "$APP/usr/bin/fg" -name '__pycache__' -type d -prune -exec rm -rf {} +

echo "==> Menyalin runtime Python + Tk + dependensi"
# Interpreter asli (ikut symlink-nya) dan seluruh stdlib.
PYREAL="$(readlink -f "$ROOT/.venv/bin/python")"
PYPREFIX="$("$PYREAL" -c 'import sys; print(sys.base_prefix)')"
echo "    python : $PYREAL"
echo "    prefix : $PYPREFIX"
PYVER="$("$PYREAL" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
# Stdlib HARUS di usr/lib/python$PYVER, karena PYTHONHOME=<AppDir>/usr membuat
# Python mencari sysconfig di sana. Versi sebelumnya menaruhnya di
# usr/lib/python/python$PYVER dan gagal dengan "Failed to import encodings".
mkdir -p "$APP/usr/lib"
cp -a "$PYPREFIX/lib/python$PYVER" "$APP/usr/lib/python$PYVER"
find "$APP/usr/lib/python$PYVER" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
# Buang bagian stdlib yang tidak dipakai GUI ini: tes, tkinter bawaan sistem
# (kita sudah menyalin yang terpakai), ensurepip, dan idlelib.
for junk in test tests ensurepip idlelib turtledemo; do
  rm -rf "$APP/usr/lib/python$PYVER/$junk"
done

# Lokasi librari dinamis berbeda antar distro (Debian: lib/x86_64-linux-gnu,
# Fedora: lib64). Cari, jangan asumsikan.
find_lib() { find "$PYPREFIX/lib" "$PYPREFIX/lib64" /usr/lib/x86_64-linux-gnu \
                  /usr/lib64 -maxdepth 1 -name "$1" 2>/dev/null | head -1; }
for so in "libpython$PYVER.so.1.0" libtcl8.6.so libtk8.6.so; do
  p="$(find_lib "$so")"
  if [ -n "$p" ]; then cp -aL "$p" "$APP/usr/lib/" && echo "    lib : $(basename "$p")";
  else echo "    lib : $so TIDAK DITEMUKAN" >&2; fi
done
# Skrip Tcl/Tk: butuh tcl8.6 + tk8.6, cari di beberapa lokasi kandidat.
for d in tcl8.6 tk8.6; do
  for cand in "$PYPREFIX/lib/$d" "$PYPREFIX/share/tcltk/$d" "/usr/lib/$d" "/usr/share/tcltk/$d"; do
    if [ -d "$cand" ]; then cp -a "$cand" "$APP/usr/lib/" && echo "    dir : $cand -> usr/lib/$d"; break; fi
  done
done

SP="$ROOT/.venv/lib/python$PYVER/site-packages"
DEST_SP="$APP/usr/lib/python$PYVER/site-packages"
mkdir -p "$DEST_SP"
# Salin SEMUA distribusi yang terpasang, bukan daftar manual. Daftar manual
# melewatkan dependensi transitif (certifi untuk curl_cffi, pycparser untuk
# cffi): AppImage-nya ter-build tetapi gagal saat dijalankan. Yang dibuang
# hanya paket pengembangan, sebab tidak pernah diimpor aplikasi.
for d in "$SP"/*/; do
  name="$(basename "$d")"
  case "$name" in
    __pycache__|pip|pip-*|setuptools|setuptools-*|wheel|wheel-*|_distutils_hack|pkg_resources) continue ;;
    pytest*|_pytest*|pluggy*|iniconfig*|coverage*|ruff*|sphinx*|furo*|myst*|docutils*|babel*|imagesize*|snowballstemmer*|alabaster*|markdown_it*|mdit_py_plugins*|pygments*|accessible_pygments*) continue ;;
  esac
  cp -a "$d" "$DEST_SP/"
done
for f in "$SP"/*.so; do
  [ -e "$f" ] && cp -a "$f" "$DEST_SP/"
done
find "$DEST_SP" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
echo "    deps: $(du -sh "$DEST_SP" | cut -f1) ($(ls "$DEST_SP" | wc -l) entri)"

echo "==> Icon + desktop entry"
"$ROOT/.venv/bin/python" "$ROOT/scripts/make-icon.py" "$APP/usr/share/icons/hicolor/256x256/apps/$NAME.png"
cat > "$APP/usr/share/applications/$NAME.desktop" <<'DESK'
[Desktop Entry]
Type=Application
Name=Game Downloader
Comment=Cari game repack dan unduh lewat FuckingFast atau Torrent
Exec=game-downloader
Icon=game-downloader
Terminal=false
Categories=Network;FileTransfer;Game;
DESK
cp "$APP/usr/share/icons/hicolor/256x256/apps/$NAME.png" "$APP/$NAME.png"
cp "$APP/usr/share/applications/$NAME.desktop" "$APP/$NAME.desktop"

echo "==> AppRun"
cat > "$APP/AppRun" <<APPRUN
#!/usr/bin/env bash
# Titik masuk AppImage: siapkan PATH, Tcl/Tk, lalu jalankan GUI.
set -euo pipefail
HERE="\$(cd "\$(dirname "\$0")" && pwd)"
export PYTHONHOME="\$HERE/usr"
export PYTHONPATH="\$HERE/usr/lib/python$PYVER:\$HERE/usr/lib/python$PYVER/site-packages:\$HERE/usr/bin"
export LD_LIBRARY_PATH="\$HERE/usr/lib:\${LD_LIBRARY_PATH:-}"
# Tk mencari skrip Tcl di sini.
export TCL_LIBRARY="\$HERE/usr/lib/tcl8.6"
export TK_LIBRARY="\$HERE/usr/lib/tk8.6"
exec "\$HERE/usr/bin/python$PYVER" "\$HERE/usr/bin/gui.py" "\$@"
APPRUN
chmod +x "$APP/AppRun"

mkdir -p "$APP/usr/bin"
cp "$PYREAL" "$APP/usr/bin/python$PYVER"
chmod +x "$APP/usr/bin/python$PYVER"

# ------------------------------------------------------------- 3. AppImage
echo "==> Membuat AppImage"
TOOL="${APPIMAGETOOL:-$BUILD/appimagetool}"
if [ ! -x "$TOOL" ]; then
  curl -fsSL -o "$TOOL" \
    https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage
  chmod +x "$TOOL"
fi
OUT="$DIST/$NAME-$VERSION-linux-$ARCH.AppImage"
rm -f "$OUT"
export ARCH
"$TOOL" --appimage-extract-and-run "$APP" "$OUT" >/dev/null 2>&1 \
  || "$TOOL" "$APP" "$OUT"
chmod +x "$OUT"
echo "    $(basename "$OUT")  $(du -h "$OUT" | cut -f1)"

echo
echo "Selesai:"
ls -lh "$DIST"
