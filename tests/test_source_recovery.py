from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import requests
from macro_agent import rbnz_conference as nz, weekly
from macro_agent.evidence import Item
from macro_agent.releases import archive
from macro_agent.research_publishers import reports
from macro_agent.store import Store


MEETING = datetime(2026, 12, 9, tzinfo=timezone.utc)
PAGE = """Last updated: 10 December 2026
## Monetary Policy Statement
## 2026
Video transcript
##### Introductory statement by Assistant Governor
Welcome to the December Monetary Policy Statement.
##### Media questions
Media:
What informed the decision?
Governor:
We reviewed the data.
##### Introductory statement by Governor
Previous meeting remarks.
"""


class SourceRecoveryTests(TestCase):
    def test_transcript_boundaries_and_stale_month(self):
        transcript = nz.parse(PAGE, MEETING, True)
        self.assertIn("What informed the decision?", transcript.body)
        self.assertNotIn("Previous meeting", transcript.body)
        for invalid in (PAGE.replace("December Monetary", "August Monetary"),
                        PAGE.replace("## 2026", "## 2025"), PAGE.replace("Media questions", "End")):
            with self.assertRaises(ValueError):
                nz.parse(invalid, MEETING)

    def test_forbidden_uses_only_one_indexed_lookup_for_archived_meeting(self):
        db = Store(memory=True)
        self.addCleanup(db.db.close)
        db.put(Item(id="policy", kind="news", currencies=["NZD"], source=weekly.RBNZ,
                    title="Monetary Policy Statement December 2026", published_at=MEETING))
        db.db.commit()
        with TemporaryDirectory() as folder, patch("os.environ", {"EXA_API_KEY": "test"}), \
                patch.object(nz, "download", side_effect=requests.HTTPError("403")) as direct, \
                patch.object(nz, "indexed_copy", return_value=[nz.parse(PAGE, MEETING, True)]) as paid:
            collect = lambda: nz.collect(db, {"research_dir": folder})
            self.assertEqual(db.ingest(nz.SOURCE, collect), (1, ""))
            self.assertEqual(db.ingest(nz.SOURCE, collect), (0, ""))
            self.assertEqual((direct.call_count, paid.call_count), (1, 1))

    def test_indexed_release_provenance_is_retained(self):
        db = Store(memory=True)
        self.addCleanup(db.db.close)
        body = "Indexed publisher text (Exa):\n" + "Verified original publisher text. " * 10
        db.put(Item(id="release", kind="news", currencies=["NZD"], source=weekly.RBNZ,
                    title="Monetary policy statement", url="https://www.rbnz.govt.nz/news/test",
                    published_at=MEETING, body=body))
        with patch("macro_agent.releases.download", side_effect=AssertionError("redundant download")):
            self.assertEqual(archive(db), (1, 0))
            self.assertEqual(archive(db), (0, 0))
        self.assertEqual(db.sql("select body from release_text").fetchone()[0], body)

    def test_citi_fallback_checks_actual_cover_date(self):
        with TemporaryDirectory() as folder, patch.object(weekly, "now", return_value=MEETING), \
                patch.object(weekly, "rolling_issue", return_value=(date(2026, 11, 17), None, {})), \
                patch.object(weekly, "fetch", return_value=b"%PDF-test") as fetch, \
                patch.object(weekly, "PdfReader") as reader, patch.object(weekly, "indexed_research", return_value=[]):
            reader.return_value.pages = [reader.return_value]
            reader.return_value.extract_text.return_value = "Weekly Bulletin\nDECEMBER 8, 2026"
            list(weekly.bank_research("Citigroup", Path(folder)))
            self.assertEqual(len(list(Path(folder).glob("*.pdf"))), 1)
            self.assertIn("20261208_CIO_Bulletin.pdf", fetch.call_args.args[0])

    def test_bnz_checks_direct_pdf_when_index_times_out(self):
        with patch("macro_agent.research_publishers.activity"):
            results = list(reports("BNZ", date(2026, 12, 7), date(2026, 12, 15),
                                   lambda url: (_ for _ in ()).throw(requests.Timeout())))
        self.assertEqual([r[0].day for r in results], [14, 7])
        self.assertTrue(all(r[2].startswith("https://www.bnz.co.nz/assets/") for r in results))
