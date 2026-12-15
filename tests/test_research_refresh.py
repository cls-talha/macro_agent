import json
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch

from macro_agent import research_publishers as publishers
from macro_agent import weekly
from macro_agent.collectors import indexed_research
from macro_agent.store import Store


class ResearchRefreshTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.folder = Path(self.directory.name)
        self.store = Store(memory=True)
        self.addCleanup(self.store.db.close)

    def test_bnz_report_patterns(self):
        page = b"""<a href="/assets/20261207_BNZMO.pdf?abc">Download PDF</a>
                   <a href="/assets/BNZMO_20261214.pdf">Download PDF</a>
                   <a href="/assets/20261214_other.pdf">Different report</a>"""
        rows = list(publishers.reports("BNZ", date(2026, 12, 7), date(2026, 12, 14), lambda _: page))
        self.assertEqual([row[0].day for row in rows], [7, 14])

    def test_pdf_cache_skips_duplicate_transfers_and_indexing_and_recovers_on_failure(self):
        url = publishers.TD + "/issue.pdf"
        day = date(2026, 12, 11)
        source = Path(__file__).resolve().parents[1] / "output/pdf/macro-agent-interview-guide.pdf"
        def ingest():
            return self.store.ingest("TD", lambda: weekly.bank_research("TD", self.folder, self.store))
        with patch.object(weekly, "now", return_value=datetime(2026, 12, 14, tzinfo=timezone.utc)), \
                patch.object(weekly, "reports", return_value=[(day, "Weekly Bottom Line", url)]), \
                patch.object(weekly, "fetch", return_value=source.read_bytes()) as fetch:
            with patch.object(self.store, "put", side_effect=ValueError("interrupted")):
                self.assertIn("interrupted", ingest()[1])
            self.assertEqual(self.store.sql("select count(*) from research_index").fetchone()[0], 0)
            count, error = ingest()
            self.assertFalse(error)
            self.assertGreater(count, 0)
            with patch("macro_agent.collectors.research", side_effect=AssertionError("Parsed twice")):
                self.assertEqual(ingest(), (0, ""))
                pdf, = self.folder.glob("*.pdf")
                self.assertEqual(list(indexed_research(pdf, self.store)), [])
            self.assertEqual(self.store.sql("select count(*) from items").fetchone()[0], count)
            fetch.assert_called_once_with(url)

    def test_new_issue_is_detected_after_cache_hit(self):
        url = publishers.NATIONAL_PDF
        path = self.folder / f"{publishers.NATIONAL}-2026-12-04-{weekly.uid(url)[:10]}.pdf"
        path.write_bytes(b"prior edition")
        path.with_suffix(".json").write_text(json.dumps({
            "published_at": "2026-12-04", "etag": '"v1"'
        }))
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 200
        response.headers = {"ETag": '"v2"'}
        response.content = b"new edition"
        with patch.object(weekly.requests, "get", return_value=response), patch.object(weekly, "PdfReader") as reader:
            reader.return_value.pages = [MagicMock()]
            reader.return_value.pages[0].extract_text.return_value = "Weekly Economic Watch December 11, 2026"
            day, content, validators = weekly.rolling_issue(publishers.NATIONAL, self.folder, url, "Weekly Economic Watch")
        self.assertEqual((day, content, validators["etag"]), (date(2026, 12, 11), b"new edition", '"v2"'))
        self.assertEqual(path.read_bytes(), b"prior edition")

    def test_rolling_pdf_reuses_validated_copy(self):
        url = publishers.NATIONAL_PDF
        path = self.folder / f"NBC-2026-12-11-{weekly.uid(url)[:10]}.pdf"
        path.write_bytes(b"cached PDF")
        path.with_suffix(".json").write_text(json.dumps({
            "published_at": "2026-12-11", "etag": '"v1"'
        }))
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 304
        with patch.object(weekly.requests, "get", return_value=response) as get:
            day, data, _ = weekly.rolling_issue("NBC", self.folder, url, "Weekly Economic Watch")
        self.assertEqual(day, date(2026, 12, 11))
        self.assertIsNone(data)
        self.assertEqual(get.call_args.kwargs["headers"], {"If-None-Match": '"v1"'})

    def test_failed_bank_does_not_block_next_publisher(self):
        config = {"research_dir": str(self.folder)}
        def unavailable():
            raise TimeoutError("publisher timed out")
        with patch.object(weekly, "weekly_sources", return_value=[
                ("BNZ", unavailable), ("TD", lambda: [])]), \
                patch("macro_agent.releases.archive", return_value=(0, 0)):
            self.assertEqual(weekly.refresh_sources(self.store, config, progress=lambda _: None), ["BNZ"])
        self.assertEqual(self.store.sql("select error from health where source='TD'").fetchone(), ("",))
