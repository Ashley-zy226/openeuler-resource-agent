"""Checks for the offline entry points and the worked example in the source guide."""

import contextlib
import io
import re
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import verify
from agent import copilot
from agent.ablation import choose
from agent.integration import ROOT, closed_loop
from agent.risk import compare_v4, v4_guards
from agent.studio import available_server


class Submission(unittest.TestCase):
    def test_quick_walkthrough_offline(self):
        output = io.StringIO()
        with (
            patch(
                "socket.create_connection", side_effect=AssertionError("offline only")
            ),
            contextlib.redirect_stdout(output),
        ):
            verify.walkthrough()
        text = output.getvalue()
        for expected in ("27.06%", "1.94%", "simulate", "hold", "1/5", "PASS"):
            self.assertIn(expected, text)

    def test_guide_transitions(self):
        rows = list(closed_loop("block", 2))
        self.assertEqual(rows[15]["intent"]["reason"], "high")
        self.assertEqual(
            [
                (r["window"], r["intent"]["reason"], r["receipt"]["actual"])
                for r in rows
                if r["receipt"]["changed"]
            ],
            [
                (17, "protect", 1000),
                (33, "quiet", 100),
                (47, "protect", 1000),
                (63, "quiet", 100),
            ],
        )

    def test_occupied_port_never_reuses_existing_service(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            occupied = listener.getsockname()[1]
            with (
                patch("agent.studio.history", return_value={}),
                patch("agent.studio.page", return_value="offline"),
                available_server(occupied) as server,
            ):
                self.assertEqual(server.server_address[0], "127.0.0.1")
                self.assertNotEqual(server.server_port, occupied)

    def test_conflicting_exports_fail_before_planning(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(copilot, "session") as session,
        ):
            root = Path(tmp)
            output = root / "plan.json"
            existing = root / "saved.html"
            existing.write_text("original")
            for path in (existing, output, root / "missing" / "plan.html"):
                with (
                    self.subTest(path=path),
                    contextlib.redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as error,
                ):
                    copilot.main(
                        [
                            "前台延迟",
                            "--online",
                            "--out",
                            str(output),
                            "--html",
                            str(path),
                        ]
                    )
                self.assertEqual(error.exception.code, 2)
                self.assertFalse(output.exists())
            self.assertEqual(existing.read_text(), "original")
            session.assert_not_called()

    def test_export_rollback_preserves_other_file(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("agent.monitor.history", return_value={}),
            patch("agent.monitor.page", return_value="new"),
        ):
            output = Path(tmp) / "result.json"
            html = Path(tmp) / "result.html"
            # A second process may create the target after the initial checks.
            copilot.check_destinations(output, html)
            html.write_text("other")
            with self.assertRaises(FileExistsError):
                copilot.save_reports({}, "{}", output, html)
            self.assertFalse(output.exists())
            self.assertEqual(html.read_text(), "other")

    def test_invalid_metrics_cannot_pass_even_with_one_guard_removed(self):
        pairs = compare_v4("block")["pairs"]
        for key, value in (
            ("loss", float("nan")),
            ("p99_drop", float("inf")),
            ("misses", False),
        ):
            bad = [*pairs[:-1], {**pairs[-1], key: value}]
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    v4_guards(bad, 5)
                with self.assertRaises(ValueError):
                    choose(bad, "block", 5, "no_budget")
        with self.assertRaises(ValueError):
            compare_v4("typo")

    def test_published_markdown_links(self):
        # Check exact case even on macOS. Generated local exports cannot satisfy a link.
        published = {
            line.split("  ", 1)[1]
            for line in (ROOT / "SHA256SUMS").read_text(encoding="utf8").splitlines()
        }
        for name in sorted(published):
            if not name.endswith(".md"):
                continue
            doc = ROOT / name
            for link in re.findall(r"\]\(([^)]+)\)", doc.read_text(encoding="utf8")):
                url = urlsplit(link)
                if url.scheme or url.netloc or not url.path:
                    continue
                relative = (
                    (doc.parent / unquote(url.path))
                    .resolve()
                    .relative_to(ROOT)
                    .as_posix()
                )
                with self.subTest(doc=name, link=link):
                    self.assertTrue(
                        relative in published or relative == "SHA256SUMS",
                        f"Unpublished link: {relative}",
                    )
