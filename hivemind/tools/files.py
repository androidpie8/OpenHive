"""File & folder tools with friendly Windows paths and non-destructive defaults."""

from __future__ import annotations

import fnmatch
import os
import shutil
import winreg
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from pathlib import Path

import send2trash

from .registry import Tool, ToolRegistry, props_schema

WORKSPACE_DIR = Path.home() / "HiveMind-Workspace"


def _known_folder(value_name: str, fallback_name: str) -> Path:
    """Resolve Windows Known Folder (respects OneDrive redirection) from User Shell Folders."""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            raw, _ = winreg.QueryValueEx(key, value_name)
            p = Path(os.path.expandvars(raw))
            if str(p):
                return p
    except Exception:
        pass
    return Path.home() / fallback_name


_SPECIAL_CACHE: dict[str, Path] = {}


def _cached_folder(key: str, value_name: str, fallback_name: str) -> Path:
    if key not in _SPECIAL_CACHE:
        _SPECIAL_CACHE[key] = _known_folder(value_name, fallback_name)
    return _SPECIAL_CACHE[key]


SPECIAL_DIRS = {
    "desktop": lambda: _cached_folder("desktop", "Desktop", "Desktop"),
    "downloads": lambda: _cached_folder("downloads", "{374DE290-123F-4565-9164-39C4925E467B}", "Downloads"),
    "documents": lambda: _cached_folder("documents", "Personal", "Documents"),
    "pictures": lambda: _cached_folder("pictures", "My Pictures", "Pictures"),
    "music": lambda: _cached_folder("music", "My Music", "Music"),
    "videos": lambda: _cached_folder("videos", "My Video", "Videos"),
    "home": lambda: Path.home(),
    "user": lambda: Path.home(),
    "workspace": lambda: WORKSPACE_DIR,
    "temp": lambda: Path(os.environ.get("TEMP", str(Path.home()))),
    "tmp": lambda: Path(os.environ.get("TEMP", str(Path.home()))),
}


def resolve_path(raw: str, default_to_workspace: bool = True) -> Path:
    s = (raw or "").strip().strip('"').strip("'")
    if not s:
        return Path.home()
    s = os.path.expandvars(s)
    low = s.lower().rstrip("\\/")
    # Handle exact special name or special name + subpath ("Desktop\sub" or "Downloads/foo")
    for key, fn in SPECIAL_DIRS.items():
        if low == key:
            return fn()
        for sep in ("\\", "/"):
            prefix = key + sep
            if low.startswith(prefix):
                rest = s[len(prefix):]
                return fn() / rest
    p = Path(os.path.expanduser(s))
    if not p.is_absolute():
        base = WORKSPACE_DIR if default_to_workspace else Path.home()
        return base / p
    return p


def _fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n} B"


def _read_docx(p: Path) -> str:
    with zipfile.ZipFile(p) as z:
        xml_data = z.read("word/document.xml")
    root = ET.fromstring(xml_data)
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paras = []
    for para in root.iter(ns + "p"):
        texts = [t.text or "" for t in para.iter(ns + "t")]
        line = "".join(texts).strip()
        if line:
            paras.append(line)
    return "\n".join(paras)


def _read_xlsx(p: Path, max_chars: int) -> str:
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    out: list[str] = []
    total = 0
    with zipfile.ZipFile(p) as z:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            sroot = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in sroot.findall(ns + "si"):
                shared.append("".join(t.text or "" for t in si.iter(ns + "t")))
        sheets = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        for sname in sheets[:5]:
            header = f"=== Sheet: {Path(sname).stem} ==="
            out.append(header)
            total += len(header) + 1
            root = ET.fromstring(z.read(sname))
            rows = 0
            for row in root.iter(ns + "row"):
                cells = []
                for c in row.findall(ns + "c"):
                    v = c.find(ns + "v")
                    is_el = c.find(ns + "is")
                    val = ""
                    if c.attrib.get("t") == "s" and v is not None and v.text is not None:
                        idx = int(v.text)
                        val = shared[idx] if 0 <= idx < len(shared) else ""
                    elif v is not None and v.text is not None:
                        val = v.text
                    elif is_el is not None:
                        val = "".join(t.text or "" for t in is_el.iter(ns + "t"))
                    if val:
                        cells.append(val)
                if cells:
                    line = " | ".join(cells)
                    out.append(line)
                    total += len(line) + 1
                    rows += 1
                    if total > max_chars or rows >= 200:
                        out.append("...[sheet truncated]...")
                        return "\n".join(out)
    return "\n".join(out)


def read_text_any(path: Path, max_chars: int = 8000) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = []
        total = 0
        for i, page in enumerate(reader.pages):
            txt = page.extract_text() or ""
            chunk = f"--- Page {i + 1} ---\n{txt}"
            pages.append(chunk)
            total += len(chunk)
            if total > max_chars:
                pages.append(f"...[PDF has {len(reader.pages)} pages; truncated at {max_chars} chars]...")
                break
        return "\n\n".join(pages)
    if ext == ".docx":
        txt = _read_docx(path)
        if len(txt) > max_chars:
            return txt[:max_chars] + f"\n...[truncated, total {len(txt)} chars]..."
        return txt
    if ext == ".xlsx":
        return _read_xlsx(path, max_chars)
    txt = path.read_text(encoding="utf-8", errors="replace")
    if len(txt) > max_chars:
        return txt[:max_chars] + f"\n...[truncated, showing first {max_chars} of {len(txt)} chars]..."
    return txt


def build_files_tools() -> list[Tool]:
    tools = []

    def list_directory(path: str = "workspace", recursive: bool = False, pattern: str = "*", max_items: int = 150) -> str:
        p = resolve_path(path)
        if not p.exists():
            return f"Error: Folder does not exist: {p}"
        if not p.is_dir():
            return f"Error: Not a folder (it is a file): {p}"
        max_items = max(1, min(int(max_items), 500))
        lines = [f"Directory: {p}" + (" (recursive)" if recursive else "")]
        count = 0
        truncated = False
        try:
            if recursive:
                for root, dirs, files in os.walk(p):
                    dirs.sort()
                    files.sort()
                    rel_root = Path(root).relative_to(p)
                    entries = [(Path(root) / d, True) for d in dirs if fnmatch.fnmatch(d, pattern)] + [
                        (Path(root) / f, False) for f in files if fnmatch.fnmatch(f, pattern)
                    ]
                    for full, is_dir in entries:
                        if count >= max_items:
                            truncated = True
                            break
                        rel = (rel_root / full.name).as_posix()
                        if is_dir:
                            lines.append(f"[DIR]  {rel}/")
                        else:
                            try:
                                sz = _fmt_size(full.stat().st_size)
                            except OSError:
                                sz = "?"
                            lines.append(f"[FILE] {rel} ({sz})")
                        count += 1
                    if truncated:
                        break
            else:
                entries = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
                for full in entries:
                    if not fnmatch.fnmatch(full.name, pattern):
                        continue
                    if count >= max_items:
                        truncated = True
                        break
                    if full.is_dir():
                        lines.append(f"[DIR]  {full.name}/")
                    else:
                        try:
                            sz = _fmt_size(full.stat().st_size)
                        except OSError:
                            sz = "?"
                        lines.append(f"[FILE] {full.name} ({sz})")
                    count += 1
        except PermissionError as e:
            return f"Error: Permission denied listing {p}: {e}"

        if count == 0:
            lines.append("(empty or no matches)")
        lines.append(f"Showing {count} items" + (" (limit reached; narrow pattern or raise max_items)" if truncated else ""))
        return "\n".join(lines)

    tools.append(Tool(
        name="list_directory",
        description=(
            "List files and subfolders in a folder. You can use friendly names like 'Downloads', 'Desktop', "
            "'Documents', 'workspace', '~', or full Windows paths like 'C:\\Users\\...'."
        ),
        parameters=props_schema({
            "path": {"type": "string", "description": "Folder path (e.g. 'Downloads', 'Desktop', or full path)"},
            "recursive": {"type": "boolean", "description": "If true, include subfolders' contents", "default": False},
            "pattern": {"type": "string", "description": "Wildcard filter like '*.pdf' or '*'", "default": "*"},
            "max_items": {"type": "integer", "description": "Maximum items to return (default 150)", "default": 150},
        }),
        risk="read", category="files", func=list_directory,
    ))

    def search_files(folder: str = "workspace", pattern: str = "*", name_contains: str = "", recursive: bool = True, max_results: int = 80) -> str:
        base = resolve_path(folder)
        if not base.exists():
            return f"Error: Folder does not exist: {base}"
        max_results = max(1, min(int(max_results), 300))
        results = []
        skip_dirs = {"appdata", "node_modules", ".git", "$recycle.bin", "windows", ".cache"}
        pat_low = pattern.lower()
        sub_low = name_contains.lower()
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d.lower() not in skip_dirs and not d.startswith(".")]
            for f in files:
                fl = f.lower()
                if fnmatch.fnmatch(fl, pat_low) and (not sub_low or sub_low in fl):
                    full = Path(root) / f
                    try:
                        sz = _fmt_size(full.stat().st_size)
                    except OSError:
                        sz = "?"
                    results.append(f"{full} ({sz})")
                    if len(results) >= max_results:
                        break
            if len(results) >= max_results:
                break
        if not results:
            return f"No files matching pattern='{pattern}' name_contains='{name_contains}' under {base}"
        return f"Found {len(results)} file(s) under {base}:\n" + "\n".join(results)

    tools.append(Tool(
        name="search_files",
        description="Search for files by filename wildcard and/or substring under a folder.",
        parameters=props_schema({
            "folder": {"type": "string", "description": "Start folder (e.g. 'Downloads', 'Desktop')"},
            "pattern": {"type": "string", "description": "Wildcard like '*.pdf', '*.xlsx', '*'", "default": "*"},
            "name_contains": {"type": "string", "description": "Optional substring that must appear in filename", "default": ""},
            "recursive": {"type": "boolean", "default": True},
            "max_results": {"type": "integer", "default": 80},
        }, ["pattern"]),
        risk="read", category="files", func=search_files,
    ))

    def read_file(path: str, max_chars: int = 8000) -> str:
        p = resolve_path(path)
        if not p.exists():
            return f"Error: File does not exist: {p}"
        if p.is_dir():
            return f"Error: '{p}' is a folder, not a file. Use list_directory."
        max_chars = max(200, min(int(max_chars), 25000))
        try:
            txt = read_text_any(p, max_chars)
        except Exception as e:
            return f"Error reading file: {e}"
        return f"Contents of {p}:\n{txt}"

    tools.append(Tool(
        name="read_file",
        description="Read text from a file. Supports .txt, .md, code, .csv, .json, .pdf, .docx, and .xlsx.",
        parameters=props_schema({
            "path": {"type": "string", "description": "File path"},
            "max_chars": {"type": "integer", "default": 8000},
        }, ["path"]),
        risk="read", category="files", func=read_file,
    ))

    def write_file(path: str, content: str, overwrite: bool = False) -> str:
        p = resolve_path(path)
        if p.exists() and p.is_dir():
            return f"Error: '{p}' is an existing folder, not a file."
        if p.exists() and not overwrite:
            return (
                f"Refused: file already exists at {p} and overwrite=false. "
                "Choose a different filename or call write_file with overwrite=true (user will be asked to approve)."
            )
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        except Exception as e:
            return f"Error writing file: {e}"
        return f"Successfully wrote {len(content)} characters to {p}"

    tools.append(Tool(
        name="write_file",
        description="Create a new text file (or overwrite an existing one only if overwrite=true). Default folder is 'workspace'.",
        parameters=props_schema({
            "path": {"type": "string", "description": "File path (e.g. 'report.md' or 'Desktop\\notes.txt')"},
            "content": {"type": "string", "description": "Full text content to write"},
            "overwrite": {"type": "boolean", "default": False},
        }, ["path", "content"]),
        risk="write", category="files", func=write_file,
    ))

    def append_file(path: str, content: str) -> str:
        p = resolve_path(path)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(content)
        except Exception as e:
            return f"Error appending to file: {e}"
        return f"Appended {len(content)} characters to {p}"

    tools.append(Tool(
        name="append_file",
        description="Append text to the end of a file (creates it if it does not exist).",
        parameters=props_schema({
            "path": {"type": "string"},
            "content": {"type": "string"},
        }, ["path", "content"]),
        risk="write", category="files", func=append_file,
    ))

    def create_folder(path: str) -> str:
        p = resolve_path(path)
        try:
            p.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            return f"Error creating folder: {e}"
        return f"Folder ready: {p}"

    tools.append(Tool(
        name="create_folder",
        description="Create a folder (and any parent folders needed).",
        parameters=props_schema({"path": {"type": "string", "description": "Folder path"}}, ["path"]),
        risk="write", category="files", func=create_folder,
    ))

    def move_file(src: str, dst: str, overwrite: bool = False) -> str:
        s = resolve_path(src)
        d = resolve_path(dst)
        if not s.exists():
            return f"Error: Source does not exist: {s}"
        if d.exists() and d.is_dir():
            d = d / s.name
        if d.exists():
            if not overwrite:
                return f"Refused: destination already exists: {d}. Set overwrite=true to replace it."
            try:
                if d.is_dir():
                    return f"Refused: cannot overwrite folder destination {d}."
                send2trash.send2trash(str(d))  # old file recoverable from Recycle Bin
            except Exception as e:
                return f"Error moving existing destination to Recycle Bin: {e}"
        try:
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(s), str(d))
        except Exception as e:
            return f"Error moving file/folder: {e}"
        return f"Moved '{s}' -> '{d}'"

    tools.append(Tool(
        name="move_file",
        description="Move or rename a file or folder. If dst is a folder, moves inside it. Never permanently deletes.",
        parameters=props_schema({
            "src": {"type": "string"},
            "dst": {"type": "string"},
            "overwrite": {"type": "boolean", "default": False},
        }, ["src", "dst"]),
        risk="write", category="files", func=move_file,
    ))

    def copy_file(src: str, dst: str, overwrite: bool = False) -> str:
        s = resolve_path(src)
        d = resolve_path(dst)
        if not s.exists():
            return f"Error: Source does not exist: {s}"
        if d.exists() and d.is_dir():
            d = d / s.name
        try:
            d.parent.mkdir(parents=True, exist_ok=True)
            if s.is_dir():
                if d.exists() and not overwrite:
                    return f"Refused: destination folder exists: {d}"
                shutil.copytree(str(s), str(d), dirs_exist_ok=bool(overwrite))
            else:
                if d.exists() and not overwrite:
                    return f"Refused: destination exists: {d}"
                shutil.copy2(str(s), str(d))
        except Exception as e:
            return f"Error copying: {e}"
        return f"Copied '{s}' -> '{d}'"

    tools.append(Tool(
        name="copy_file",
        description="Copy a file or folder to a new location.",
        parameters=props_schema({
            "src": {"type": "string"},
            "dst": {"type": "string"},
            "overwrite": {"type": "boolean", "default": False},
        }, ["src", "dst"]),
        risk="write", category="files", func=copy_file,
    ))

    def delete_to_recycle(path: str) -> str:
        p = resolve_path(path)
        if not p.exists():
            return f"Error: Path does not exist: {p}"
        try:
            send2trash.send2trash(str(p))
        except Exception as e:
            return f"Error moving to Recycle Bin: {e}"
        return f"Moved '{p}' to the Windows Recycle Bin (can be restored from Recycle Bin)."

    tools.append(Tool(
        name="delete_to_recycle",
        description="Safely delete a file or folder by moving it to the Windows Recycle Bin (recoverable).",
        parameters=props_schema({"path": {"type": "string"}}, ["path"]),
        risk="delete", category="files", func=delete_to_recycle,
    ))

    return tools
