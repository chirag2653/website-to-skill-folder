"""Tests for page-count accounting and dead-page deletion (stdlib unittest).

Covers two bugs:

  1. assemble_pages()["total"] summed the added/updated/unchanged counters, which
     counts page *records processed* -- not page *files on disk*. Pages held back by
     the deletion debounce exist as files but never appear in `pages`, so the count
     understated the skill (observed: reported 272, actual 281). That number reaches
     SKILL.md and the commit message, and gates the page_count == 0 wipeout guard.

  2. A URL that is still in the sitemap but serves a 404 was unreachable by every
     cleanup path: drop_error_pages kept it out of `pages` (so assembly never
     rewrote it) while the map still listed it (so the map-absence debounce never
     considered it). Its stale file survived forever.

Run from anywhere:
    python -m unittest discover -s skills/website-to-skill-folder/scripts/tests
"""
import os
import sys
import tempfile
import shutil
import unittest

_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
sys.dont_write_bytecode = True
import pipeline  # noqa: E402


_LONG_SUMMARY = "A summary of the page content that is long enough to wrap. " * 3


def _page(url, title="T", description="d", summary=_LONG_SUMMARY, markdown="# Body\n\ntext"):
    return {
        "metadata": {"sourceURL": url, "title": title, "description": description},
        "json": {"summary": summary},
        "markdown": markdown,
    }


def _err_page(url):
    """A soft-404 shaped the way is_error_page() recognises."""
    return _page(url, title="Page Not Found", markdown="# 404 Page Not Found\n\nNothing here.")


class PageCountIsFilesOnDisk(unittest.TestCase):
    """Bug 1: total must be the page files present, not the records processed."""

    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_total_counts_untouched_files_on_disk(self):
        # First run writes two pages.
        pipeline.assemble_pages(
            [_page("https://example.com/a"), _page("https://example.com/b")], self.d
        )

        # Second run only knows about one of them (the other is, say, awaiting the
        # deletion debounce). Its file is still on disk and still part of the skill.
        result = pipeline.assemble_pages([_page("https://example.com/a")], self.d)

        on_disk = len([f for f in os.listdir(self.d) if f.endswith(".md")])
        self.assertEqual(on_disk, 2)
        self.assertEqual(result["total"], 2, "total must reflect files on disk")
        self.assertEqual(result["unchanged"], 1)
        self.assertEqual(result["added"], 0)
        self.assertEqual(result["retained"], 1, "the untouched file must be reported")

    def test_total_still_matches_breakdown_when_nothing_retained(self):
        result = pipeline.assemble_pages(
            [_page("https://example.com/a"), _page("https://example.com/b")], self.d
        )
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["retained"], 0)
        self.assertEqual(
            result["total"], result["added"] + result["updated"] + result["unchanged"]
        )

    def test_empty_folder_totals_zero(self):
        # The page_count == 0 wipeout guard depends on this being an honest zero.
        self.assertEqual(pipeline.assemble_pages([], self.d)["total"], 0)


class DeadButMappedPagesAreDebouncedThenDeleted(unittest.TestCase):
    """Bug 2: a 404 that is still in the sitemap must reach the deletion threshold."""

    def setUp(self):
        self.work = tempfile.mkdtemp()
        self.workspace = os.path.join(self.work, "dev", "_workspace")
        self.pages = os.path.join(self.work, "skill", "pages")
        os.makedirs(self.workspace, exist_ok=True)
        os.makedirs(self.pages, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.work, ignore_errors=True)

    def _run(self, state, mapped, absent, error_urls):
        return pipeline.apply_page_deletions(
            state,
            self.workspace,
            self.work,
            self.pages,
            {"urls": mapped, "deleted_urls": absent},
            error_urls,
        )

    def test_error_page_still_in_map_is_deleted_after_threshold(self):
        dead = "https://example.com/gone"
        alive = "https://example.com/ok"
        pipeline.assemble_pages([_page(alive), _page(dead)], self.pages)
        dead_file = os.path.join(self.pages, pipeline.url_to_slug(dead) + ".md")
        self.assertTrue(os.path.exists(dead_file))

        state = {}
        # The URL never leaves the map -- it just answers 404 every time.
        for run in range(1, pipeline.DELETION_MISS_THRESHOLD + 1):
            deleted = self._run(state, mapped=[alive, dead], absent=[], error_urls=[dead])
            if run < pipeline.DELETION_MISS_THRESHOLD:
                self.assertEqual(deleted, [], f"deleted too early on run {run}")
                self.assertTrue(os.path.exists(dead_file), f"removed too early on run {run}")
                self.assertEqual(
                    state["deletion_candidates"][dead]["consecutive_misses"],
                    run,
                    "counter must advance even though the URL is still in the map",
                )

        self.assertEqual(deleted, [dead])
        self.assertFalse(os.path.exists(dead_file), "dead page file must be removed")
        self.assertTrue(os.path.exists(os.path.join(self.pages, pipeline.url_to_slug(alive) + ".md")))

    def test_transient_404_recovers_without_data_loss(self):
        """A site briefly down 404s real pages. One miss, then it comes back."""
        url = "https://example.com/real"
        pipeline.assemble_pages([_page(url)], self.pages)
        path = os.path.join(self.pages, pipeline.url_to_slug(url) + ".md")

        state = {}
        self._run(state, mapped=[url], absent=[], error_urls=[url])   # blip
        self.assertEqual(state["deletion_candidates"][url]["consecutive_misses"], 1)
        self.assertTrue(os.path.exists(path))

        self._run(state, mapped=[url], absent=[], error_urls=[])      # recovered
        self.assertNotIn(url, state["deletion_candidates"], "counter must reset on recovery")
        self.assertTrue(os.path.exists(path), "a recovered page must never be deleted")

    def test_map_absent_pages_still_debounce_as_before(self):
        """The original behaviour must not regress."""
        url = "https://example.com/dropped"
        pipeline.assemble_pages([_page(url)], self.pages)
        path = os.path.join(self.pages, pipeline.url_to_slug(url) + ".md")

        state = {}
        for _ in range(pipeline.DELETION_MISS_THRESHOLD - 1):
            self.assertEqual(self._run(state, mapped=[], absent=[url], error_urls=[]), [])
            self.assertTrue(os.path.exists(path))
        self.assertEqual(self._run(state, mapped=[], absent=[url], error_urls=[]), [url])
        self.assertFalse(os.path.exists(path))

    def test_counters_persist_to_committed_sidecar(self):
        url = "https://example.com/gone"
        state = {}
        self._run(state, mapped=[url], absent=[], error_urls=[url])
        self.assertEqual(
            pipeline.load_committed_deletion_candidates(self.work)[url]["consecutive_misses"], 1
        )

    def test_error_url_absent_from_map_is_not_double_counted(self):
        """A URL both gone from the map and scraped as an error counts one miss."""
        url = "https://example.com/gone"
        state = {}
        self._run(state, mapped=[], absent=[url], error_urls=[url])
        self.assertEqual(state["deletion_candidates"][url]["consecutive_misses"], 1)


class ErrorPageDetectionIsPure(unittest.TestCase):
    def test_drop_error_pages_does_not_touch_disk(self):
        kept, dropped = pipeline.drop_error_pages(
            [_page("https://example.com/a"), _err_page("https://example.com/dead")]
        )
        self.assertEqual(len(kept), 1)
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0][0], "https://example.com/dead")


if __name__ == "__main__":
    unittest.main(verbosity=2)
