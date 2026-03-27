#!/usr/bin/env python3
from __future__ import annotations

import csv
import http.server
import json
import shutil
import socketserver
import subprocess
import tempfile
import textwrap
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from scripts import papyrai

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "scripts" / "build_proml_pdf.sh"
BATCH = ROOT / "scripts" / "batch_sitemap_pdfs.sh"
FIXTURE = ROOT / "tests" / "fixtures" / "sample_project"
SITE = ROOT / "tests" / "fixtures" / "site"
HAS_WKHTMLTOPDF = shutil.which("wkhtmltopdf") is not None


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A003
        pass


@contextmanager
def local_server(root: Path):
    handler = lambda *args, **kwargs: QuietHandler(*args, directory=str(root), **kwargs)
    with socketserver.TCPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            thread.join(timeout=5)


class PapyrAITest(unittest.TestCase):
    def run_cmd(self, *args, check=True):
        proc = subprocess.run(args, cwd=ROOT, text=True, capture_output=True)
        if check and proc.returncode != 0:
            self.fail(f"command failed: {' '.join(args)}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        return proc

    def test_dry_run_uses_fixture_config(self):
        proc = self.run_cmd(str(BUILD), "--baseURL", str(FIXTURE), "--config", str(FIXTURE / "papyrai.yml"), "--dry-run")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["document"]["title"], "Fixture Book")
        self.assertEqual(payload["build"]["highlight_style"], "tango")
        labels = [item["label"] for item in payload["sections"]]
        self.assertEqual(labels[:3], ["[cover]", "README.md", "docs/intro.md"])

    def test_preflight_strict_reports_missing_image(self):
        proc = self.run_cmd(
            str(BUILD),
            "--baseURL",
            str(FIXTURE),
            "--ALL",
            "--preflight-only",
            "--strict",
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout)
        kinds = {item["kind"] for item in payload["preflight"]["warnings"]}
        self.assertIn("missing-image", kinds)

    def test_auto_section_dedupes_explicit_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            manifest = Path(tmpdir) / "manifest.yml"
            manifest.write_text(
                textwrap.dedent(
                    """
                    sections:
                      - type: file
                        path: README.md
                      - type: auto
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            proc = self.run_cmd(
                str(BUILD),
                "--baseURL",
                str(FIXTURE),
                "--no-config",
                "--manifest",
                str(manifest),
                "--dry-run",
            )
            payload = json.loads(proc.stdout)
            labels = [item["label"] for item in payload["sections"]]
            self.assertEqual(labels.count("README.md"), 1)

    def test_dry_run_allows_unavailable_explicit_engine(self):
        proc = self.run_cmd(
            str(BUILD),
            "--baseURL",
            str(FIXTURE),
            "--ALL",
            "--no-config",
            "--dry-run",
            "--pdf-engine",
            "does-not-exist",
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["build"]["pdf_engine"], "does-not-exist")

    def test_csv_report_uses_stable_columns(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            report = Path(tmpdir) / "report.csv"
            papyrai.append_report(
                report,
                {
                    "status": "skipped",
                    "url": "https://example.com/one",
                    "outfile": "/tmp/one.pdf",
                    "title": "One",
                    "reason": "resume-existing-output",
                },
            )
            papyrai.append_report(
                report,
                {
                    "status": "success",
                    "url": "https://example.com/two",
                    "outfile": "/tmp/two.pdf",
                    "title": "Two",
                    "elapsed_seconds": 1.2,
                    "sections": 2,
                },
            )
            with report.open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
                self.assertEqual(list(rows[0].keys()), papyrai.REPORT_FIELDS)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["reason"], "resume-existing-output")
            self.assertEqual(rows[1]["status"], "success")
            self.assertEqual(rows[1]["elapsed_seconds"], "1.2")

    @unittest.skipIf(papyrai.BeautifulSoup is None, "beautifulsoup4 is not installed")
    def test_html_parser_falls_back_without_lxml(self):
        html = "<html><head><title>Fallback</title></head><body><main><p>Hello</p></main></body></html>"
        with mock.patch.object(papyrai, "HAS_LXML", False):
            metadata = papyrai.extract_html_metadata(html, "https://example.com")
            body = papyrai.extract_main_html(html)
        self.assertEqual(metadata["title"], "Fallback")
        self.assertIn("Hello", body)

    def test_lua_filter_keeps_raw_html_images_when_remote_allowed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lua_path = Path(tmpdir) / "filter.lua"
            papyrai.write_lua_filter(lua_path, [Path(tmpdir)], no_images=False, allow_remote=True)
            lua = lua_path.read_text(encoding="utf-8")
            self.assertIn("and not allow_remote", lua)

    def test_batch_fail_fast_finishes_inflight_tasks_without_submitting_new_ones(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            report = Path(tmpdir) / "report.jsonl"
            outdir = Path(tmpdir) / "out"
            config = {
                "build": {
                    "base_url": str(FIXTURE),
                    "pdf_engine": "wkhtmltopdf",
                },
                "batch": {
                    "sitemap": "ignored.xml",
                    "outdir": str(outdir),
                    "jobs": 2,
                    "fail_fast": True,
                    "report": str(report),
                },
            }
            urls = [
                "https://example.com/one",
                "https://example.com/two",
                "https://example.com/three",
            ]
            started: list[str] = []

            def fake_fetch_sitemap_source(_sitemap, temp_dir):
                path = Path(temp_dir) / "sitemap.xml"
                path.write_text("<xml/>", encoding="utf-8")
                return path

            def fake_parse_sitemap_bytes(_data, *, limit=None):
                return urls[:limit] if limit is not None else urls

            def fake_filename_from_url(url, _cache_dir, _debug):
                return url.rsplit("/", 1)[-1], url

            def fake_build_document(job_config, quiet=True):
                url = next(item["url"] for item in job_config["sections"] if item["type"] == "url")
                started.append(url)
                if url.endswith("/one"):
                    raise RuntimeError("boom")
                time.sleep(0.15)
                return {"sections": [1, 2]}

            with mock.patch.object(papyrai, "fetch_sitemap_source", side_effect=fake_fetch_sitemap_source), \
                 mock.patch.object(papyrai, "parse_sitemap_bytes", side_effect=fake_parse_sitemap_bytes), \
                 mock.patch.object(papyrai, "filename_from_url", side_effect=fake_filename_from_url), \
                 mock.patch.object(papyrai, "build_document", side_effect=fake_build_document):
                with self.assertRaises(SystemExit):
                    papyrai.run_batch(config)

            self.assertNotIn("https://example.com/three", started)
            records = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines() if line.strip()]
            statuses = [record["status"] for record in records]
            self.assertIn("failed", statuses)
            self.assertIn("success", statuses)

    @unittest.skipUnless(HAS_WKHTMLTOPDF, "wkhtmltopdf is required for integration tests")
    def test_build_pdf_with_manifest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            manifest = Path(tmpdir) / "manifest.yml"
            manifest.write_text(
                textwrap.dedent(
                    """
                    sections:
                      - type: intro
                        text: "Custom intro"
                      - type: file
                        path: README.md
                      - type: file
                        path: docs/usage.md
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            outfile = Path(tmpdir) / "fixture.pdf"
            self.run_cmd(
                str(BUILD),
                "--baseURL",
                str(FIXTURE),
                "--config",
                str(FIXTURE / "papyrai.yml"),
                "--manifest",
                str(manifest),
                "--pdf-engine",
                "wkhtmltopdf",
                str(outfile),
            )
            self.assertTrue(outfile.exists())
            self.assertGreater(outfile.stat().st_size, 0)

    @unittest.skipUnless(HAS_WKHTMLTOPDF, "wkhtmltopdf is required for integration tests")
    def test_batch_resume_and_report(self):
        with local_server(SITE) as base_url, tempfile.TemporaryDirectory() as tmpdir:
            sitemap = Path(tmpdir) / "sitemap.xml"
            sitemap.write_text(
                textwrap.dedent(
                    f"""
                    <?xml version="1.0" encoding="UTF-8"?>
                    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
                      <url><loc>{base_url}/page-one.html</loc></url>
                      <url><loc>{base_url}/nested/page-two.html</loc></url>
                    </urlset>
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            outdir = Path(tmpdir) / "exports"
            report = Path(tmpdir) / "report.jsonl"
            self.run_cmd(
                str(BATCH),
                "--sitemap",
                str(sitemap),
                "--outdir",
                str(outdir),
                "--jobs",
                "2",
                "--report",
                str(report),
                "--pdf-engine",
                "wkhtmltopdf",
            )
            pdfs = sorted(outdir.rglob("*.pdf"))
            self.assertEqual(len(pdfs), 2)
            self.run_cmd(
                str(BATCH),
                "--sitemap",
                str(sitemap),
                "--outdir",
                str(outdir),
                "--jobs",
                "2",
                "--report",
                str(report),
                "--resume",
                "--pdf-engine",
                "wkhtmltopdf",
            )
            records = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines() if line.strip()]
            statuses = {record["status"] for record in records}
            self.assertIn("success", statuses)
            self.assertIn("skipped", statuses)


if __name__ == "__main__":
    unittest.main()
