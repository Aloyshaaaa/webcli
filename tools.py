#!/usr/bin/env python3
"""Helper CLI for webcli's File Browser and PDF Compiler features.

Designed to be invoked over webcli's existing shell session API (zero server
restart required) or imported directly by tests/handlers.

Request protocol:
    python3 -I tools.py <base64-utf8-json>

Output protocol:
    Optional live streaming log lines on stdout, followed by a framed result:
        __WEBCLI_RES__<base64-utf8-json>__END__
"""
import base64
import glob
import html
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import browser_desktop  # noqa: E402
import gpfs_monitor  # noqa: E402
import persona_diag  # noqa: E402

ROOT = os.path.realpath(os.environ.get("WEBCLI_ROOT") or os.path.expanduser("~"))
HOME = os.path.realpath(os.environ.get("WEBCLI_HOME") or os.path.expanduser("~"))
UPLOAD_ROOT = os.path.realpath(os.environ.get("WEBCLI_UPLOAD_DIR") or os.path.join(HERE, "uploads"))
CHROMIUM_LIBS = os.environ.get("WEBCLI_CHROMIUM_LIBS") or ""
TECTONIC_CACHE_HOME = os.environ.get("WEBCLI_CACHE_DIR") or os.environ.get("XDG_CACHE_HOME") or ""
TMP_DIR = os.environ.get("WEBCLI_TMP_DIR") or os.environ.get("TMPDIR") or ""

RES_START = "__WEBCLI_RES__"
RES_END = "__END__"

SKIP_DIRS = {
    "node_modules", "__pycache__", "pw-browsers", "chrome-linux64",
    "chrome-deps", "vendor", "venv",
}
TEX_EXTS = {".tex", ".ltx"}
MD_EXTS = {".md", ".markdown"}
HTML_EXTS = {".html", ".htm"}
COMPILABLE_EXTS = TEX_EXTS | MD_EXTS | HTML_EXTS

CHROME_NOISE_RE = re.compile(
    r"(Failed to connect to the bus|Could not parse server address|"
    r"NameOwnerChanged|Failed to adjust OOM score|Floss manager service|"
    r"Failed to call method: org\.freedesktop\.DBus)"
)

MD_CSS = """
@page { size: A4; margin: 18mm 16mm; }
* { box-sizing: border-box; }
body {
  font-family: "Noto Sans CJK SC", "Noto Sans SC", "PingFang SC", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  font-size: 10.5pt;
  line-height: 1.65;
  color: #1f2328;
  margin: 0;
  word-wrap: break-word;
}
h1, h2, h3, h4, h5, h6 {
  margin: 1.3em 0 0.55em;
  line-height: 1.3;
  font-weight: 600;
  page-break-after: avoid;
}
h1 { font-size: 1.85em; border-bottom: 1px solid #d8dee4; padding-bottom: 0.25em; margin-top: 0; }
h2 { font-size: 1.4em; border-bottom: 1px solid #eaeef2; padding-bottom: 0.2em; }
h3 { font-size: 1.15em; }
p, ul, ol, blockquote, table, pre { margin: 0.7em 0; }
ul, ol { padding-left: 1.6em; }
li + li { margin-top: 0.2em; }
blockquote {
  margin-left: 0;
  padding: 0.2em 1em;
  color: #57606a;
  border-left: 3px solid #d0d7de;
}
code {
  font-family: "Noto Sans Mono CJK SC", "JetBrains Mono", Menlo, Consolas, monospace;
  font-size: 0.9em;
  background: #f6f8fa;
  padding: 0.12em 0.35em;
  border-radius: 4px;
}
pre {
  background: #f6f8fa;
  border: 1px solid #e1e4e8;
  border-radius: 6px;
  padding: 10px 12px;
  overflow-x: hidden;
  white-space: pre-wrap;
  word-break: break-word;
  page-break-inside: avoid;
}
pre code { background: none; padding: 0; font-size: 0.85em; }
table {
  border-collapse: collapse;
  width: 100%;
  font-size: 0.92em;
  page-break-inside: auto;
}
tr { page-break-inside: avoid; }
th, td {
  border: 1px solid #d0d7de;
  padding: 6px 10px;
  text-align: left;
  vertical-align: top;
}
th { background: #f6f8fa; font-weight: 600; }
img { max-width: 100%; height: auto; page-break-inside: avoid; }
hr { border: 0; border-top: 1px solid #d8dee4; margin: 1.4em 0; }
a { color: #0969da; text-decoration: none; }
"""


class ToolError(Exception):
    pass


def _under_root(path):
    return path == ROOT or path.startswith(ROOT + "/")


def _is_hidden(path):
    rel = path[len(ROOT):] if path.startswith(ROOT) else path
    return any(part.startswith(".") for part in rel.split("/") if part)


def resolve_path(raw, cwd=None, *, must_exist=True):
    """Resolve raw path safely under ROOT, rejecting hidden segments."""
    text = (raw or "").strip()
    if not text:
        cand = cwd or ROOT
    elif text == "~":
        cand = ROOT
    elif text.startswith("~/"):
        cand = os.path.join(ROOT, text[2:])
    elif os.path.isabs(text):
        cand = text
    else:
        base = cwd or ROOT
        cand = os.path.join(base, text)
    real = os.path.realpath(cand)
    if not _under_root(real):
        raise ToolError(f"路径必须在工作目录 {ROOT} 内")
    if _is_hidden(real):
        raise ToolError("不允许访问隐藏目录或隐藏文件")
    if must_exist and not os.path.exists(real):
        raise ToolError(f"路径不存在：{text}")
    return real


def _entry_dict(path, name=None, st=None):
    if st is None:
        st = os.stat(path)
    is_dir = os.path.isdir(path)
    fname = name or os.path.basename(path)
    ext = "" if is_dir else os.path.splitext(fname)[1].lower()
    return {
        "name": fname,
        "path": path,
        "is_dir": is_dir,
        "size": 0 if is_dir else st.st_size,
        "mtime": st.st_mtime,
        "ext": ext,
    }


def _parent_of(directory):
    if directory == ROOT:
        return None
    p = os.path.dirname(directory)
    return p if _under_root(p) and not _is_hidden(p) else None


def find_tectonic():
    for cand in (
        os.environ.get("WEBCLI_TECTONIC_BIN"),
        shutil.which("tectonic"),
        os.path.join(HOME, "bin", "tectonic"),
        os.path.join(HOME, ".local", "bin", "tectonic"),
        os.path.join(HOME, ".cargo", "bin", "tectonic"),
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def find_chrome():
    cands = [
        os.environ.get("WEBCLI_CHROME_BIN"),
        shutil.which("chrome-headless-shell"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
    ]
    extra_glob = os.environ.get("WEBCLI_CHROME_GLOB")
    if extra_glob:
        cands.extend(sorted(glob.glob(extra_glob), reverse=True))
    cands.extend(sorted(glob.glob(
        os.path.join(HOME, ".cache", "ms-playwright", "chromium*", "chrome-linux*", "chrome*")
    ), reverse=True))
    for cand in cands:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def list_compilers():
    items = [
        ("tectonic", "Tectonic (LaTeX)", find_tectonic()),
        ("latexmk", "latexmk (LaTeX)", shutil.which("latexmk")),
        ("xelatex", "XeLaTeX", shutil.which("xelatex")),
        ("pdflatex", "pdfLaTeX", shutil.which("pdflatex")),
        ("chrome", "Chromium (Markdown / HTML)", find_chrome()),
    ]
    return [
        {"id": cid, "label": label, "available": bool(path), "path": path}
        for cid, label, path in items
    ]


def action_ls(req):
    cwd = None
    if req.get("cwd"):
        try:
            cwd = resolve_path(req["cwd"], must_exist=True)
            if not os.path.isdir(cwd):
                cwd = os.path.dirname(cwd)
        except ToolError:
            cwd = ROOT
    target = resolve_path(req.get("path"), cwd=cwd, must_exist=True)
    selected_file = None
    if os.path.isfile(target):
        selected_file = _entry_dict(target)
        directory = os.path.dirname(target)
    elif os.path.isdir(target):
        directory = target
    else:
        raise ToolError(f"不支持的路径类型：{target}")

    limit = max(1, min(int(req.get("limit") or 1500), 3000))
    entries = []
    truncated = False
    try:
        with os.scandir(directory) as it:
            for e in it:
                if e.name.startswith("."):
                    continue
                try:
                    real = os.path.realpath(e.path)
                    if not _under_root(real) or _is_hidden(real):
                        continue
                    st = os.stat(real)
                    is_dir = os.path.isdir(real)
                    if not is_dir and not os.path.isfile(real):
                        continue
                except OSError:
                    continue
                entries.append({
                    "name": e.name,
                    "path": os.path.join(directory, e.name),
                    "is_dir": is_dir,
                    "size": 0 if is_dir else st.st_size,
                    "mtime": st.st_mtime,
                    "ext": "" if is_dir else os.path.splitext(e.name)[1].lower(),
                })
    except OSError as exc:
        raise ToolError(f"无法读取目录：{exc.strerror or exc}") from None

    sort_by = req.get("sort") or "name"
    if sort_by == "mtime":
        entries.sort(key=lambda x: (not x["is_dir"], -x["mtime"], x["name"].lower()))
    else:
        entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))

    total = len(entries)
    if total > limit:
        entries = entries[:limit]
        truncated = True

    return {
        "ok": True,
        "kind": "file" if selected_file else "dir",
        "dir": directory,
        "parent": _parent_of(directory),
        "file": selected_file,
        "entries": entries,
        "total": total,
        "truncated": truncated,
    }


def _walk_safe(root_dir, max_depth, *, skip_noisy=True):
    """Yield (dir_path, depth, entry_name, full_path, is_dir, st) safely under ROOT."""
    stack = [(root_dir, 0)]
    seen_dirs = {os.path.realpath(root_dir)}
    while stack:
        cur, depth = stack.pop(0)
        try:
            it = list(os.scandir(cur))
        except OSError:
            continue
        it.sort(key=lambda x: x.name.lower())
        for e in it:
            if e.name.startswith("."):
                continue
            try:
                real = os.path.realpath(e.path)
                if not _under_root(real) or _is_hidden(real):
                    continue
                st = os.stat(real)
                is_dir = os.path.isdir(real)
            except OSError:
                continue
            full = os.path.join(cur, e.name)
            yield cur, depth, e.name, full, is_dir, st
            if is_dir and depth < max_depth:
                if skip_noisy and e.name in SKIP_DIRS:
                    continue
                if real not in seen_dirs:
                    seen_dirs.add(real)
                    stack.append((full, depth + 1))


def action_find(req):
    directory = resolve_path(req.get("dir") or ROOT, must_exist=True)
    if os.path.isfile(directory):
        directory = os.path.dirname(directory)
    query = (req.get("query") or "").strip().lower()
    exts = {e.lower() for e in (req.get("exts") or []) if isinstance(e, str)}
    max_depth = max(0, min(int(req.get("max_depth") if req.get("max_depth") is not None else 4), 6))
    limit = max(1, min(int(req.get("limit") or 120), 400))

    entries = []
    truncated = False
    scanned = 0
    for _, _, name, full, is_dir, st in _walk_safe(directory, max_depth):
        scanned += 1
        if scanned > 15000:
            truncated = True
            break
        ext = "" if is_dir else os.path.splitext(name)[1].lower()
        if exts and (is_dir or ext not in exts):
            continue
        rel = os.path.relpath(full, directory)
        if query and query not in rel.lower():
            continue
        entries.append({
            "name": name,
            "rel": rel,
            "path": full,
            "is_dir": is_dir,
            "size": 0 if is_dir else st.st_size,
            "mtime": st.st_mtime,
            "ext": ext,
        })
        if len(entries) >= limit:
            truncated = True
            break

    entries.sort(key=lambda x: (not x["is_dir"], -x["mtime"], x["rel"].lower()))
    return {
        "ok": True,
        "dir": directory,
        "query": req.get("query") or "",
        "entries": entries,
        "truncated": truncated,
    }


def _tex_has_documentclass(path):
    try:
        with open(path, "rb") as f:
            head = f.read(8192)
        text = head.decode("utf-8", "ignore")
        for line in text.splitlines():
            stripped = line.lstrip()
            if stripped.startswith("%"):
                continue
            if "\\documentclass" in stripped:
                return True
        return False
    except OSError:
        return False


def _existing_pdf_for(src_path):
    stem = os.path.splitext(src_path)[0]
    for cand in (
        stem + ".pdf",
        os.path.join(os.path.dirname(src_path), "build", os.path.basename(stem) + ".pdf"),
    ):
        if os.path.isfile(cand):
            return cand
    return None


def action_detect(req):
    directory = resolve_path(req.get("dir") or ROOT, must_exist=True)
    if os.path.isfile(directory):
        directory = os.path.dirname(directory)
    max_depth = max(0, min(int(req.get("max_depth") if req.get("max_depth") is not None else 2), 4))
    candidates = []
    scanned = 0
    for _, depth, name, full, is_dir, st in _walk_safe(directory, max_depth):
        scanned += 1
        if scanned > 4000 or len(candidates) >= 80:
            break
        if is_dir:
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext not in COMPILABLE_EXTS:
            continue
        is_tex = ext in TEX_EXTS
        is_main = _tex_has_documentclass(full) if is_tex else True
        kind = "tex" if is_tex else ("md" if ext in MD_EXTS else "html")
        candidates.append({
            "path": full,
            "rel": os.path.relpath(full, directory),
            "name": name,
            "kind": kind,
            "is_main": is_main,
            "depth": depth,
            "mtime": st.st_mtime,
            "existing_pdf": _existing_pdf_for(full),
        })

    def rank(c):
        is_main_tex_name = c["name"].lower() in ("main.tex", "paper.tex", "manuscript.tex")
        return (
            0 if (c["kind"] == "tex" and c["is_main"]) else (1 if c["kind"] != "tex" else 2),
            c["depth"],
            0 if is_main_tex_name else 1,
            -c["mtime"],
            c["rel"].lower(),
        )

    candidates.sort(key=rank)
    return {
        "ok": True,
        "dir": directory,
        "compilers": list_compilers(),
        "candidates": candidates[:50],
    }


def _pdf_pages(pdf_path):
    pdfinfo = shutil.which("pdfinfo")
    if pdfinfo:
        try:
            proc = subprocess.run([pdfinfo, pdf_path], capture_output=True, text=True, timeout=5)
            for line in proc.stdout.splitlines():
                if line.startswith("Pages:"):
                    return int(line.split(":", 1)[1].strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    # Pure-Python fallback when poppler-utils (pdfinfo) is not installed,
    # including PDF 1.5 compressed object streams (e.g. Tectonic / xdvipdfmx).
    try:
        with open(pdf_path, "rb") as f:
            data = f.read(4 * 1024 * 1024)
        chunks = [data]
        for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
            if len(chunks) > 64:
                break
            try:
                dec = zlib.decompress(m.group(1))
                if b"/Pages" in dec or b"/Page" in dec:
                    chunks.append(dec)
            except zlib.error:
                pass
        blob = b"\n".join(chunks)
        counts = []
        for pat in (
            rb"/Type\s*/Pages\b[^>]{0,240}?/Count\s+(\d+)",
            rb"/Count\s+(\d+)[^>]{0,240}?/Type\s*/Pages\b",
        ):
            counts.extend(int(n) for n in re.findall(pat, blob))
        if counts:
            return max(counts)
        pages = len(re.findall(rb"/Type\s*/Page\b(?!s)", blob))
        if pages > 0:
            return pages
    except OSError:
        pass
    return None


def _build_env(for_chrome=False):
    env = dict(os.environ)
    env["LANG"] = "C.UTF-8"
    env["LC_ALL"] = "C.UTF-8"
    if TECTONIC_CACHE_HOME and os.path.isdir(TECTONIC_CACHE_HOME):
        env["XDG_CACHE_HOME"] = TECTONIC_CACHE_HOME
    if TMP_DIR and os.path.isdir(TMP_DIR):
        env["TMPDIR"] = TMP_DIR
    if CHROMIUM_LIBS:
        fonts_conf = os.path.join(CHROMIUM_LIBS, "fonts.conf")
        if os.path.isfile(fonts_conf):
            env["FONTCONFIG_FILE"] = fonts_conf
        if for_chrome:
            lib_dir = os.path.join(CHROMIUM_LIBS, "root/usr/lib/x86_64-linux-gnu")
            if os.path.isdir(lib_dir):
                prev = env.get("LD_LIBRARY_PATH", "")
                parts = [p for p in prev.split(":") if p]
                if lib_dir not in parts:
                    env["LD_LIBRARY_PATH"] = ":".join([lib_dir] + parts)
    return env


def _markdown_to_html(md_path):
    with open(md_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    title = os.path.splitext(os.path.basename(md_path))[0]
    body = None
    try:
        import markdown as md_lib
        body = md_lib.markdown(
            text,
            extensions=["extra", "tables", "fenced_code", "sane_lists", "toc"],
        )
    except Exception:
        body = f"<pre>{html.escape(text)}</pre>"
    base_href = "file://" + urllib.parse.quote(os.path.dirname(md_path) + "/", safe="/:@")
    return (
        "<!doctype html>\n<html lang=\"zh-CN\">\n<head>\n"
        "<meta charset=\"utf-8\">\n"
        f"<base href=\"{base_href}\">\n"
        f"<title>{html.escape(title)}</title>\n"
        f"<style>{MD_CSS}</style>\n"
        "</head>\n<body>\n"
        f"{body}\n"
        "</body>\n</html>\n"
    )


def _pick_source(raw, cwd):
    path = resolve_path(raw, cwd=cwd, must_exist=True)
    if os.path.isdir(path):
        for name in ("main.tex", "paper.tex", "manuscript.tex"):
            cand = os.path.join(path, name)
            if os.path.isfile(cand):
                return cand
        mains = []
        for e in sorted(os.listdir(path)):
            if e.startswith("."):
                continue
            full = os.path.join(path, e)
            if os.path.isfile(full) and os.path.splitext(e)[1].lower() in TEX_EXTS:
                if _tex_has_documentclass(full):
                    mains.append(full)
        if len(mains) == 1:
            return mains[0]
        if len(mains) > 1:
            names = "、".join(os.path.basename(m) for m in mains[:5])
            raise ToolError(f"目录中有多个 LaTeX 主文件（{names}），请指定具体 .tex 文件")
        raise ToolError(f"目录中未找到 main.tex 或包含 \\documentclass 的 .tex 文件：{path}")
    return path


def _stream_cmd(argv, *, cwd, env, filter_chrome_noise=False, timeout=180):
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        bufsize=1,
    )
    warnings = 0
    errors = 0
    lines = []
    start = time.monotonic()
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.rstrip("\r\n")
            if filter_chrome_noise and CHROME_NOISE_RE.search(line):
                continue
            low = line.lower()
            if "warning:" in low or "latex warning" in low or "package " in low and "warning" in low:
                warnings += 1
            if low.startswith("error:") or low.startswith("! ") or "fatal error" in low:
                errors += 1
            lines.append(line)
            if len(lines) > 2000:
                lines.pop(0)
            print(line, flush=True)
            if time.monotonic() - start > timeout:
                proc.kill()
                raise ToolError(f"编译超时（超过 {timeout} 秒）")
        rc = proc.wait(timeout=10)
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise
    finally:
        if proc.stdout:
            proc.stdout.close()
    return rc, warnings, errors, lines


def action_compile(req):
    cwd = None
    if req.get("cwd"):
        try:
            cwd = resolve_path(req["cwd"], must_exist=True)
            if not os.path.isdir(cwd):
                cwd = os.path.dirname(cwd)
        except ToolError:
            cwd = ROOT

    src_path = _pick_source(req.get("source"), cwd=cwd)
    ext = os.path.splitext(src_path)[1].lower()
    if ext not in COMPILABLE_EXTS:
        raise ToolError(f"不支持编译该文件类型：{ext or '(无扩展名)'}（支持 .tex / .md / .html）")

    src_dir = os.path.dirname(src_path)
    src_name = os.path.basename(src_path)
    stem = os.path.splitext(src_name)[0]

    raw_outdir = (req.get("outdir") or "").strip()
    if raw_outdir:
        outdir = resolve_path(raw_outdir, cwd=src_dir, must_exist=False)
        os.makedirs(outdir, exist_ok=True)
    else:
        outdir = src_dir

    engine = (req.get("engine") or "auto").strip().lower()
    offline = bool(req.get("offline"))
    keep_logs = bool(req.get("keep_logs"))
    synctex = bool(req.get("synctex"))
    pdf_path = os.path.join(outdir, stem + ".pdf")

    t0 = time.monotonic()
    tmp_html = None
    try:
        if ext in TEX_EXTS:
            if engine == "auto":
                if find_tectonic():
                    engine = "tectonic"
                elif shutil.which("latexmk"):
                    engine = "latexmk"
                elif shutil.which("xelatex"):
                    engine = "xelatex"
                elif shutil.which("pdflatex"):
                    engine = "pdflatex"
                else:
                    raise ToolError("未找到可用的 LaTeX 编译器（tectonic / latexmk / xelatex / pdflatex）")

            if engine == "tectonic":
                exe = find_tectonic()
                if not exe:
                    raise ToolError("未找到 tectonic 可执行文件")
                argv = [exe, "--color", "never", "-o", outdir]
                if synctex:
                    argv.append("--synctex")
                if offline:
                    argv.append("-C")
                if keep_logs:
                    argv.extend(["--keep-logs", "--keep-intermediates"])
                argv.append(src_name)
                print(f"[webcli] tectonic -> {src_path}", flush=True)
                rc, warnings, errors, lines = _stream_cmd(argv, cwd=src_dir, env=_build_env())
            elif engine in ("latexmk", "xelatex", "pdflatex"):
                exe = shutil.which(engine)
                if not exe:
                    raise ToolError(f"未找到 {engine} 可执行文件")
                sync_arg = ["-synctex=1"] if synctex else []
                if engine == "latexmk":
                    argv = [exe, "-pdf", "-interaction=nonstopmode", "-halt-on-error", *sync_arg, f"-outdir={outdir}", src_name]
                else:
                    argv = [exe, "-interaction=nonstopmode", "-halt-on-error", *sync_arg, f"-output-directory={outdir}", src_name]
                print(f"[webcli] {engine} -> {src_path}", flush=True)
                rc, warnings, errors, lines = _stream_cmd(argv, cwd=src_dir, env=_build_env())
            else:
                raise ToolError(f"LaTeX 文件不支持引擎：{engine}")
        else:
            if engine not in ("auto", "chrome"):
                raise ToolError(f"Markdown / HTML 文件请使用 Chromium 引擎（或自动）")
            engine = "chrome"
            exe = find_chrome()
            if not exe:
                raise ToolError("未找到 Chromium，无法将 Markdown / HTML 转为 PDF")
            if ext in MD_EXTS:
                tmp_base = TMP_DIR if TMP_DIR else tempfile.gettempdir()
                os.makedirs(tmp_base, exist_ok=True)
                fd, tmp_html = tempfile.mkstemp(
                    prefix="webcli-md-",
                    suffix=".html",
                    dir=tmp_base,
                )
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(_markdown_to_html(src_path))
                target_url = "file://" + urllib.parse.quote(tmp_html, safe="/:@")
            else:
                target_url = "file://" + urllib.parse.quote(src_path, safe="/:@")
            argv = [
                exe,
                "--no-sandbox",
                "--disable-gpu",
                "--no-pdf-header-footer",
                f"--print-to-pdf={pdf_path}",
                target_url,
            ]
            print(f"[webcli] chromium --print-to-pdf -> {pdf_path}", flush=True)
            rc, warnings, errors, lines = _stream_cmd(
                argv, cwd=src_dir, env=_build_env(for_chrome=True), filter_chrome_noise=True, timeout=90
            )
    finally:
        if tmp_html:
            try:
                os.unlink(tmp_html)
            except OSError:
                pass

    elapsed = round(time.monotonic() - t0, 2)
    diagnostics = _parse_tex_diagnostics(lines, src_dir, src_name) if ext in TEX_EXTS else []
    synctex_path = None
    for cand in (os.path.join(outdir, stem + ".synctex.gz"), os.path.join(outdir, stem + ".synctex")):
        if os.path.isfile(cand):
            synctex_path = cand
            break

    if rc != 0:
        err_lines = [ln for ln in lines if ln.startswith(("error:", "! ")) or "error:" in ln.lower()]
        summary = err_lines[0] if err_lines else f"编译失败（退出码 {rc}）"
        return {
            "ok": False,
            "error": summary,
            "exit_code": rc,
            "engine": engine,
            "source": src_path,
            "outdir": outdir,
            "pdf_path": pdf_path if os.path.isfile(pdf_path) else None,
            "synctex_path": synctex_path,
            "elapsed": elapsed,
            "warnings": warnings,
            "errors": max(errors, 1),
            "diagnostics": diagnostics,
        }

    if not os.path.isfile(pdf_path):
        raise ToolError(f"编译返回成功但未生成 PDF：{pdf_path}")

    st = os.stat(pdf_path)
    return {
        "ok": True,
        "engine": engine,
        "source": src_path,
        "outdir": outdir,
        "pdf_path": pdf_path,
        "synctex_path": synctex_path,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "pages": _pdf_pages(pdf_path),
        "elapsed": elapsed,
        "warnings": warnings,
        "errors": errors,
        "diagnostics": diagnostics,
    }


TECTONIC_DIAG_RE = re.compile(r"^(error|warning):\s+([^:\s][^:]*?):(\d+):\s*(.+)$", re.I)
TECTONIC_GEN_RE = re.compile(r"^(error|warning):\s+(.+)$", re.I)
LATEX_LINE_RE = re.compile(r"on input line (\d+)", re.I)
BIB_KEY_RE = re.compile(r"@(?!comment|preamble|string)[a-zA-Z]+\s*\{\s*([^,\s]+)\s*,", re.I)
LABEL_RE = re.compile(r"\\label\{([^}\r\n]+)\}")


def _resolve_diag_file(raw_name, src_dir, fallback_name):
    name = (raw_name or "").strip().lstrip("./")
    for cand in (name, name + ".tex"):
        if not cand:
            continue
        full = os.path.join(src_dir, cand)
        if os.path.isfile(full):
            return full, os.path.relpath(full, src_dir)
    if os.path.isabs(name) and os.path.isfile(name) and _under_root(os.path.realpath(name)):
        return name, os.path.relpath(name, src_dir)
    fb = os.path.join(src_dir, fallback_name)
    return fb, fallback_name


def _parse_tex_diagnostics(lines, src_dir, src_name):
    out = []
    seen = set()
    skip_msg = (
        "warnings were issued by the tex engine",
        "errors were issued by the tex engine",
        "halted on potentially-recoverable error",
    )
    for idx, line in enumerate(lines):
        m = TECTONIC_DIAG_RE.match(line)
        if m:
            sev = m.group(1).lower()
            fpath, rel = _resolve_diag_file(m.group(2), src_dir, src_name)
            lineno = int(m.group(3))
            msg = m.group(4).strip()
            key = (sev, fpath, lineno, msg)
            if key not in seen:
                seen.add(key)
                out.append({"severity": sev, "file": fpath, "rel": rel, "line": lineno, "message": msg})
            continue
        if line.startswith("! "):
            msg = line[2:].strip()
            lineno = None
            for nxt in lines[idx + 1 : idx + 6]:
                lm = re.match(r"^l\.(\d+)\b", nxt)
                if lm:
                    lineno = int(lm.group(1))
                    break
            fpath = os.path.join(src_dir, src_name)
            key = ("error", fpath, lineno, msg)
            if key not in seen:
                seen.add(key)
                out.append({"severity": "error", "file": fpath, "rel": src_name, "line": lineno, "message": msg})
            continue
        m2 = TECTONIC_GEN_RE.match(line)
        if m2:
            sev = m2.group(1).lower()
            msg = m2.group(2).strip()
            if any(s in msg.lower() for s in skip_msg):
                continue
            lm = LATEX_LINE_RE.search(msg)
            lineno = int(lm.group(1)) if lm else None
            fpath = os.path.join(src_dir, src_name)
            key = (sev, fpath, lineno, msg)
            if key not in seen:
                seen.add(key)
                out.append({"severity": sev, "file": fpath, "rel": src_name, "line": lineno, "message": msg})
    # Errors first, then warnings; cap at 200
    out.sort(key=lambda d: (0 if d["severity"] == "error" else 1))
    return out[:200]


def _extract_project_index(project_dir, entries):
    bib_keys = []
    bib_seen = set()
    labels = []
    label_seen = set()
    for e in entries:
        if e["is_dir"] or e["size"] > 2 * 1024 * 1024:
            continue
        ext = e["ext"]
        if ext == ".bib" and len(bib_keys) < 1000:
            try:
                with open(e["path"], encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except OSError:
                continue
            for m in BIB_KEY_RE.finditer(text):
                k = m.group(1).strip()
                if k and k not in bib_seen:
                    bib_seen.add(k)
                    bib_keys.append(k)
                    if len(bib_keys) >= 1000:
                        break
        elif ext in TEX_EXTS and len(labels) < 1000:
            try:
                with open(e["path"], encoding="utf-8", errors="ignore") as f:
                    for lineno, line in enumerate(f, 1):
                        if "\\label{" not in line or line.lstrip().startswith("%"):
                            continue
                        for m in LABEL_RE.finditer(line):
                            lb = m.group(1).strip()
                            if lb and lb not in label_seen:
                                label_seen.add(lb)
                                labels.append({"label": lb, "file": e["path"], "rel": e["rel"], "line": lineno})
                                if len(labels) >= 1000:
                                    break
                        if len(labels) >= 1000:
                            break
            except OSError:
                continue
    bib_keys.sort(key=str.lower)
    return bib_keys, labels


def action_projects(req):
    max_depth = max(1, min(int(req.get("max_depth") or 3), 4))
    by_dir = {}
    scanned = 0
    for cur, _, name, full, is_dir, st in _walk_safe(ROOT, max_depth):
        scanned += 1
        if scanned > 12000:
            break
        if is_dir:
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext not in TEX_EXTS:
            continue
        info = by_dir.setdefault(cur, {"mains": [], "texs": [], "mtime": 0.0})
        info["texs"].append(full)
        if st.st_mtime > info["mtime"]:
            info["mtime"] = st.st_mtime
        if _tex_has_documentclass(full):
            info["mains"].append(full)

    projects = []
    for d, info in by_dir.items():
        if not info["mains"]:
            continue
        info["mains"].sort(
            key=lambda p: (
                0 if os.path.basename(p).lower() in ("main.tex", "paper.tex", "manuscript.tex") else 1,
                os.path.basename(p).lower(),
            )
        )
        main_tex = info["mains"][0]
        projects.append({
            "dir": d,
            "rel": "." if d == ROOT else os.path.relpath(d, ROOT),
            "name": os.path.basename(d) or ROOT,
            "main_tex": main_tex,
            "main_rel": os.path.basename(main_tex),
            "pdf_path": _existing_pdf_for(main_tex),
            "tex_count": len(info["texs"]),
            "mtime": info["mtime"],
        })
    projects.sort(key=lambda x: (-x["mtime"], x["rel"].lower()))
    return {"ok": True, "projects": projects[:40]}


def action_tree(req):
    project_dir = resolve_path(req.get("dir") or ROOT, must_exist=True)
    if os.path.isfile(project_dir):
        project_dir = os.path.dirname(project_dir)
    max_depth = max(0, min(int(req.get("max_depth") if req.get("max_depth") is not None else 4), 6))
    limit = max(1, min(int(req.get("limit") or 1200), 2500))

    entries = []
    truncated = False
    for _, depth, name, full, is_dir, st in _walk_safe(project_dir, max_depth):
        rel = os.path.relpath(full, project_dir)
        ext = "" if is_dir else os.path.splitext(name)[1].lower()
        entries.append({
            "name": name,
            "rel": rel,
            "parent_rel": "" if os.path.dirname(rel) in ("", ".") else os.path.dirname(rel),
            "path": full,
            "is_dir": is_dir,
            "depth": depth,
            "size": 0 if is_dir else st.st_size,
            "mtime": st.st_mtime,
            "ext": ext,
        })
        if len(entries) >= limit:
            truncated = True
            break

    entries.sort(key=lambda e: (e["parent_rel"].lower(), not e["is_dir"], e["name"].lower()))

    main_candidates = []
    for e in entries:
        if e["is_dir"]:
            continue
        if e["ext"] in TEX_EXTS and _tex_has_documentclass(e["path"]):
            main_candidates.append({
                "path": e["path"],
                "rel": e["rel"],
                "name": e["name"],
                "depth": e["depth"],
                "existing_pdf": _existing_pdf_for(e["path"]),
            })
    main_candidates.sort(key=lambda c: (
        c["depth"],
        0 if c["name"].lower() in ("main.tex", "paper.tex", "manuscript.tex") else 1,
        c["rel"].lower(),
    ))
    bib_keys, labels = _extract_project_index(project_dir, entries)
    return {
        "ok": True,
        "dir": project_dir,
        "name": os.path.basename(project_dir) or project_dir,
        "entries": entries,
        "truncated": truncated,
        "main_candidates": main_candidates[:20],
        "compilers": list_compilers(),
        "bib_keys": bib_keys,
        "labels": labels,
    }


def action_stat(req):
    raw_paths = req.get("paths")
    if raw_paths is None:
        raw_paths = [req.get("path")] if req.get("path") else []
    stats = {}
    for raw in raw_paths[:50]:
        try:
            p = resolve_path(raw, must_exist=False)
        except ToolError:
            stats[str(raw)] = {"exists": False, "forbidden": True}
            continue
        if os.path.exists(p):
            st = os.stat(p)
            stats[p] = {"exists": True, "mtime": st.st_mtime, "size": st.st_size, "is_dir": os.path.isdir(p)}
        else:
            stats[p] = {"exists": False}
    return {"ok": True, "stats": stats}


def action_write(req):
    cwd = None
    if req.get("cwd"):
        cwd = resolve_path(req["cwd"], must_exist=True)
    target = resolve_path(req.get("path"), cwd=cwd, must_exist=False)
    if os.path.isdir(target):
        raise ToolError("目标路径是目录，无法作为文件写入")
    if req.get("create_only") and os.path.exists(target):
        return {"ok": False, "code": "exists", "error": f"文件已存在：{os.path.basename(target)}"}

    expected = req.get("expected_mtime")
    if expected is not None and not req.get("force") and os.path.isfile(target):
        st_cur = os.stat(target)
        if abs(st_cur.st_mtime - float(expected)) > 0.05:
            return {
                "ok": False,
                "code": "conflict",
                "error": "文件已在磁盘上被外部修改",
                "mtime": st_cur.st_mtime,
                "size": st_cur.st_size,
            }

    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    tmp_path = os.path.join(parent, f"__webcli_tmp_{os.getpid()}_{uuid.uuid4().hex[:8]}")

    from_upload = req.get("from_upload")
    try:
        if from_upload:
            src = os.path.realpath(from_upload)
            if not (src.startswith(UPLOAD_ROOT + "/") and os.path.isfile(src)):
                raise ToolError("无效的上传暂存文件")
            shutil.copyfile(src, tmp_path)
            os.replace(tmp_path, target)
            try:
                os.unlink(src)
            except OSError:
                pass
        else:
            content = req.get("content")
            if content is None:
                content = ""
            if not isinstance(content, str):
                raise ToolError("写入内容必须是字符串")
            with open(tmp_path, "wb") as f:
                f.write(content.encode("utf-8"))
            os.replace(tmp_path, target)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise

    st = os.stat(target)
    return {"ok": True, "path": target, "size": st.st_size, "mtime": st.st_mtime}


def action_mkdir(req):
    cwd = resolve_path(req["cwd"], must_exist=True) if req.get("cwd") else None
    target = resolve_path(req.get("path"), cwd=cwd, must_exist=False)
    if os.path.exists(target):
        return {"ok": False, "code": "exists", "error": f"目录或文件已存在：{os.path.basename(target)}"}
    os.makedirs(target, exist_ok=False)
    return {"ok": True, "path": target}


def action_rename(req):
    cwd = resolve_path(req["cwd"], must_exist=True) if req.get("cwd") else None
    src = resolve_path(req.get("src"), cwd=cwd, must_exist=True)
    dst = resolve_path(req.get("dst"), cwd=cwd, must_exist=False)
    if src == ROOT:
        raise ToolError("不能重命名工作区根目录")
    if os.path.exists(dst):
        return {"ok": False, "code": "exists", "error": f"目标已存在：{os.path.basename(dst)}"}
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.rename(src, dst)
    return {"ok": True, "src": src, "dst": dst}


def action_delete(req):
    proj = resolve_path(req.get("project_dir"), must_exist=True)
    if not os.path.isdir(proj):
        raise ToolError("无效的项目目录")
    target = resolve_path(req.get("path"), cwd=proj, must_exist=True)
    if target == ROOT or target == proj or not target.startswith(proj + "/"):
        raise ToolError("只能删除当前项目目录内部的文件或子目录")
    if os.path.isdir(target) and not os.path.islink(target):
        if req.get("recursive"):
            shutil.rmtree(target)
        else:
            try:
                os.rmdir(target)
            except OSError:
                raise ToolError("目录非空，请确认递归删除") from None
    else:
        os.unlink(target)
    return {"ok": True, "path": target}


def action_gpfs(req):
    probe = (req.get("probe") or "meta").strip().lower()
    if probe not in ("none", "meta", "full"):
        probe = "meta"
    timeout = max(0.5, min(float(req.get("timeout") or 2.5), 6.0))
    snap = gpfs_monitor.collect_snapshot(
        mount=ROOT,
        probe=probe,
        probe_dir=TMP_DIR if (TMP_DIR and os.path.isdir(TMP_DIR)) else tempfile.gettempdir(),
        probe_timeout=timeout,
        exclude_self=True,
    )
    return {"ok": True, "gpfs": snap}


def action_transcript(req):
    import history

    thread = req.get("thread")
    db = history._ro(history.CODEX_DB)
    try:
        # A Codex process can hold rollout files for both the CLI and its workers.
        seen = set()
        while thread and thread not in seen:
            seen.add(thread)
            row = db.execute("select source, rollout_path from threads where id=?", (thread,)).fetchone()
            if not row:
                break
            source, path = row
            if source == "cli":
                break
            if not source.startswith("{"):
                raise ToolError("找不到主对话")
            thread = json.loads(source).get("subagent", {}).get("thread_spawn", {}).get("parent_thread_id")
        else:
            raise ToolError("找不到主对话")
        if not row:
            raise ToolError("对话尚未写入，请稍后重试")
    finally:
        db.close()

    messages = []
    with open(path, encoding="utf-8") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue  # The last record may still be in progress.
            item = event.get("payload") or {}
            if event.get("type") != "response_item" or item.get("type") != "message":
                continue
            role = item.get("role")
            if role not in ("user", "assistant"):
                continue
            text = "\n".join(part["text"] for part in item["content"]
                             if part.get("type") in ("input_text", "output_text")).strip()
            if not text or text.startswith(("<codex_internal_context", "<subagent_notification", "<turn_aborted>", "<environment_context>",
                                            "# AGENTS.md instructions", "<permissions instructions>")):
                continue
            messages.append({"role": role, "text": text})
    return {"ok": True, "messages": messages}


def _browser_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except browser_desktop.BrowserError as exc:
        raise ToolError(str(exc)) from None


def action_browser_status(req):
    return _browser_call(browser_desktop.browser_status)


def action_browser_start(req):
    return _browser_call(browser_desktop.browser_control, "start")


def action_browser_stop(req):
    return _browser_call(browser_desktop.browser_control, "stop")


def action_browser_restart(req):
    return _browser_call(browser_desktop.browser_control, "restart")


def action_browser_restart_chrome(req):
    return _browser_call(browser_desktop.browser_control, "browser-restart")


def action_browser_open_url(req):
    return _browser_call(browser_desktop.browser_open_url, req.get("url", ""))


def action_browser_type(req):
    return _browser_call(browser_desktop.browser_type, req.get("text", ""))


def action_wechat_status(req):
    return _browser_call(browser_desktop.browser_status, profile="wechat")


def action_wechat_start(req):
    return _browser_call(browser_desktop.browser_control, "start", profile="wechat")


def action_wechat_stop(req):
    return _browser_call(browser_desktop.browser_control, "stop", profile="wechat")


def action_wechat_restart(req):
    return _browser_call(browser_desktop.browser_control, "restart", profile="wechat")


def action_wechat_restart_app(req):
    return _browser_call(browser_desktop.browser_control, "app-restart", profile="wechat")


def action_wechat_type(req):
    return _browser_call(browser_desktop.browser_type, req.get("text", ""), profile="wechat")


def action_persona_diagnose(req):
    try:
        return persona_diag.diagnose()
    except persona_diag.PersonaDiagError as exc:
        raise ToolError(str(exc)) from None


_PERSONA_SESSION_RE = re.compile(r"persona-[A-Za-z0-9._-]{1,64}")
_PERSONA_PANE_RE = re.compile(r"w[A-Za-z0-9_-]{1,32}:p\d{1,6}")
_BROADCAST_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _resolve_persona_home():
    val = os.environ.get("WEBCLI_PERSONA_HOME") or ""
    if not val:
        val = browser_desktop._read_dotenv().get("WEBCLI_PERSONA_HOME", "")
    return (val or HOME).strip()


def _validate_broadcast_text(text):
    if not isinstance(text, str) or not text.strip():
        raise ToolError("请输入要广播的提醒内容")
    if len(text) > 4000:
        raise ToolError("广播内容最多 4000 字")
    if re.search(r"[\ud800-\udfff]", text) or _BROADCAST_CTRL_RE.search(text):
        raise ToolError("广播内容包含无效或终端控制字符")
    return re.sub(r"\s*\r?\n\s*", " ", text).strip()


def _persona_herdr_run(herdr_bin, persona_home, session, socket_path, args, timeout=4):
    bin_dir = os.path.dirname(herdr_bin)
    env = {
        "HOME": persona_home,
        "XDG_CONFIG_HOME": os.path.join(persona_home, ".config"),
        "PATH": f"{bin_dir}:{persona_home}/bin:{os.defpath}",
        "LANG": "C.UTF-8",
        "HERDR_SOCKET": socket_path,
    }
    proc = subprocess.run(
        [herdr_bin, "--session", session, *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    data = json.loads(proc.stdout or proc.stderr or "{}")
    if not isinstance(data, dict):
        raise ValueError("invalid herdr json")
    return proc.returncode, data


def action_persona_broadcast(req):
    clean = _validate_broadcast_text(req.get("text"))
    targets = req.get("targets")
    if not isinstance(targets, list) or not targets:
        raise ToolError("请选择至少一个 Persona Agent")
    if len(targets) > 64:
        raise ToolError("单次最多广播 64 个 Persona Agent")

    persona_home = _resolve_persona_home()
    herdr_bin = os.path.join(persona_home, ".persona", "bin", "herdr")
    if not (os.path.isfile(herdr_bin) and os.access(herdr_bin, os.X_OK)):
        herdr_bin = shutil.which("herdr") or ""
    if not herdr_bin:
        raise ToolError("未找到 herdr 命令")

    sockets = {}
    pattern = os.path.join(persona_home, ".config/herdr/sessions/persona-*/herdr.sock")
    for path in sorted(glob.glob(pattern)):
        sess = os.path.basename(os.path.dirname(path))
        try:
            if _PERSONA_SESSION_RE.fullmatch(sess) and stat.S_ISSOCK(os.stat(path).st_mode):
                sockets[sess] = path
        except OSError:
            pass

    prompt_text = (" " + clean) if clean.startswith("-") else clean
    snapshots = {}
    results = []
    sent = 0
    failed = 0

    for t in targets:
        if not isinstance(t, dict):
            failed += 1
            results.append({"ok": False, "source": "persona", "error": "无效目标"})
            continue
        sess = str(t.get("session") or "")
        pane = str(t.get("pane_id") or "")
        term_id = t.get("terminal_id")
        agent = t.get("agent")
        entry = {"source": "persona", "session": sess, "pane_id": pane, "agent": agent or ""}

        if not _PERSONA_SESSION_RE.fullmatch(sess) or not _PERSONA_PANE_RE.fullmatch(pane):
            failed += 1
            results.append({**entry, "ok": False, "error": "无效的 herdr 目标"})
            continue
        sock_path = sockets.get(sess)
        if not sock_path:
            failed += 1
            results.append({**entry, "ok": False, "error": "herdr 会话已离线"})
            continue

        if sess not in snapshots:
            try:
                rc, snap_data = _persona_herdr_run(herdr_bin, persona_home, sess, sock_path, ["api", "snapshot"], timeout=4)
                if rc != 0 or snap_data.get("error"):
                    snapshots[sess] = None
                else:
                    agents = snap_data.get("result", {}).get("snapshot", {}).get("agents")
                    snapshots[sess] = agents if isinstance(agents, list) else None
            except (OSError, ValueError, subprocess.TimeoutExpired):
                snapshots[sess] = None

        agents = snapshots.get(sess)
        if agents is None:
            failed += 1
            results.append({**entry, "ok": False, "error": "无法读取 herdr 会话快照"})
            continue

        item = next((a for a in agents if isinstance(a, dict) and a.get("pane_id") == pane), None)
        if (
            item is None
            or not isinstance(term_id, str)
            or item.get("terminal_id") != term_id
            or item.get("agent") != agent
        ):
            failed += 1
            results.append({**entry, "ok": False, "error": "Agent 已变更或离开，请刷新列表"})
            continue

        status = item.get("agent_status") or "unknown"
        entry["status"] = status
        if status == "blocked":
            failed += 1
            results.append({**entry, "ok": False, "error": "Agent 正在等待确认，已跳过"})
            continue

        try:
            rc, resp = _persona_herdr_run(
                herdr_bin, persona_home, sess, sock_path,
                ["agent", "prompt", pane, prompt_text],
                timeout=6,
            )
            err = resp.get("error")
            if isinstance(err, dict):
                code = err.get("code")
                msg = "Agent 正在等待确认，已跳过" if code == "agent_blocked" else (err.get("message") or code or "提交失败")
                failed += 1
                results.append({**entry, "ok": False, "error": str(msg)})
            elif err or rc != 0 or not isinstance(resp.get("result"), dict):
                failed += 1
                results.append({**entry, "ok": False, "error": "herdr 提交失败，请刷新确认"})
            else:
                sent += 1
                results.append({**entry, "ok": True})
        except subprocess.TimeoutExpired:
            failed += 1
            results.append({**entry, "ok": False, "error": "提交超时"})
        except (OSError, ValueError):
            failed += 1
            results.append({**entry, "ok": False, "error": "herdr 返回异常"})

    return {"ok": True, "sent": sent, "failed": failed, "results": results}


def action_persona_hub_action(req):
    try:
        return persona_diag.hub_action(
            req.get("op"),
            pod_name=req.get("pod"),
            confirmed=bool(req.get("confirmed")),
        )
    except persona_diag.PersonaDiagError as exc:
        raise ToolError(str(exc)) from None


ACTIONS = {
    "transcript": action_transcript,
    "ls": action_ls,
    "find": action_find,
    "detect": action_detect,
    "compile": action_compile,
    "projects": action_projects,
    "tree": action_tree,
    "stat": action_stat,
    "write": action_write,
    "mkdir": action_mkdir,
    "rename": action_rename,
    "delete": action_delete,
    "gpfs": action_gpfs,
    "persona_diagnose": action_persona_diagnose,
    "persona_broadcast": action_persona_broadcast,
    "persona_hub_action": action_persona_hub_action,
    "browser_status": action_browser_status,
    "browser_start": action_browser_start,
    "browser_stop": action_browser_stop,
    "browser_restart": action_browser_restart,
    "browser_restart_chrome": action_browser_restart_chrome,
    "browser_open_url": action_browser_open_url,
    "browser_type": action_browser_type,
    "wechat_status": action_wechat_status,
    "wechat_start": action_wechat_start,
    "wechat_stop": action_wechat_stop,
    "wechat_restart": action_wechat_restart,
    "wechat_restart_app": action_wechat_restart_app,
    "wechat_type": action_wechat_type,
}


def dispatch(req):
    if not isinstance(req, dict):
        raise ToolError("请求必须是 JSON 对象")
    action = req.get("action")
    fn = ACTIONS.get(action)
    if not fn:
        raise ToolError(f"未知操作：{action}")
    return fn(req)


def emit(obj):
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    payload = base64.b64encode(raw).decode("ascii")
    sys.stdout.write(f"\n{RES_START}{payload}{RES_END}\n")
    sys.stdout.flush()


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--browser-bridge":
        browser_desktop.run_pty_rfb_bridge(profile="browser")
        return
    if len(sys.argv) >= 2 and sys.argv[1] == "--wechat-bridge":
        browser_desktop.run_pty_rfb_bridge(profile="wechat")
        return
    try:
        if len(sys.argv) < 2:
            raise ToolError("缺少请求参数")
        arg = sys.argv[1]
        if arg == "--json" and len(sys.argv) >= 3:
            req = json.loads(sys.argv[2])
        else:
            req = json.loads(base64.b64decode(arg.encode("ascii")).decode("utf-8"))
        res = dispatch(req)
        emit(res)
        sys.exit(0 if res.get("ok") else 1)
    except ToolError as exc:
        emit({"ok": False, "error": str(exc)})
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        emit({"ok": False, "error": f"内部错误：{exc}"})
        sys.exit(1)


if __name__ == "__main__":
    main()
