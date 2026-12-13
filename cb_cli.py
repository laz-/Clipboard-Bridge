#!/usr/bin/env python3
"""cb-cli: send and receive Clipboard Bridge items from a terminal.

A thin command-line front end over the project's own transport code
(clipboard_linux_transport.Connection), so it needs the repository files next to it
and nothing but the Python standard library: no Tkinter, display or clipboard utility,
so it runs on headless machines. Pipe text in and out for clipboard use.

Configuration is read from the environment so credentials never appear in the
process list or shell history:

  CB_URL            Base address of the server, e.g. http://192.168.1.20:5088 (required;
                    --url overrides it)
  CB_TOKEN          Shared-space API token (sent as X-Auth-Token), or
  CB_TOKEN_FILE     a file holding the token (plain, or a CLIPBOARD_TOKEN=/API_TOKEN= line)
  CB_USER           Account name (selects an isolated account instead of the shared space)
  CB_PASSWORD       Account password, or
  CB_PASSWORD_FILE  a file holding the password

With none of the credential variables set, the shared space is used without
authentication (valid only if the server has no token configured).
"""

# The shared transport module is not type-annotated; calls into it are intentional.
# mypy: disallow-untyped-calls=False

from __future__ import annotations

import argparse
import ipaddress
import json
import mimetypes
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlsplit

from clipboard_linux_transport import Connection

__version__ = "0.1.1"

TOKEN_KEYS = ("CLIPBOARD_TOKEN", "API_TOKEN")


def die(msg: str, code: int = 1) -> NoReturn:
    print(f"cb-cli: {msg}", file=sys.stderr)
    raise SystemExit(code)


def decode_secret_file(raw: bytes) -> str:
    """Decode UTF-8 (with or without BOM) or the UTF-16 that Windows PowerShell's `>` writes."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        die("secret file is not valid UTF-8 or UTF-16 text")


def read_secret(file_path: str, keys: Sequence[str]) -> str:
    """Return the first line of a secret file, or the value of a KEY=value line."""
    try:
        raw = Path(file_path).expanduser().read_bytes()
    except OSError as exc:
        die(f"cannot read {file_path}: {exc.strerror}")
    lines = decode_secret_file(raw).splitlines()
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip() in keys and value.strip():
            return value.strip().strip("'\"")
    first = lines[0].strip() if lines else ""
    if not first or "=" in first and first.partition("=")[0].strip().isupper():
        die(f"no secret found in {file_path}")
    return first


def env_secret(var: str, keys: Sequence[str]) -> str:
    value = os.environ.get(var, "")
    if value:
        return value
    file_path = os.environ.get(var + "_FILE", "")
    return read_secret(file_path, keys) if file_path else ""


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Client:
    """Environment configuration around the shared Connection; errors exit with a message."""

    def __init__(self, url: str | None) -> None:
        base = (url or os.environ.get("CB_URL", "")).strip().rstrip("/")
        if not base:
            die("no server address: set CB_URL or pass --url (for example http://HOST_IP:5088)")
        parts = urlsplit(base)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            die("server address must start with http:// or https://")
        auth: dict[str, str] = {}
        user = os.environ.get("CB_USER", "")
        if user:
            auth = {"X-Clipboard-User": user, "X-Clipboard-Password": env_secret("CB_PASSWORD", ())}
        else:
            token = env_secret("CB_TOKEN", TOKEN_KEYS)
            if token:
                auth = {"X-Auth-Token": token}
        if auth and parts.scheme == "http" and not is_loopback(parts.hostname):
            print("cb-cli: warning: credentials are sent unencrypted over http; "
                  "use https or a trusted network", file=sys.stderr)
        try:
            self.conn = Connection(base, auth)
        except ValueError as exc:
            die(str(exc))

    def call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Run a Connection method, turning its RuntimeError into a CLI error."""
        try:
            return getattr(self.conn, name)(*args, **kwargs)
        except RuntimeError as exc:
            cause = exc.__cause__
            if isinstance(cause, HTTPError) and cause.code in (401, 403):
                die(f"HTTP {cause.code}: access denied (check CB_TOKEN or the account credentials)")
            die(str(exc))
        except OSError as exc:
            die(f"cannot read or send: {exc.strerror or exc}")


def looks_like_text(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return b"\x00" not in data


def guess_mime(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def cmd_push(c: Client, args: argparse.Namespace) -> None:
    if args.text is not None:
        print(f"sent text {c.call('send_text', args.text.encode())}", file=sys.stderr)
        return
    if args.files:
        paths = [Path(f) for f in args.files]
        for p in paths:
            if not p.is_file():
                die(f"not a file: {p}")
        c.call("send_files", paths)
        print(f"sent {len(paths)} file{'s' if len(paths) > 1 else ''}", file=sys.stderr)
        return
    if sys.stdin.isatty():
        die("nothing to send: give -t TEXT, FILE..., or pipe data on stdin")
    data = sys.stdin.buffer.read()
    if not data:
        die("stdin was empty")
    if args.name or not looks_like_text(data):
        name = args.name or "stdin.bin"
        raw, _ = c.call("request", "POST", "/clipboard", data,
                        {"Content-Type": guess_mime(name), "X-Clipboard-Filename": quote(name, safe="")})
        info: dict[str, Any] = json.loads(raw)
        print(f"sent {info.get('type', 'file')} {info.get('id', '')}", file=sys.stderr)
    else:
        print(f"sent text {c.call('send_text', data)}", file=sys.stderr)


WINDOWS_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.IGNORECASE)


def is_windows() -> bool:
    return sys.platform == "win32"


def windows_safe_name(name: str) -> str:
    """Make a received file name valid on Windows (invalid characters, trailing dots, device names)."""
    name = WINDOWS_INVALID.sub("_", name).rstrip(" .")
    if not name:
        return "file"
    return "_" + name if WINDOWS_RESERVED.match(name) else name


def safe_name(header: str, fallback: str) -> str:
    # Split by hand: on Windows Path("a:b").name would treat "a:" as a drive and drop it.
    name = unquote(header).replace("\\", "/").rsplit("/", 1)[-1]
    if is_windows():
        name = windows_safe_name(name)
    return name if name not in ("", ".", "..") else fallback


def cmd_pull(c: Client, args: argparse.Namespace) -> None:
    data, h = c.call("item", args.id)
    kind = h.get("x-clipboard-type", "")
    if not data and not kind:
        die("clipboard is empty", 2)
    if kind == "text" or (not kind and looks_like_text(data)):
        if args.out and args.out != "-":
            Path(args.out).write_bytes(data)
        else:
            sys.stdout.buffer.write(data)
            if sys.stdout.isatty() and not data.endswith(b"\n"):
                sys.stdout.write("\n")
        return
    fname = safe_name(h.get("x-clipboard-filename", ""), f"clipboard-{h.get('x-clipboard-id', 'item')}")
    if args.out == "-" or (args.out is None and not sys.stdout.isatty()):
        sys.stdout.buffer.write(data)
        return
    dest = Path(args.out) if args.out else Path(fname)
    if dest.is_dir():
        dest = dest / fname
    if dest.exists() and not args.force:
        die(f"{dest} exists (use -f to overwrite)")
    dest.write_bytes(data)
    print(f"saved {kind or 'file'} -> {dest} ({len(data)} bytes)", file=sys.stderr)


PREVIEW_WIDTH = 60
TRUNCATION_MARK = "..."  # ASCII: legacy Windows consoles cannot show an ellipsis character


def list_label(item: dict[str, Any]) -> str:
    """Name or one-line preview for `ls`; a cut preview ends with TRUNCATION_MARK (total width kept)."""
    name = item.get("filename")
    if name:
        return str(name)
    text = (item.get("preview") or "").replace("\n", " ")
    if len(text) <= PREVIEW_WIDTH:
        return text
    return text[: PREVIEW_WIDTH - len(TRUNCATION_MARK)] + TRUNCATION_MARK


def cmd_ls(c: Client, args: argparse.Namespace) -> None:
    page: dict[str, Any] = c.call("history", args.n)
    if args.json:
        print(json.dumps(page, indent=2))
        return
    items = page.get("items", [])
    if not items:
        print("(empty)", file=sys.stderr)
        return
    print(f"{'ID':<12}  {'TIME':<19}  {'TYPE':<6} {'SIZE':>8}  NAME/PREVIEW")
    for it in items:
        print(f"{it['id']:<12}  {str(it.get('timestamp', ''))[:19]:<19}  "
              f"{it['type']:<6} {it.get('size') or '':>8}  {list_label(it)}")


def cmd_rm(c: Client, args: argparse.Namespace) -> None:
    if args.all:
        c.call("request", "DELETE", "/clipboard/history")
        print("history cleared", file=sys.stderr)
    elif args.id:
        c.call("request", "DELETE", f"/clipboard/item/{quote(args.id, safe='')}")
        print(f"deleted {args.id}", file=sys.stderr)
    else:
        die("give an ID or --all")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cb-cli",
        description="Send and receive Clipboard Bridge items (see the module docstring "
                    "or README for the CB_* environment variables).",
    )
    p.add_argument("--version", action="version", version=f"cb-cli {__version__}")
    p.add_argument("--url", help="server base address (default: $CB_URL)")
    sub = p.add_subparsers(dest="cmd", required=True)

    push = sub.add_parser("push", aliases=["send", "put"], help="send text (-t / stdin) or file(s)")
    push.add_argument("-t", "--text", help="literal text to send")
    push.add_argument("-n", "--name", help="filename when piping file data on stdin")
    push.add_argument("files", nargs="*", help="one file, or several (sent as one bundle)")
    push.set_defaults(fn=cmd_push)

    pull = sub.add_parser("pull", aliases=["receive", "get"],
                          help="fetch the latest item (or ID); text goes to stdout")
    pull.add_argument("id", nargs="?", help="history ID (default: latest)")
    pull.add_argument("-o", "--out", help="write to PATH or directory ('-' = stdout)")
    pull.add_argument("-f", "--force", action="store_true", help="overwrite an existing file")
    pull.set_defaults(fn=cmd_pull)

    ls = sub.add_parser("ls", aliases=["list"], help="list history (newest first)")
    ls.add_argument("-n", type=int, default=20, help="maximum items (default 20)")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(fn=cmd_ls)

    rm = sub.add_parser("rm", help="delete an item, or --all")
    rm.add_argument("id", nargs="?")
    rm.add_argument("--all", action="store_true")
    rm.set_defaults(fn=cmd_rm)
    return p


def make_output_safe() -> None:
    """Never fail on a clip preview the console encoding cannot represent."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass


def main(argv: Sequence[str] | None = None) -> None:
    make_output_safe()
    args = build_parser().parse_args(argv)
    args.fn(Client(args.url), args)


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        sys.exit(0)
