#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = ["ytmusicapi>=1.12"]
# ///
"""Create browser.json for ytmusicapi from a curl command (Copy as cURL).

Run:
    pbpaste | uv run yt_auth_from_curl.py
    uv run yt_auth_from_curl.py /tmp/yt.curl
"""

import argparse
import json
import re
import sys
from pathlib import Path

from ytmusicapi import YTMusic

HEADER_RE = re.compile(r"""(?:-H|--header)\s+\$?(?:'([^']*)'|"([^"]*)")""", re.S)
COOKIE_RE = re.compile(r"""(?:-b|--cookie)\s+\$?(?:'([^']*)'|"([^"]*)")""", re.S)

SKIP = {"host", "content-length", "accept-encoding", "connection"}


def parse_headers(text: str) -> dict[str, str]:
    """Extract headers from a curl command or from raw "Header: value" lines."""
    pairs: list[str] = [a or b for a, b in HEADER_RE.findall(text)]
    if not pairs:  # raw headers were pasted instead of curl
        pairs = [line for line in text.splitlines() if ": " in line]

    found: dict[str, str] = {}
    for pair in pairs:
        if ": " not in pair:
            continue
        name, value = pair.split(": ", 1)
        name = name.strip().lower().lstrip(":")
        if name and name not in SKIP and not name.startswith(":") and not name.startswith("sec-"):
            found[name] = value.strip()

    cookie = COOKIE_RE.search(text)
    if cookie and "cookie" not in found:
        found["cookie"] = (cookie.group(1) or cookie.group(2)).strip()

    missing = {"authorization", "cookie"} - found.keys()
    if missing:
        sys.exit(
            "Missing from the input: " + ", ".join(sorted(missing)) + ".\n"
            "Copy a POST /browse request: DevTools → Network → right click → "
            "Copy → Copy as cURL."
        )
    if not found["authorization"].startswith("SAPISIDHASH"):
        sys.exit("Authorization does not look like a browser token (SAPISIDHASH). Sign in to music.youtube.com.")

    return {
        "Accept": "*/*",
        "Authorization": found["authorization"],
        "Content-Type": "application/json",
        "X-Goog-AuthUser": found.get("x-goog-authuser", "0"),
        "x-origin": "https://music.youtube.com",
        "Cookie": found["cookie"],
    }


def write_auth(headers: dict[str, str], out: Path) -> None:
    out.write_text(json.dumps(headers, ensure_ascii=False, indent=2) + "\n")
    out.chmod(0o600)
    print(f"Wrote {out}")


def self_test() -> None:
    sample = r"""curl 'https://music.youtube.com/youtubei/v1/browse?prettyPrint=false' \
  -X POST -H 'accept: */*' \
  -H 'authorization: SAPISIDHASH 123_abc' \
  -H 'cookie: SID=1; HSID=2' \
  -H 'x-goog-authuser: 0' \
  --data-raw '{}'"""
    h = parse_headers(sample)
    assert h["Authorization"] == "SAPISIDHASH 123_abc"
    assert h["Cookie"] == "SID=1; HSID=2"
    assert h["X-Goog-AuthUser"] == "0"
    h2 = parse_headers("accept: */*\nauthorization: SAPISIDHASH 9\ncookie: A=B")
    assert h2["X-Goog-AuthUser"] == "0"
    print("self-test ok")


def main() -> None:
    parser = argparse.ArgumentParser(description="browser.json for ytmusicapi from Copy as cURL")
    parser.add_argument("source", nargs="?", help="file containing the curl command; reads stdin if omitted")
    parser.add_argument("--out", default=str(Path(__file__).with_name("browser.json")))
    parser.add_argument("--no-verify", action="store_true", help="skip the YouTube sign-in check")
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return

    text = Path(args.source).read_text() if args.source else sys.stdin.read()
    if not text.strip():
        sys.exit("Empty input. Copy the curl command and run: pbpaste | uv run yt_auth_from_curl.py")

    out = Path(args.out)
    write_auth(parse_headers(text), out)

    if not args.no_verify:
        try:
            info = YTMusic(str(out)).get_account_info()
        except Exception as e:
            sys.exit(f"File written, but sign-in check failed: {e}\nMake sure you are signed in to music.youtube.com and retry.")
        print(f"Sign-in works: {info.get('accountName')} {info.get('channelHandle') or ''}".rstrip())


if __name__ == "__main__":
    main()
