"""Validate the Windows x64 and macOS ARM64 release before making it public."""

import base64
import hashlib
import http.client
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

REPO = "OverDlive/AutoTrading_Local-releases"


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True)


def api(path):
    return json.loads(gh("api", f"repos/{REPO}/{path}"))


def version(tag):
    if not re.fullmatch(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", tag):
        raise ValueError("Expected a stable vX.Y.Z tag")
    return tuple(map(int, tag[1:].split(".")))


def binaries(tag):
    version(tag)
    return [
        f"EUKK-Trading-{tag[1:]}-{suffix}"
        for suffix in (
            "windows-x64.zip",
            "macos-arm64.tar.gz",
            "windows-x64-setup.exe",
            "macos-arm64-setup.pkg",
        )
    ]


def validate(tag, files):
    expected = {n for b in binaries(tag) for n in (b, b + ".sha256")}
    if set(files) != expected:
        raise ValueError("Exactly two installers, two archives and four checksums are required")
    for name, meta in files.items():
        limit = 1024 if name.endswith(".sha256") else 2 * 1024**3
        if not 0 < meta["size"] <= limit or not re.fullmatch(
            r"sha256:[a-f0-9]{64}", meta["digest"]
        ):
            raise ValueError("Invalid asset metadata")


def check(root, tag, files):
    validate(tag, files)
    if {p.name for p in root.iterdir()} != set(files):
        raise ValueError("Unexpected release file set")
    for name, meta in files.items():
        path = root / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size != meta["size"]:
            raise ValueError("Unexpected release file")
        with path.open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        if meta["digest"] != "sha256:" + digest:
            raise ValueError("GitHub asset integrity mismatch")
        if name in binaries(tag) and (root / (name + ".sha256")).read_text().split() != [
            digest,
            name,
        ]:
            raise ValueError("Archive checksum mismatch")


def handoff(ref):
    if not re.fullmatch(r"eukk-handoff-v\d+\.\d+\.\d+-[0-9a-f]{16}", ref):
        raise ValueError("Unexpected transfer ref")
    obj = api("git/ref/tags/" + ref)["object"]
    if obj["type"] != "tag":
        raise ValueError("Annotated tag required")
    info = api("git/tags/" + obj["sha"])
    if (
        info["tag"] != ref
        or info["object"]["sha"]
        != subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    ):
        raise ValueError("Unexpected mirror commit")
    data = base64.b64decode(info["message"].strip(), validate=True)
    box = AESGCM(base64.b64decode(os.environ["RELEASE_HANDOFF_KEY"], validate=True))
    value = json.loads(box.decrypt(data[:12], data[12:], ref.encode()))
    if not ref.startswith("eukk-handoff-" + value["tag"] + "-") or time.time() > value["expires"]:
        raise ValueError("Expired or mismatched transfer")
    if type(value["verify_only"]) is not bool:
        raise ValueError("Invalid request")
    validate(value["tag"], value["files"])
    return value


def fetch(path, meta):
    # Do not follow redirects or log temporary private download links.
    try:
        url = urlsplit(meta["url"])
        host = "release-assets.githubusercontent.com"
        if url.scheme != "https" or url.netloc != host:
            raise ValueError("Invalid host")
        conn = http.client.HTTPSConnection(host, timeout=90)
        try:
            conn.request("GET", url.path + "?" + url.query)
            response = conn.getresponse()
            if response.status != 200 or int(response.getheader("Content-Length")) != meta["size"]:
                raise ValueError("Invalid response")
            with path.open("xb") as f:
                while block := response.read(1024**2):
                    f.write(block)
        finally:
            conn.close()
    except Exception:
        raise RuntimeError("Asset transfer failed. Request a fresh handoff.") from None


def publish(root, tag, transfer):
    if transfer:
        files = transfer["files"]
        for name, meta in files.items():
            fetch(root / name, meta)
        check(root, tag, files)
        if transfer["verify_only"]:
            print("Verified eight assets without creating or modifying a release", tag)
            return
    if version(tag) <= version(api("releases/latest")["tag_name"]):
        raise ValueError("Cannot replace or downgrade a published release")
    existing = next((r for r in api("releases?per_page=100") if r["tag_name"] == tag), None)
    if existing and (not existing["draft"] or existing["prerelease"]):
        raise ValueError("Existing release is not a stable draft")
    if transfer:
        if existing and any(a["name"] not in files for a in existing["assets"]):
            raise ValueError("Unexpected draft assets")
        if not existing:
            gh(
                "release",
                "create",
                tag,
                "--repo",
                REPO,
                "--draft",
                "--target",
                "main",
                "--title",
                f"EUKK Trading {tag}",
                "--notes",
                "Windows x64 and Apple Silicon installers, update archives and SHA-256 checksums.",
            )
        gh(
            "release",
            "upload",
            tag,
            "--repo",
            REPO,
            *(str(root / n) for n in sorted(files)),
            "--clobber",
        )
    elif not existing:
        raise ValueError("Manual publishing requires an existing draft")
    release = json.loads(
        gh("release", "view", tag, "--repo", REPO, "--json", "tagName,isDraft,isPrerelease,assets")
    )
    if (
        release["tagName"] != tag
        or not release["isDraft"]
        or release["isPrerelease"]
        or len(release["assets"]) != 8
    ):
        raise ValueError("Expected a complete stable draft")
    assets = {a["name"]: a for a in release["assets"]}
    validate(tag, assets)
    if not transfer:
        gh("release", "download", tag, "--repo", REPO, "--dir", str(root))
    check(root, tag, assets)
    gh("release", "edit", tag, "--repo", REPO, "--draft=false", "--latest")
    print("Published", tag)


def main():
    if os.environ["GITHUB_REPOSITORY"] != REPO:
        raise ValueError("Wrong repository")
    ref = os.environ["GITHUB_REF_NAME"]
    transfer = handoff(ref) if os.environ["GITHUB_EVENT_NAME"] == "push" else None
    tag = transfer["tag"] if transfer else os.environ["RELEASE_TAG"]
    version(tag)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            publish(Path(tmp), tag, transfer)
    finally:
        if transfer:
            gh("api", "--method", "DELETE", f"repos/{REPO}/git/refs/tags/{ref}")


if __name__ == "__main__":
    main()
