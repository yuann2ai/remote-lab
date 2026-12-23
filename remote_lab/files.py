"""File transfer between the agent and this PC, confined to one shared folder.

Every path the API accepts is relative to ROOT (default ~/remote-lab-files). Paths that would leave it
(.., absolute paths, drive letters, junctions/symlinks pointing outside, alternate data streams,
device names like NUL) are refused, so a leaked token cannot read or overwrite arbitrary files.
Responses include "abs_path" so the agent can open the file in an app on this PC.
"""
import mimetypes
import os
import secrets
import shutil
import time
from pathlib import Path

ROOT = Path.home() / "remote-lab-files"
MAX_UPLOAD = 2 * 1024 ** 3  # bytes
CHUNK = 1 << 20

_RESERVED = {"con", "prn", "aux", "nul", "conin$", "conout$",
             *(f"{d}{i}" for d in ("com", "lpt") for i in "0123456789\u00b9\u00b2\u00b3")}


def configure(root: str | None = None, max_upload_mb: int | None = None) -> None:
    global ROOT, MAX_UPLOAD
    if root:
        ROOT = Path(root).expanduser()
    if max_upload_mb is not None:
        MAX_UPLOAD = int(max_upload_mb) * 1024 ** 2
    ROOT.mkdir(parents=True, exist_ok=True)
    ROOT = ROOT.resolve()


def _lexical(rel: str | None) -> Path:
    """Validate an API path and join it to ROOT without following links."""
    rel = (rel or "").replace("\\", "/").strip()
    if rel.startswith("/") or (len(rel) > 1 and rel[1] == ":"):
        raise PermissionError(f"{rel!r}: use a path relative to the shared folder, not an absolute path")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    for p in parts:
        if p == "..":
            raise PermissionError(f"{rel!r}: '..' is not allowed")
        if ":" in p or any(ord(c) < 32 for c in p) or any(c in p for c in '<>"|?*'):
            raise ValueError(f"{rel!r}: invalid character in {p!r}")
        if p.split(".")[0].rstrip(" ").lower() in _RESERVED or p != p.rstrip(" ."):
            raise ValueError(f"{rel!r}: {p!r} is not a usable Windows file name")
    return ROOT.joinpath(*parts)


def _inside(p: Path) -> bool:
    return p == ROOT or ROOT in p.parents


def resolve(rel: str | None) -> Path:
    """Map an API path to a real path inside ROOT (links followed), or raise PermissionError / ValueError."""
    target = _lexical(rel).resolve()
    if not _inside(target):
        raise PermissionError(f"{rel!r} points outside the shared folder")
    return target


def resolve_entry(rel: str | None) -> Path:
    """Like resolve(), but a symlink/junction as the LAST component is returned as the link itself,
    so delete/move act on the link and never on what it points to."""
    lex = _lexical(rel)
    if lex == ROOT:
        return ROOT
    parent = lex.parent.resolve()
    if not _inside(parent):
        raise PermissionError(f"{rel!r} points outside the shared folder")
    return parent / lex.name


def _is_link(p: Path) -> bool:
    """True for symlinks and junctions (Python 3.11 has no Path.is_junction)."""
    try:
        return os.path.normcase(str(p.resolve())) != os.path.normcase(str(p.parent.resolve() / p.name))
    except OSError:
        return False


def _rel(p: Path) -> str:
    return p.relative_to(ROOT).as_posix() if p != ROOT else ""


def _entry(p: Path) -> dict:
    if _is_link(p) and not _inside(p.resolve()):
        # never stat through a link that leaves the shared folder: that would leak outside metadata
        return {"name": p.name, "path": _rel(p), "type": "link_outside", "size": None, "modified": None}
    st = p.stat()
    return {"name": p.name, "path": _rel(p), "type": "dir" if p.is_dir() else "file",
            "size": None if p.is_dir() else st.st_size,
            "modified": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime))}


def listing(rel: str | None) -> dict:
    p = resolve(rel)
    if not p.exists():
        raise FileNotFoundError(f"{_rel(p) or '/'} does not exist")
    base = {"root": str(ROOT), "abs_path": str(p)}
    if p.is_file():
        return {**base, "entry": _entry(p)}
    entries = []
    for c in p.iterdir():
        try:
            entries.append(_entry(c))
        except OSError:
            continue  # vanished or unreadable
    entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
    return {**base, "path": _rel(p), "entries": entries}


def open_read(rel: str) -> tuple:
    """-> (file object, size, mime, filename). Caller closes the file."""
    p = resolve(rel)
    if not p.is_file():
        raise FileNotFoundError(f"{rel!r} is not a file" if p.exists() else f"{rel!r} does not exist")
    mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    return open(p, "rb"), p.stat().st_size, mime, p.name


def write_stream(rel: str, stream, length: int, overwrite: bool = False) -> dict:
    """Copy exactly `length` bytes from stream to rel. Written to a temp file first, so readers never
    see a half-written file and a failed upload leaves no partial file behind."""
    p = resolve(rel)
    if p == ROOT or not p.name:
        raise ValueError("upload needs a file path, e.g. 'docs/report.pdf'")
    if length < 0:
        raise ValueError("upload needs a Content-Length header")
    if length > MAX_UPLOAD:
        raise ValueError(f"file is {length} bytes; the limit is {MAX_UPLOAD} (server --max-upload-mb)")
    if p.is_dir():
        raise FileExistsError(f"{rel!r} is a folder")
    if p.exists() and not overwrite:
        raise FileExistsError(f"{rel!r} already exists; set overwrite to replace it")
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".part-{secrets.token_hex(4)}")
    remaining = length
    try:
        with open(tmp, "wb") as f:
            while remaining:
                chunk = stream.read(min(CHUNK, remaining))
                if not chunk:
                    raise ConnectionError(f"upload ended early: {length - remaining}/{length} bytes received")
                f.write(chunk)
                remaining -= len(chunk)
        os.replace(tmp, p)
    finally:
        if tmp.exists():
            tmp.unlink()
    return {"path": _rel(p), "abs_path": str(p), "size": length}


def mkdir(rel: str) -> dict:
    p = resolve(rel)
    p.mkdir(parents=True, exist_ok=True)
    return {"path": _rel(p), "abs_path": str(p)}


def delete(rel: str) -> dict:
    """Delete a file or an EMPTY folder (no recursive deletes over the API)."""
    p = resolve_entry(rel)
    if p == ROOT:
        raise PermissionError("cannot delete the shared folder itself")
    if not os.path.lexists(p):
        raise FileNotFoundError(f"{rel!r} does not exist")
    if _is_link(p):
        try:  # removes the link only, never its target
            os.unlink(p)
        except OSError:
            os.rmdir(p)  # junctions and directory symlinks
    elif p.is_dir():
        if any(p.iterdir()):
            raise ValueError(f"{rel!r} is not empty; delete its contents first")
        p.rmdir()
    else:
        p.unlink()
    return {"deleted": _rel(p)}


def move(src: str, dst: str, overwrite: bool = False) -> dict:
    s, d = resolve_entry(src), resolve(dst)
    if s == ROOT or d == ROOT:
        raise PermissionError("cannot move the shared folder itself")
    if not os.path.lexists(s):
        raise FileNotFoundError(f"{src!r} does not exist")
    if not _is_link(s) and (d == s.resolve() or s.resolve() in d.parents):
        raise ValueError(f"cannot move {src!r} onto or into itself")
    if d.exists():
        if not overwrite or d.is_dir():
            raise FileExistsError(f"{dst!r} already exists")
    d.parent.mkdir(parents=True, exist_ok=True)
    if d.exists():
        os.replace(s, d)
    else:
        shutil.move(str(s), str(d))
    return {"path": _rel(d), "abs_path": str(d)}


def handle_http(method: str, path: str, query: dict, handler, write_allowed) -> tuple | None:
    """Route /files*. Returns (status, json) or None if it already streamed a response."""
    g = lambda k, d=None: (query.get(k) or [d])[0]  # noqa: E731
    flag = lambda v: str(v).lower() in ("1", "true", "yes")  # noqa: E731
    route = (method, path)
    if route == ("GET", "/files"):
        return 200, {"ok": True, **listing(g("path"))}
    if route == ("GET", "/files/download"):
        f, size, mime, name = open_read(g("path") or "")
        with f:
            handler.send_response(200)
            handler.send_header("Content-Type", mime)
            handler.send_header("Content-Length", str(size))
            handler.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{_quote(name)}")
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            try:
                shutil.copyfileobj(f, handler.wfile, CHUNK)
            except OSError as e:
                # headers are already out, so no error response is possible: just drop the connection
                # (the client sees fewer bytes than Content-Length)
                handler.close_connection = True
                handler.log_message("download of %r aborted: %s", name, e)
        return None
    if method in ("PUT", "POST") and path == "/files/upload":
        length = int(handler.headers.get("Content-Length") or -1)
        body = _Counting(handler.rfile)
        try:
            write_allowed()
            return 200, {"ok": True, **write_stream(g("path") or "", body, length, flag(g("overwrite", "0")))}
        except Exception:
            left = length - body.n
            if 0 < left <= 16 * CHUNK:
                body.read(left)  # drain so the client reads our error instead of a connection reset
            raise
    if method == "POST" and path in ("/files/mkdir", "/files/delete", "/files/move"):
        write_allowed()
        body = handler._body()
        if path == "/files/mkdir":
            return 200, {"ok": True, **mkdir(body.get("path") or "")}
        if path == "/files/delete":
            return 200, {"ok": True, **delete(body.get("path") or "")}
        return 200, {"ok": True, **move(body.get("from") or "", body.get("to") or "", flag(body.get("overwrite")))}
    return 404, {"ok": False, "error": f"no route {method} {path}"}


class _Counting:
    def __init__(self, f):
        self.f, self.n = f, 0

    def read(self, k: int) -> bytes:
        b = self.f.read(k)
        self.n += len(b)
        return b


def _quote(name: str) -> str:
    from urllib.parse import quote
    return quote(name, safe="")
