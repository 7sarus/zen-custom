#!/usr/bin/env python3
"""Check upstream Zen kernel, NVIDIA open modules (matched to Arch extra), and Acer WMI."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKGBUILD = ROOT / "PKGBUILD"
ACER_DIR = ROOT / "acer-wmi-battery"
ACER_FILES = ("acer-wmi-battery.c", "Makefile")

ZEN_RELEASE_API = "https://api.github.com/repos/zen-kernel/zen-kernel/releases/latest"
ARCH_NVIDIA_API = "https://archlinux.org/packages/extra/x86_64/nvidia-utils/json/"
NVIDIA_TAG_API = "https://api.github.com/repos/NVIDIA/open-gpu-kernel-modules/releases/tags/{tag}"
ACER_RAW_URL = "https://raw.githubusercontent.com/frederik-h/acer-wmi-battery/main/{name}"


def fetch(url: str, *, github_api: bool = False) -> bytes:
    headers = {"User-Agent": "zen-custom-updater"}
    if github_api:
        headers["Accept"] = "application/vnd.github+json"
        if token := os.environ.get("GITHUB_TOKEN"):
            headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def fetch_json(url: str, *, github_api: bool = False) -> dict:
    return json.loads(fetch(url, github_api=github_api))


def hash_url(url: str) -> tuple[str, str]:
    """Stream-download url and return (b2sum_hex, sha256_hex)."""
    b2 = hashlib.blake2b(digest_size=64)
    s256 = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "zen-custom-updater"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        while chunk := resp.read(1024 * 1024):
            b2.update(chunk)
            s256.update(chunk)
    return b2.hexdigest(), s256.hexdigest()


def parse_ver_tuple(ver: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", ver)
    if not parts:
        raise ValueError(f"cannot parse version: {ver!r}")
    return tuple(int(p) for p in parts)


def get_field(text: str, name: str) -> str:
    m = re.search(rf"^{re.escape(name)}=([^\s#]+)", text, re.MULTILINE)
    if not m:
        raise RuntimeError(f"missing {name}= in PKGBUILD")
    return m.group(1)


def set_field(text: str, name: str, value: str) -> str:
    out, count = re.subn(
        rf"^{re.escape(name)}=[^\s#]+",
        f"{name}={value}",
        text,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise RuntimeError(f"expected 1 {name}= line in PKGBUILD, matched {count}")
    return out


def set_array(text: str, name: str, values: list[str]) -> str:
    pad = " " * (len(name) + 2)
    lines = [f"{name}=('{values[0]}'"]
    lines.extend(f"{pad}'{v}'" for v in values[1:])
    lines[-1] += ")"
    replacement = "\n".join(lines)
    out, count = re.subn(
        rf"^{re.escape(name)}=\([^)]*\)",
        replacement,
        text,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise RuntimeError(f"expected 1 {name}=() array in PKGBUILD, matched {count}")
    return out


def write_output(values: dict[str, str]) -> None:
    if out_path := os.environ.get("GITHUB_OUTPUT"):
        with open(out_path, "a", encoding="utf-8") as fh:
            for k, v in values.items():
                fh.write(f"{k}={v}\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Report updates without writing files")
    args = parser.parse_args()

    pkgbuild_text = PKGBUILD.read_text(encoding="utf-8")
    cur_pkgver = get_field(pkgbuild_text, "pkgver")
    cur_pkgrel = int(get_field(pkgbuild_text, "pkgrel"))
    cur_nvidia = get_field(pkgbuild_text, "_nvidia_ver")

    # 1. Kernel + Zen patch
    zen_tag = fetch_json(ZEN_RELEASE_API, github_api=True)["tag_name"]
    m = re.fullmatch(r"v(\d+\.\d+(?:\.\d+)?)-([a-z]+\d+)", zen_tag)
    if not m:
        raise RuntimeError(f"unexpected zen release tag: {zen_tag!r}")
    kver, zver = m.groups()
    new_pkgver = f"{kver}.{zver}"
    kernel_changed = parse_ver_tuple(new_pkgver) > parse_ver_tuple(cur_pkgver)

    # 2. NVIDIA open modules matched to Arch extra/nvidia-utils
    arch_nvidia = fetch_json(ARCH_NVIDIA_API)["pkgver"]
    nvidia_changed = False
    if parse_ver_tuple(arch_nvidia) > parse_ver_tuple(cur_nvidia):
        try:
            fetch(NVIDIA_TAG_API.format(tag=arch_nvidia), github_api=True)
            nvidia_changed = True
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            print(f"nvidia-utils {arch_nvidia} not tagged yet on GitHub, skipping")

    # 3. Acer battery WMI sources
    acer_updates: dict[str, bytes] = {}
    for name in ACER_FILES:
        remote = fetch(ACER_RAW_URL.format(name=name))
        local = (ACER_DIR / name).read_bytes()
        if hashlib.sha256(remote).hexdigest() != hashlib.sha256(local).hexdigest():
            acer_updates[name] = remote
    acer_changed = bool(acer_updates)

    changes: list[str] = []
    if kernel_changed:
        changes.append(f"kernel {cur_pkgver} -> {new_pkgver}")
    if nvidia_changed:
        changes.append(f"nvidia {cur_nvidia} -> {arch_nvidia}")
    if acer_changed:
        changes.append("acer-wmi-battery " + ",".join(acer_updates))

    if not changes:
        print(f"Up to date (kernel={cur_pkgver}, nvidia={cur_nvidia}, acer=current)")
        write_output({"updated": "false"})
        return 0

    summary = "; ".join(changes)
    print(f"Updates available: {summary}")
    if args.dry_run:
        write_output({"updated": "false", "summary": summary})
        return 0

    new_text = pkgbuild_text
    if kernel_changed:
        major = kver.split(".", 1)[0]
        kurl = f"https://cdn.kernel.org/pub/linux/kernel/v{major}.x/linux-{kver}.tar.xz"
        purl = f"https://github.com/zen-kernel/zen-kernel/releases/download/{zen_tag}/linux-{zen_tag}.patch.zst"
        kb2, ks256 = hash_url(kurl)
        pb2, ps256 = hash_url(purl)
        new_text = set_field(new_text, "pkgver", new_pkgver)
        new_text = set_field(new_text, "pkgrel", "1")
        new_text = set_array(new_text, "b2sums", [kb2, "SKIP", pb2, "SKIP", "SKIP"])
        new_text = set_array(new_text, "sha256sums", [ks256, "SKIP", ps256, "SKIP", "SKIP"])
    else:
        new_text = set_field(new_text, "pkgrel", str(cur_pkgrel + 1))

    if nvidia_changed:
        new_text = set_field(new_text, "_nvidia_ver", arch_nvidia)

    if new_text != pkgbuild_text:
        PKGBUILD.write_text(new_text, encoding="utf-8")

    for name, content in acer_updates.items():
        (ACER_DIR / name).write_bytes(content)

    write_output({"updated": "true", "summary": summary})
    return 0


if __name__ == "__main__":
    sys.exit(main())
