"""Tests for webcli/tools.py (file browser, search, compiler detection, and PDF compilation)."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import gpfs_monitor  # noqa: E402
import tools  # noqa: E402


class ToolsTest(unittest.TestCase):
    def setUp(self):
        scratch = os.path.realpath(tempfile.gettempdir())
        os.makedirs(scratch, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix="webcli-tools-", dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

        # Build a realistic workspace layout under self.root
        (self.root / "paper").mkdir()
        (self.root / "paper" / "main.tex").write_text(
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            "Hello \\input{sec1} $E=mc^2$.\n"
            "\\end{document}\n",
            encoding="utf-8",
        )
        (self.root / "paper" / "sec1.tex").write_text("Section One", encoding="utf-8")
        (self.root / "paper" / "broken.tex").write_text(
            "\\documentclass{article}\n\\begin{document}\n\\undefinedcommandxyz\n\\end{document}\n",
            encoding="utf-8",
        )
        (self.root / "notes.md").write_text(
            "# 实验总结\n\n| 模型 | 分数 |\n|---|---|\n| A | 92.5 |\n\n```python\nprint('hi')\n```\n",
            encoding="utf-8",
        )
        (self.root / "page.html").write_text(
            "<!doctype html><html><meta charset='utf-8'><body><h1>HTML 测试</h1></body></html>",
            encoding="utf-8",
        )
        (self.root / ".secrets").mkdir()
        (self.root / ".secrets" / "api.env").write_text("TOKEN=secret", encoding="utf-8")
        (self.root / ".hidden.txt").write_text("hidden", encoding="utf-8")
        (self.root / "escape_link").symlink_to("/etc/passwd")
        (self.root / "hidden_link").symlink_to(self.root / ".secrets" / "api.env")
        (self.root / "good_link.md").symlink_to(self.root / "notes.md")

        self.root_patch = patch.object(tools, "ROOT", str(self.root))
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def test_ls_filters_hidden_and_escape_symlinks(self):
        res = tools.dispatch({"action": "ls", "path": str(self.root)})
        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "dir")
        self.assertIsNone(res["parent"])
        names = [e["name"] for e in res["entries"]]
        self.assertIn("paper", names)
        self.assertIn("notes.md", names)
        self.assertIn("good_link.md", names)
        self.assertNotIn(".secrets", names)
        self.assertNotIn(".hidden.txt", names)
        self.assertNotIn("escape_link", names)
        self.assertNotIn("hidden_link", names)
        # Folders come first
        self.assertTrue(res["entries"][0]["is_dir"])
        self.assertEqual(res["entries"][0]["name"], "paper")

    def test_ls_on_file_returns_file_and_parent_listing(self):
        res = tools.dispatch({"action": "ls", "path": "paper/main.tex", "cwd": str(self.root)})
        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "file")
        self.assertEqual(res["file"]["name"], "main.tex")
        self.assertEqual(res["dir"], str(self.root / "paper"))
        self.assertEqual(res["parent"], str(self.root))

    def test_security_blocks_traversal_and_hidden(self):
        for bad in (
            "/etc/passwd",
            str(self.root / ".." / ".."),
            str(self.root / ".secrets"),
            str(self.root / ".secrets" / "api.env"),
            str(self.root / ".hidden.txt"),
            str(self.root / "escape_link"),
            str(self.root / "hidden_link"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(tools.ToolError):
                    tools.dispatch({"action": "ls", "path": bad})

    def test_find_and_detect(self):
        found = tools.dispatch({"action": "find", "dir": str(self.root), "query": "main"})
        self.assertTrue(found["ok"])
        self.assertEqual([e["rel"] for e in found["entries"]], ["paper/main.tex"])

        det = tools.dispatch({"action": "detect", "dir": str(self.root)})
        self.assertTrue(det["ok"])
        cands = det["candidates"]
        self.assertGreaterEqual(len(cands), 3)
        # main.tex (\documentclass) ranks above sec1.tex (no \documentclass)
        paths = [c["rel"] for c in cands]
        self.assertLess(paths.index("paper/main.tex"), paths.index("paper/sec1.tex"))
        main_entry = next(c for c in cands if c["rel"] == "paper/main.tex")
        sec_entry = next(c for c in cands if c["rel"] == "paper/sec1.tex")
        self.assertTrue(main_entry["is_main"])
        self.assertFalse(sec_entry["is_main"])

    def test_compile_latex_directory_and_custom_outdir(self):
        if not tools.find_tectonic():
            self.skipTest("tectonic not installed")
        # Compile by passing the directory -> auto-picks main.tex
        res = tools.dispatch({
            "action": "compile",
            "source": str(self.root / "paper"),
            "outdir": "build",
            "offline": True,
        })
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["engine"], "tectonic")
        pdf = Path(res["pdf_path"])
        self.assertEqual(pdf, self.root / "paper" / "build" / "main.pdf")
        self.assertTrue(pdf.is_file())
        self.assertGreater(pdf.stat().st_size, 1000)
        self.assertEqual(res["pages"], 1)

        # Broken LaTeX reports ok=False with helpful error
        bad = tools.dispatch({
            "action": "compile",
            "source": str(self.root / "paper" / "broken.tex"),
            "offline": True,
        })
        self.assertFalse(bad["ok"])
        self.assertTrue(bad.get("error"))

    def test_compile_markdown_and_html(self):
        if not tools.find_chrome():
            self.skipTest("chromium not installed")
        md_res = tools.dispatch({"action": "compile", "source": str(self.root / "notes.md")})
        self.assertTrue(md_res["ok"], md_res)
        self.assertEqual(md_res["engine"], "chrome")
        self.assertTrue(Path(md_res["pdf_path"]).is_file())
        self.assertEqual(md_res["pages"], 1)

        html_res = tools.dispatch({"action": "compile", "source": str(self.root / "page.html")})
        self.assertTrue(html_res["ok"], html_res)
        self.assertTrue(Path(html_res["pdf_path"]).is_file())

    def test_cli_base64_protocol(self):
        payload = base64.b64encode(json.dumps({
            "action": "ls",
            "path": str(self.root),
        }).encode("utf-8")).decode("ascii")
        proc = subprocess.run(
            ["python3", "-I", str(HERE / "tools.py"), payload],
            env={**os.environ, "WEBCLI_ROOT": str(self.root)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(tools.RES_START, proc.stdout)
        body = proc.stdout.split(tools.RES_START, 1)[1].split(tools.RES_END, 1)[0]
        data = json.loads(base64.b64decode(body).decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["dir"], str(self.root))

    def test_overleaf_project_tree_and_crud(self):
        (self.root / "paper" / "refs.bib").write_text(
            "@inproceedings{vaswani2017attention,\n  title={Attention Is All You Need}\n}\n",
            encoding="utf-8",
        )
        (self.root / "paper" / "sec1.tex").write_text(
            "\\section{Intro}\\label{sec:intro}\nSee \\cite{vaswani2017attention}.\n",
            encoding="utf-8",
        )
        projs = tools.dispatch({"action": "projects"})
        self.assertTrue(projs["ok"])
        self.assertEqual(len(projs["projects"]), 1)
        self.assertEqual(projs["projects"][0]["name"], "paper")
        self.assertEqual(projs["projects"][0]["main_rel"], "main.tex")

        tr = tools.dispatch({"action": "tree", "dir": str(self.root / "paper")})
        self.assertTrue(tr["ok"])
        self.assertIn("vaswani2017attention", tr["bib_keys"])
        self.assertTrue(any(lb["label"] == "sec:intro" for lb in tr["labels"]))
        self.assertTrue(any(c["rel"] == "main.tex" for c in tr["main_candidates"]))

        # Create folder, create file, conflict check, force overwrite, rename, delete
        mk = tools.dispatch({"action": "mkdir", "cwd": str(self.root / "paper"), "path": "sections"})
        self.assertTrue(mk["ok"])
        w1 = tools.dispatch({
            "action": "write",
            "cwd": str(self.root / "paper"),
            "path": "sections/s2.tex",
            "content": "hello v1",
            "create_only": True,
        })
        self.assertTrue(w1["ok"])
        dup = tools.dispatch({
            "action": "write",
            "cwd": str(self.root / "paper"),
            "path": "sections/s2.tex",
            "content": "dup",
            "create_only": True,
        })
        self.assertFalse(dup["ok"])
        self.assertEqual(dup["code"], "exists")

        # External modification -> mtime conflict triggers cleanly
        s2 = self.root / "paper" / "sections" / "s2.tex"
        os.utime(s2, (w1["mtime"] + 5, w1["mtime"] + 5))
        conflict = tools.dispatch({
            "action": "write",
            "path": str(s2),
            "content": "local edit",
            "expected_mtime": w1["mtime"],
        })
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["code"], "conflict")

        # Force overwrite succeeds
        w2 = tools.dispatch({
            "action": "write",
            "path": str(s2),
            "content": "local edit forced",
            "expected_mtime": w1["mtime"],
            "force": True,
        })
        self.assertTrue(w2["ok"])
        self.assertEqual(s2.read_text(encoding="utf-8"), "local edit forced")

        # Rename & delete
        rn = tools.dispatch({"action": "rename", "src": str(s2), "dst": str(self.root / "paper" / "sections" / "s2b.tex")})
        self.assertTrue(rn["ok"])
        self.assertFalse(s2.exists())
        s2b = Path(rn["dst"])
        self.assertTrue(s2b.is_file())

        # Cannot delete project root itself
        with self.assertRaises(tools.ToolError):
            tools.dispatch({"action": "delete", "project_dir": str(self.root / "paper"), "path": str(self.root / "paper")})

        # Delete inside project succeeds
        dl = tools.dispatch({"action": "delete", "project_dir": str(self.root / "paper"), "path": str(s2b)})
        self.assertTrue(dl["ok"])
        self.assertFalse(s2b.exists())

    def test_compile_with_synctex_and_diagnostics(self):
        if not tools.find_tectonic():
            self.skipTest("tectonic not installed")
        res = tools.dispatch({
            "action": "compile",
            "source": str(self.root / "paper" / "main.tex"),
            "synctex": True,
            "offline": True,
        })
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("synctex_path"))
        self.assertTrue(Path(res["synctex_path"]).is_file())

        bad = tools.dispatch({
            "action": "compile",
            "source": str(self.root / "paper" / "broken.tex"),
            "synctex": True,
            "offline": True,
        })
        self.assertFalse(bad["ok"])
        self.assertTrue(any(d["severity"] == "error" and d["line"] == 3 for d in bad["diagnostics"]), bad["diagnostics"])

    def test_gpfs_overload_evaluation_and_timeout(self):
        ok = gpfs_monitor.evaluate_overload(
            latency={"meta_ms": 8.0, "write_total_ms": 20.0},
            blocked={"d_threads": 0, "gpfs_d_threads": 0, "gpfs_d_procs": 0},
            capacity={"used_pct": 74.0, "inodes_pct": 62.0},
            psi={"some10": 0.1},
            host_iowait_pct=1.0,
        )
        self.assertEqual(ok["level"], "ok")
        self.assertEqual(ok["label"], "正常")

        warn = gpfs_monitor.evaluate_overload(
            latency={"meta_ms": 110.0, "write_total_ms": 220.0},
            blocked={"d_threads": 4, "gpfs_d_threads": 4, "gpfs_d_procs": 2},
            capacity={"used_pct": 76.0, "inodes_pct": 64.0},
            psi={"some10": 2.0},
        )
        self.assertEqual(warn["level"], "warn")
        self.assertTrue(warn["reasons"])

        crit = gpfs_monitor.evaluate_overload(
            latency={"meta_ms": 25.0, "rw_timeout": True},
            blocked={"d_threads": 15, "gpfs_d_threads": 12, "gpfs_d_procs": 6},
            capacity={"used_pct": 76.0, "inodes_pct": 64.0},
            psi={"some10": 0.0},
        )
        self.assertEqual(crit["level"], "crit")
        self.assertEqual(crit["label"], "过载")
        self.assertGreaterEqual(crit["score"], 95)

        # Timeout guard returns promptly if a probe stalls
        import time as _time
        res, err = gpfs_monitor._run_with_timeout(lambda: _time.sleep(0.5), timeout=0.05)
        self.assertIsNone(res)
        self.assertEqual(err, "timeout")

    def test_gpfs_tools_action_and_collector(self):
        res = tools.dispatch({"action": "gpfs", "probe": "meta"})
        self.assertTrue(res["ok"])
        g = res["gpfs"]
        self.assertIn("capacity", g)
        self.assertIn("latency", g)
        self.assertIn("blocked", g)
        self.assertIn("overload", g)
        self.assertIsInstance(g["procs"], list)

        gm = gpfs_monitor.GpfsMonitor(mount=str(self.root), probe_dir=str(self.root), rw_interval=0.0)
        s1 = gm.sample({})
        s2 = gm.sample({})
        self.assertIsNotNone(s1["latency"]["write_total_ms"])
        self.assertIsNotNone(s2["io"]["read_bps"])
        self.assertIsNotNone(s2["io"]["write_bps"])


if __name__ == "__main__":
    unittest.main()
