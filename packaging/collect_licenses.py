#!/usr/bin/env python3
"""Generate THIRD-PARTY-LICENSES/ for a PyInstaller dist folder.

Scans the dist tree for bundled binaries, maps each known library
to its license, copies the license texts from ../licenses/, and
writes INDEX.md with the per-library mapping. Unknown binaries
are listed in INDEX.md as UNMAPPED and make the script exit 1,
so a new bundled library cannot slip in without a license entry.

Usage:
  python3 packaging/collect_licenses.py --dist dist/MefesInstaller \
      --out dist/MefesInstaller-linux/THIRD-PARTY-LICENSES
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

INSTALLER_DIR = Path(__file__).resolve().parent.parent
LICENSES_DIR = INSTALLER_DIR / "licenses"

# (regex on file name, component, license label, text files, source)
RULES = [
    (r"^MefesInstaller(\.exe)?$", "Mefes Tools", "MIT",
     [], "this project (LICENSE)"),
    (r"^(MSVCP|VCRUNTIME)140.*\.dll$",
     "Microsoft Visual C++ runtime",
     "Microsoft Visual Studio license terms (runtime redistribution)",
     [], "https://visualstudio.microsoft.com/license-terms/"),
    (r"^(lib)?Qt6.*\.(so.*|dll)$|^PySide6/.*|^libpyside6.*|^pyside6\..*",
     "Qt 6 / PySide6", "LGPL-3.0-only",
     ["LGPL-3.0-only.txt", "GPL-3.0-only.txt"],
     "https://code.qt.io/cgit/pyside/pyside-setup.git/"),
    (r"^shiboken6/.*|^(lib)?shiboken6.*",
     "Shiboken6", "LGPL-3.0-only",
     ["LGPL-3.0-only.txt", "GPL-3.0-only.txt"],
     "https://code.qt.io/cgit/pyside/pyside-setup.git/"),
    (r"^libpython3\..*|^python3\.14/.*|^python3(12)?\.dll$|^_.*\.pyd$"
     r"|^select\.pyd$|^pyexpat|unicodedata\.pyd$|^base_library\.zip$",
     "Python", "PSF-2.0", ["Python-PSF.txt"],
     "https://www.python.org/downloads/source/"),
    (r"^lib(ssl|crypto)\.so.*|^lib(ssl|crypto)-3\.dll$",
     "OpenSSL", "Apache-2.0", ["OpenSSL.txt"],
     "https://github.com/openssl/openssl"),
    (r"^opengl32sw\.dll$", "Mesa (software OpenGL)", "MIT",
     ["MIT.txt"], "https://mesa3d.org/"),
    (r"^libicu(data|i18n|uc)\.so.*", "ICU", "ICU License",
     ["ICU.txt"], "https://icu.unicode.org/"),
    (r"^lib(glib|gobject|gio|gmodule|gthread)-2\.0\.so.*",
     "GLib", "LGPL-2.1-or-later", ["LGPL-2.1-or-later.txt"],
     "https://gitlab.gnome.org/GNOME/glib"),
    (r"^lib(gtk|gdk)-3\.so.*|^libgdk_pixbuf-2\.0\.so.*",
     "GTK 3 / gdk-pixbuf", "LGPL-2.1-or-later",
     ["LGPL-2.1-or-later.txt"], "https://gitlab.gnome.org/GNOME/gtk"),
    (r"^lib(atk|atspi).*\.so.*", "ATK / AT-SPI2",
     "LGPL-2.1-or-later", ["LGPL-2.1-or-later.txt"],
     "https://gitlab.gnome.org/GNOME/at-spi2-core"),
    (r"^libcairo.*\.so.*|^libpixman-1\.so.*", "cairo / pixman",
     "LGPL-2.1-or-later OR MPL-1.1", ["LGPL-2.1-or-later.txt"],
     "https://gitlab.freedesktop.org/cairo/cairo"),
    (r"^libpango.*\.so.*", "Pango", "LGPL-2.1-or-later",
     ["LGPL-2.1-or-later.txt"],
     "https://gitlab.gnome.org/GNOME/pango"),
    (r"^libharfbuzz\.so.*", "HarfBuzz", "MIT (old style)",
     ["MIT.txt"], "https://github.com/harfbuzz/harfbuzz"),
    (r"^libfreetype\.so.*", "FreeType", "FTL OR GPL-2.0-or-later",
     ["FTL.txt"], "https://gitlab.freedesktop.org/freetype/freetype"),
    (r"^libfontconfig\.so.*", "fontconfig", "MIT",
     ["MIT.txt"], "https://gitlab.freedesktop.org/fontconfig/fontconfig"),
    (r"^libfribidi\.so.*|^libthai\.so.*|^libdatrie\.so.*",
     "FriBidi / libthai / libdatrie", "LGPL-2.1-or-later",
     ["LGPL-2.1-or-later.txt"], "https://github.com/fribidi/fribidi"),
    (r"^libgraphite2\.so.*", "Graphite2",
     "LGPL-2.1-or-later OR MPL-1.1 OR GPL-2.0-or-later",
     ["LGPL-2.1-or-later.txt"], "https://github.com/silnrsi/graphite"),
    (r"^libdbus-1\.so.*", "D-Bus", "AFL-2.1 OR GPL-2.0-or-later",
     ["AFL-2.1.txt"], "https://gitlab.freedesktop.org/dbus/dbus"),
    (r"^libsystemd\.so.*", "systemd (libsystemd)",
     "LGPL-2.1-or-later", ["LGPL-2.1-or-later.txt"],
     "https://github.com/systemd/systemd"),
    (r"^lib(blkid|mount)\.so.*", "util-linux (libblkid/libmount)",
     "LGPL-2.1-or-later", ["LGPL-2.1-or-later.txt"],
     "https://github.com/util-linux/util-linux"),
    (r"^libseccomp\.so.*", "libseccomp", "LGPL-2.1-or-later",
     ["LGPL-2.1-or-later.txt"], "https://github.com/seccomp/libseccomp"),
    (r"^lib(keyutils|com_err)\.so.*", "keyutils / e2fsprogs libs",
     "LGPL-2.1-or-later", ["LGPL-2.1-or-later.txt"],
     "https://git.kernel.org/pub/scm/linux/kernel/git/dhowells/keyutils.git"),
    (r"^lib(krb5|krb5support|k5crypto|gssapi_krb5)\.so.*", "MIT Kerberos",
     "MIT", ["MIT.txt"], "https://web.mit.edu/kerberos/"),
    (r"^libepoxy\.so.*", "libepoxy", "MIT", ["MIT.txt"],
     "https://github.com/anholt/libepoxy"),
    (r"^libgbm\.so.*", "Mesa (libgbm)", "MIT", ["MIT.txt"],
     "https://mesa3d.org/"),
    (r"^libxkbcommon.*\.so.*", "libxkbcommon", "MIT",
     ["MIT.txt"], "https://xkbcommon.org/"),
    (r"^lib(X11|Xau|Xcomposite|Xcursor|Xdamage|Xdmcp|Xext|Xfixes|Xi"
     r"|Xinerama|Xrandr|Xrender)\.so.*|^libX11-xcb\.so.*",
     "X11 client libraries", "MIT/X11", ["MIT.txt"],
     "https://gitlab.freedesktop.org/xorg/lib"),
    (r"^libxcb.*\.so.*", "libxcb", "MIT/X11", ["MIT.txt"],
     "https://gitlab.freedesktop.org/xorg/lib/libxcb"),
    (r"^lib(cloudproviders|tinysparql|json-glib|glycin).*\.so.*",
     "libcloudproviders / TinySPARQL / json-glib / glycin",
     "LGPL-2.1-or-later", ["LGPL-2.1-or-later.txt"],
     "https://gitlab.gnome.org/GNOME"),
    (r"^libxml2\.so.*", "libxml2", "MIT", ["MIT.txt"],
     "https://gitlab.gnome.org/GNOME/libxml2"),
    (r"^libpng16\.so.*", "libpng", "libpng-2.0 (zlib-style)",
     ["Zlib.txt"], "https://github.com/pnggroup/libpng"),
    (r"^libz\.so.*", "zlib", "Zlib", ["Zlib.txt"],
     "https://zlib.net/"),
    (r"^libzstd\.so.*", "zstd", "BSD-3-Clause OR GPL-2.0-only",
     ["BSD-3-Clause.txt"], "https://github.com/facebook/zstd"),
    (r"^liblzma\.so.*", "xz / liblzma", "0BSD / LGPL-2.1-or-later",
     ["LGPL-2.1-or-later.txt"], "https://github.com/tukaani-project/xz"),
    (r"^libbz2\.so.*", "bzip2", "bzip2-1.0.6 (BSD-style)",
     ["BSD-3-Clause.txt"], "https://sourceware.org/bzip2/"),
    (r"^libbrotli.*\.so.*", "Brotli", "MIT", ["MIT.txt"],
     "https://github.com/google/brotli"),
    (r"^libexpat\.so.*", "Expat", "MIT", ["MIT.txt"],
     "https://github.com/libexpat/libexpat"),
    (r"^libffi\.so.*|^libffi-8\.dll$", "libffi", "MIT",
     ["MIT.txt"], "https://github.com/libffi/libffi"),
    (r"^libpcre2-8\.so.*", "PCRE2", "BSD-3-Clause",
     ["BSD-3-Clause.txt"], "https://github.com/PCRE2Project/pcre2"),
    (r"^libsqlite3\.so.*", "SQLite", "Public Domain", [],
     "https://sqlite.org/"),
    (r"^libmpdec\.so.*", "mpdecimal", "BSD-2-Clause",
     ["BSD-3-Clause.txt"], "https://www.bytereef.org/mpdecimal/"),
    (r"^lib(gcc_s|stdc\+\+)\.so.*", "GCC runtime libraries",
     "GPL-3.0-or-later WITH GCC-exception-3.1",
     ["GPL-3.0-only.txt"], "https://gcc.gnu.org/"),
    (r"^lib(Fcitx5Qt6.*|gudev-1\.0|proxy|ts|udev|unistring)\.so.*",
     "Fcitx5 Qt / libgudev / libproxy / tslib / libudev / libunistring",
     "LGPL-2.1-or-later", ["LGPL-2.1-or-later.txt"],
     "https://github.com/fcitx/fcitx5-qt"),
    (r"^lib(ICE|SM|evdev|input|mtdev|wacom)\.so.*",
     "X11 ICE/SM / libevdev / libinput / mtdev / libwacom", "MIT/X11",
     ["MIT.txt"], "https://gitlab.freedesktop.org/libinput/libinput"),
    (r"^lib(b2|curl|deflate|double-conversion|duktape|lua|md4c|nghttp2|nghttp3|ngtcp2.*|psl|ssh2)\.so.*",
     "BLAKE2 / curl / libdeflate / double-conversion / Duktape / Lua / md4c / nghttp2 / ngtcp2 / libpsl / libssh2",
     "MIT / BSD-style", ["MIT.txt", "BSD-3-Clause.txt"],
     "https://curl.se/"),
    (r"^lib(idn2|jbig)\.so.*", "libidn2 / JBIG-KIT",
     "LGPL-2.1-or-later OR GPL-2.0-or-later",
     ["LGPL-2.1-or-later.txt"], "https://gitlab.com/libidn/libidn2"),
    (r"^lib(jpeg|openjp2|sharpyuv|tiff|webp.*)\.so.*",
     "libjpeg-turbo / OpenJPEG / libwebp / LibTIFF",
     "BSD-3-Clause / IJG", ["BSD-3-Clause.txt"],
     "https://github.com/libjpeg-turbo/libjpeg-turbo"),
    (r"^lib(pcre2-16|uuid)\.so.*", "PCRE2 / util-linux libuuid",
     "BSD-3-Clause", ["BSD-3-Clause.txt"],
     "https://github.com/PCRE2Project/pcre2"),
    (r"^lib(pxbackend-1\.0|uring)\.so.*",
     "libproxy backends / liburing", "LGPL-2.1-or-later OR MIT",
     ["LGPL-2.1-or-later.txt", "MIT.txt"],
     "https://github.com/axboe/liburing"),
    (r"^libgomp\.so.*", "GCC OpenMP runtime",
     "GPL-3.0-or-later WITH GCC-exception-3.1",
     ["GPL-3.0-only.txt"], "https://gcc.gnu.org/"),
]

BINARY_SUFFIXES = (".so", ".dll", ".pyd", ".exe")


def is_binary(path: Path) -> bool:
    name = path.name
    if name in ("MefesInstaller", "MefesInstaller.exe",
                "base_library.zip"):
        return True
    return any(s in name for s in BINARY_SUFFIXES)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", required=True,
                    help="PyInstaller onedir output folder")
    ap.add_argument("--out", required=True,
                    help="THIRD-PARTY-LICENSES output folder")
    args = ap.parse_args()
    dist, out = Path(args.dist), Path(args.out)
    if not dist.is_dir():
        print(f"dist folder not found: {dist}", file=sys.stderr)
        return 2

    compiled = [(re.compile(p), comp, label, texts, src)
                for p, comp, label, texts, src in RULES]
    components: dict[str, dict] = {}
    unmapped: list[str] = []
    for path in sorted(dist.rglob("*")):
        if not path.is_file() or not is_binary(path):
            continue
        rel = path.relative_to(dist).as_posix()
        # PyInstaller onedir puts payload under _internal/; match
        # rules against the path below that as well as the basename.
        probe = rel[len("_internal/"):] if rel.startswith(
            "_internal/") else rel
        for rx, comp, label, texts, src in compiled:
            if rx.search(probe) or rx.search(path.name):
                entry = components.setdefault(
                    comp, {"label": label, "texts": texts,
                           "src": src, "files": []})
                entry["files"].append(rel)
                break
        else:
            unmapped.append(rel)

    out.mkdir(parents=True, exist_ok=True)
    needed_texts = sorted({t for e in components.values()
                           for t in e["texts"]})
    for text in needed_texts:
        src = LICENSES_DIR / text
        if not src.is_file():
            print(f"license text missing: {src}", file=sys.stderr)
            return 2
        shutil.copy2(src, out / text)

    lines = [
        "# Third-party licenses (bundled binaries)",
        "",
        "Generated by `packaging/collect_licenses.py` from the",
        "actual contents of this package. License texts are in",
        "this folder. See NOTICE.md for fetched components.",
        "",
    ]
    for comp in sorted(components):
        e = components[comp]
        lines.append(f"## {comp} — {e['label']}")
        lines.append(f"- Source: {e['src']}")
        if e["texts"]:
            lines.append("- License text: " + ", ".join(e["texts"]))
        lines.append(f"- Bundled files: {len(e['files'])} "
                     f"(e.g. {e['files'][0]})")
        lines.append("")
    if unmapped:
        lines.append("## UNMAPPED (license not recorded)")
        lines.extend(f"- {u}" for u in unmapped)
        lines.append("")
    (out / "INDEX.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"licenses collected: {len(components)} components, "
          f"{len(needed_texts)} texts, {len(unmapped)} unmapped")
    if unmapped:
        print("unmapped binaries need a RULES entry in "
              "collect_licenses.py:", file=sys.stderr)
        for u in unmapped:
            print(f"  {u}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
