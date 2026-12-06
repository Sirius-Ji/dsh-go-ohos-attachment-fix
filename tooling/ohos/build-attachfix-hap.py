#!/usr/bin/env python3
"""Apply the OpenHarmony attachment patches to an official dsh-go HAP.

Input : the official unsigned HAP (resources/rawfile/dsh-runtime/runtime.zip)
Output: a HAP with the same contents plus the two patches applied to
        runtime.zip's node_modules/@deepseek-ai/dsh-attachment-local/lib/index.js

What it touches, and why:
  * the JS file itself, through the patches in runtime/patches/
  * runtime.zip's manifest.json - every file has a sha256 + size there, and the
    app decides whether to re-extract a runtime by comparing manifests. Patch a
    file without updating its manifest entry and the app happily keeps running
    the old extracted tree.
  * runtimeVersion in manifest.json - same reason: the app keys "already
    installed" on it, so a rebuilt runtime needs a new identity.

Signing is deliberately out of scope: sign the output with your own certificate
and profile (a release profile cannot be sideloaded - use a debug profile with
your device UDID registered).

Usage:
    python3 tooling/ohos/build-attachfix-hap.py \
        --source-hap dsh-go-1.7.0-ohos-unsigned.hap \
        --out dsh-go-1.7.0-ohos-attachfix.hap
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path

RUNTIME_ENTRY = "resources/rawfile/dsh-runtime/runtime.zip"
TARGET = "files/node_modules/@deepseek-ai/dsh-attachment-local/lib/index.js"
DEFAULT_PATCH_DIR = Path(__file__).resolve().parents[2] / "runtime" / "patches-ohos-attachment"
DEFAULT_PATCH_NAMES = ("ohos-attachment-boundary.diff", "ohos-image-codec-fallback.diff")
DEFAULT_RUNTIME_VERSION_PREFIX = "ohos-"


def apply_unified_diff(source: str, diff: str, name: str) -> str:
    """Apply a unified diff, verifying every context and removed line.

    A silent context mismatch is the worst failure mode here (the result would
    be a runtime that looks patched but is not), so any mismatch aborts.
    """
    src = source.splitlines(keepends=True)
    out: list[str] = []
    cursor = 0
    lines = diff.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith(("--- ", "+++ ")) or not line.startswith("@@"):
            i += 1
            continue
        spec = line.strip().split(" ")[1][1:]
        start = int(spec.split(",")[0])
        target = start - 1
        out.extend(src[cursor:target])
        cursor = target
        i += 1
        while i < len(lines) and not lines[i].startswith("@@"):
            hline = lines[i]
            if hline.startswith("\\"):
                i += 1
                continue
            tag, body = hline[:1], hline[1:]
            if tag == "-":
                if src[cursor] != body:
                    raise SystemExit("%s: context mismatch at line %d" % (name, cursor + 1))
                cursor += 1
            elif tag == "+":
                out.append(body)
            elif tag == " ":
                if src[cursor] != body:
                    raise SystemExit("%s: context mismatch at line %d" % (name, cursor + 1))
                out.append(body)
                cursor += 1
            elif hline.strip():
                raise SystemExit("%s: unexpected diff line %r" % (name, hline))
            i += 1
    out.extend(src[cursor:])
    return "".join(out)


def rebuild(entries: list[tuple[zipfile.ZipInfo, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zout:
        for info, data in entries:
            zi = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            zi.compress_type = info.compress_type
            zi.external_attr = info.external_attr
            zi.internal_attr = info.internal_attr
            zi.create_system = info.create_system
            zout.writestr(zi, data)
    return buf.getvalue()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-hap", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--patches", nargs="*", type=Path, default=None,
                                        help="diff files, default: runtime/patches-ohos-attachment/*.diff")
    args = ap.parse_args()

    patches = args.patches if args.patches else [DEFAULT_PATCH_DIR / n for n in DEFAULT_PATCH_NAMES]
    missing = [str(p) for p in patches if not p.is_file()]
    if missing:
        raise SystemExit("missing patch file(s): " + ", ".join(missing))

    with zipfile.ZipFile(args.source_hap) as base:
        base_names = [i.filename for i in base.infolist()]
        runtime_bytes = base.read(RUNTIME_ENTRY)
        bundle = json.loads(base.read("module.json").decode("utf-8"))["app"]["bundleName"]

    with zipfile.ZipFile(io.BytesIO(runtime_bytes)) as rzip:
        entries = [(i, rzip.read(i.filename)) for i in rzip.infolist()]
    names = [i.filename for i, _ in entries]
    if TARGET not in names:
        raise SystemExit("attachment module not found in runtime.zip: " + TARGET)
    idx = names.index(TARGET)

    js = entries[idx][1].decode("utf-8")
    before = len(js.encode("utf-8"))
    for patch in patches:
        js = apply_unified_diff(js, patch.read_text(encoding="utf-8"), patch.name)
        print("applied %-40s -> %d bytes" % (patch.name, len(js.encode("utf-8"))))
    data = js.encode("utf-8")
    entries[idx] = (entries[idx][0], data)

    midx = names.index("manifest.json")
    manifest = json.loads(entries[midx][1].decode("utf-8"))
    rel = TARGET[len("files/"):]
    hits = [f for f in manifest["files"] if f.get("path") == rel]
    if len(hits) != 1:
        raise SystemExit("manifest entry missing for " + rel)
    hits[0]["sha256"] = hashlib.sha256(data).hexdigest()
    hits[0]["size"] = len(data)
    seed = hashlib.sha256(json.dumps(manifest["files"], sort_keys=True).encode()).hexdigest()
    old_version = manifest.get("runtimeVersion")
    manifest["runtimeVersion"] = DEFAULT_RUNTIME_VERSION_PREFIX + seed[:24]
    entries[midx] = (entries[midx][0],
                     json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    # every manifest entry must match the real bytes before anything is written
    rebuilt = {i.filename: d for i, d in entries}
    for f in manifest["files"]:
        blob = rebuilt.get("files/" + f["path"])
        if blob is None or len(blob) != f["size"] or hashlib.sha256(blob).hexdigest() != f["sha256"]:
            raise SystemExit("manifest mismatch: " + f["path"])

    new_runtime = rebuild(entries)
    hap_entries = []
    with zipfile.ZipFile(args.source_hap) as base:
        for i in base.infolist():
            hap_entries.append((i, new_runtime if i.filename == RUNTIME_ENTRY else base.read(i.filename)))
    hap = rebuild(hap_entries)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(hap)

    with zipfile.ZipFile(args.out) as z:
        if z.testzip() is not None:
            raise SystemExit("output hap is corrupt")
        if [i.filename for i in z.infolist()] != base_names:
            raise SystemExit("entry list changed while rebuilding")
        if json.loads(z.read("module.json").decode("utf-8"))["app"]["bundleName"] != bundle:
            raise SystemExit("bundle name changed unexpectedly")
        import zlib
        for name in ("ets/modules.abc", "ets/widgets.abc"):
            d = z.read(name)
            if int.from_bytes(d[8:12], "little") != (zlib.adler32(d[12:]) & 0xFFFFFFFF):
                raise SystemExit("abc checksum broken: " + name)

    print(json.dumps({
        "source": str(args.source_hap),
        "output": str(args.out),
        "bundle": bundle,
        "module": {"before": before, "after": len(data)},
        "runtimeVersion": {"before": old_version, "after": manifest["runtimeVersion"]},
        "hap_bytes": len(hap),
        "hap_sha256": hashlib.sha256(hap).hexdigest(),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
