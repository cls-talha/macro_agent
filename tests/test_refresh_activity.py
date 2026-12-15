import json
import logging
import os
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from macro_agent import weekly
from macro_agent.evidence import Item
from macro_agent.refresh_log import ConsoleFormatter
from macro_agent.store import Store


class CollectionActivityTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.db = Store(memory=True)
        self.addCleanup(self.db.db.close)

    def test_poll_after_cache_hit_collects_new_edition_and_feed_item(self):
        report = Path(__file__).resolve().parents[1] / "output/pdf/macro-agent-interview-guide.pdf"
        config = {"research_dir": str(self.folder)}
        dates = [date(2026, 12, 10)]
        events = []
        def reports(*_):
            return [(d, "Outlook", f"https://bank.example/{d}.pdf") for d in dates]
        def feed():
            return [Item(id=f"news-{d}", kind="news", source="desk", currencies=["USD"], title="Weekly update",
                         published_at=datetime.combine(d, datetime.min.time(), timezone.utc)) for d in dates]
        weekly_feed = [("TD", lambda: weekly.bank_research("TD", self.folder, self.db))]
        desk_feed = [("https://feeds.example/news?token=SECRET", feed)]
        def poll():
            events.clear()
            self.assertEqual(weekly.refresh_sources(self.db, config, include_desk=True, origin="worker",
                                                   on_event=events.append), [])
            self.assertEqual(json.loads(self.db.sql("select events from refresh_activity").fetchone()[0]), events)
        with patch.object(weekly, "reports", reports), patch.object(weekly, "now", return_value=datetime(
                2026, 12, 14, tzinfo=timezone.utc)), patch.object(weekly, "fetch", return_value=report.read_bytes()) as get, \
                patch("macro_agent.collectors.sources", return_value=desk_feed), \
                patch.object(weekly, "weekly_sources", return_value=weekly_feed), \
                patch("macro_agent.releases.archive", return_value=(0, 0)):
            poll()
            self.assertTrue({"CHECK", "FETCH", "INDEX", "SAVED", "DONE"}.issubset({e["stage"] for e in events}))
            poll()
            self.assertEqual(get.call_count, 1)
            self.assertTrue(any(e["stage"] == "SKIP" for e in events))
            dates.append(date(2026, 12, 11))
            poll()
            self.assertEqual(get.call_count, 2)
            self.assertEqual(len(list(self.folder.glob("*.pdf"))), 2)
            self.assertEqual(self.db.sql("select count(*) from items where kind='news'").fetchone()[0], 2)
            self.assertNotIn("SECRET", json.dumps(events))

    def test_corrected_rolling_pdf_is_preserved_then_reused(self):
        url = weekly.publishers.NATIONAL_PDF
        day = date(2026, 12, 11)
        bank = weekly.publishers.NATIONAL
        path = self.folder / f"{bank}-{day}-{weekly.uid(url)[:10]}.pdf"
        path.write_bytes(b"original edition")
        path.with_suffix(".json").write_text(json.dumps({"published_at": day.isoformat()}))
        report = Path(__file__).resolve().parents[1] / "output/pdf/macro-agent-interview-guide.pdf"
        replies = [(day, report.read_bytes(), {"etag": "updated"}), (day, None, {})]
        with patch.object(weekly, "rolling_issue", side_effect=replies), patch.object(weekly, "now",
                  return_value=datetime(2026, 12, 14, tzinfo=timezone.utc)):
            for first in (True, False):
                count, error = self.db.ingest(bank, lambda: weekly.bank_research(bank, self.folder, self.db))
                self.assertFalse(error)
                self.assertEqual(count > 0, first)
            self.assertEqual(len(list(self.folder.glob("*.pdf"))), 2)
            self.assertEqual(weekly.archived_issue(self.folder, bank, url)["revision"], 2)
            self.assertEqual(path.read_bytes(), b"original edition")

    def test_terminal_colors_can_be_disabled(self):
        formatter = ConsoleFormatter("%(stage)s %(message)s")
        rec = logging.makeLogRecord({"stage": "ERROR", "msg": "source failed"})
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            self.assertIn("\033[31m", formatter.format(rec))
            os.environ["NO_COLOR"] = "1"
            self.assertEqual(formatter.format(rec), "ERROR source failed")
