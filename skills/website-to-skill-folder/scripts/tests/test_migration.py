"""Tests for the legacy-layout update migration (stdlib unittest — no extra deps).

Run from anywhere:
    python -m unittest discover -s skills/website-to-skill-folder/scripts/tests
Or:
    python skills/website-to-skill-folder/scripts/tests/test_migration.py
"""
import json
import os
import sys
import tempfile
import shutil
import unittest

# Make the sibling pipeline module importable regardless of CWD.
_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
sys.dont_write_bytecode = True
import pipeline  # noqa: E402


class _Cfg:
    """Minimal stand-in for PipelineInput — only the fields reconcile reads."""

    def __init__(self, skill_name, map_url="https://example.com", limit=100_000,
                 force_refresh=False):
        self.skill_name = skill_name
        self.map_url = map_url
        self.limit = limit
        self.force_refresh = force_refresh


def _page(url, title, description, summary, body=None):
    return {
        "markdown": body if body is not None else f"# {title}\n\nBody for {url}.",
        "metadata": {"sourceURL": url, "title": title,
                     "description": description, "statusCode": 200},
        "json": {"title": title, "description": description, "summary": summary},
    }


_LONG_SUMMARY = (
    "This page covers pricing and cost information including per-unit rates, "
    "fees for treatment areas, financing options, payment plans, and how much "
    "procedures cost, with multiple keyword variations so ripgrep matches many "
    "search terms across the whole document."
)


class FrontmatterRoundTrip(unittest.TestCase):
    def test_reconstruct_reassemble_is_byte_identical(self):
        pages = [
            _page("https://example.com/", "Home", "Homepage of Example", _LONG_SUMMARY),
            _page("https://example.com/about/", "About Us", "About Example", _LONG_SUMMARY),
            _page("https://example.com/pricing/", 'A "quoted" title', "Costs & fees", _LONG_SUMMARY),
        ]
        d1 = tempfile.mkdtemp()
        d2 = tempfile.mkdtemp()
        try:
            pipeline.assemble_pages(pages, d1)
            recon = pipeline.reconstruct_pages_from_files(d1)
            self.assertEqual(len(recon), len(pages))
            pipeline.assemble_pages(recon, d2)
            files1 = sorted(f for f in os.listdir(d1) if f.endswith(".md"))
            files2 = sorted(f for f in os.listdir(d2) if f.endswith(".md"))
            self.assertEqual(files1, files2)
            for f in files1:
                with open(os.path.join(d1, f), encoding="utf-8") as fh:
                    a = fh.read()
                with open(os.path.join(d2, f), encoding="utf-8") as fh:
                    b = fh.read()
                self.assertEqual(a, b, f"{f} not byte-identical after round-trip")
        finally:
            shutil.rmtree(d1, ignore_errors=True)
            shutil.rmtree(d2, ignore_errors=True)

    def test_parse_rejects_non_frontmatter(self):
        self.assertIsNone(pipeline._parse_page_frontmatter("no frontmatter here"))
        self.assertIsNone(pipeline._parse_page_frontmatter("---\ntitle: x\n"))


class LayoutDetection(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work, True)
        self.skill = "example-com-website-search-skill"

    def test_root_layout_detected(self):
        root_pages = os.path.join(self.work, "pages")
        pipeline.assemble_pages([_page("https://example.com/", "H", "d", _LONG_SUMMARY)], root_pages)
        self.assertTrue(pipeline.is_legacy_root_layout(self.work, self.skill))

    def test_nested_layout_not_flagged(self):
        nested = os.path.join(self.work, self.skill, "pages")
        pipeline.assemble_pages([_page("https://example.com/", "H", "d", _LONG_SUMMARY)], nested)
        self.assertFalse(pipeline.is_legacy_root_layout(self.work, self.skill))

    def test_empty_tree_not_flagged(self):
        self.assertFalse(pipeline.is_legacy_root_layout(self.work, self.skill))


class ReconcileLegacyLayout(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work, True)
        self.skill = "example-com-website-search-skill"
        self.workspace = os.path.join(self.work, "dev", "_workspace")
        self.nested_pages = os.path.join(self.work, self.skill, "pages")
        # Build an OLD-layout repo: pages at root, stray root SKILL.md / CLAUDE.md, no cache.
        self.root_pages = os.path.join(self.work, "pages")
        pipeline.assemble_pages([
            _page("https://example.com/", "Home", "Homepage", _LONG_SUMMARY),
            _page("https://example.com/about/", "About", "About page", _LONG_SUMMARY),
        ], self.root_pages)
        for stray in ("SKILL.md", "CLAUDE.md"):
            with open(os.path.join(self.work, stray), "w", encoding="utf-8") as f:
                f.write("stale root doc\n")

    def test_migrates_and_rebuilds_cache(self):
        changed = pipeline.reconcile_legacy_layout(
            _Cfg(self.skill), self.work, self.workspace, self.nested_pages)
        self.assertTrue(changed)
        # pages moved into nested folder, root pages dir gone
        self.assertFalse(os.path.exists(self.root_pages))
        self.assertTrue(os.path.exists(os.path.join(self.nested_pages, "index.md")))
        self.assertTrue(os.path.exists(os.path.join(self.nested_pages, "about.md")))
        # stray root docs removed
        self.assertFalse(os.path.exists(os.path.join(self.work, "SKILL.md")))
        self.assertFalse(os.path.exists(os.path.join(self.work, "CLAUDE.md")))
        # incremental cache rebuilt: map-urls.txt + state.json with 2 reconstructed pages
        with open(os.path.join(self.workspace, "map-urls.txt"), encoding="utf-8") as f:
            urls = [ln.strip() for ln in f if ln.strip()]
        self.assertEqual(set(urls),
                         {"https://example.com/", "https://example.com/about/"})
        state = pipeline.load_state(self.workspace)
        cached = pipeline.load_existing_pages(urls, self.workspace)
        self.assertEqual(len(cached), 2)
        # the batch is marked as reconstructed (not a live scrape)
        self.assertTrue(any(b.get("reconstructed") for b in state["batches"].values()))

    def test_no_full_rescrape_after_migration(self):
        """After reconcile, the 'unchanged' URLs must be seen as already-scraped,
        so an incremental update would NOT re-scrape them."""
        pipeline.reconcile_legacy_layout(
            _Cfg(self.skill), self.work, self.workspace, self.nested_pages)
        urls = ["https://example.com/", "https://example.com/about/"]
        existing = pipeline.load_existing_pages(urls, self.workspace)
        unscraped = pipeline.unscraped_unchanged_urls(urls, existing)
        self.assertEqual(unscraped, [], "reconstructed pages should count as scraped")

    def test_noop_on_current_layout(self):
        # Fresh nested-layout repo — reconcile must do nothing.
        work2 = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work2, True)
        nested = os.path.join(work2, self.skill, "pages")
        pipeline.assemble_pages([_page("https://example.com/", "H", "d", _LONG_SUMMARY)], nested)
        ws2 = os.path.join(work2, "dev", "_workspace")
        changed = pipeline.reconcile_legacy_layout(_Cfg(self.skill), work2, ws2, nested)
        self.assertFalse(changed)
        self.assertFalse(os.path.exists(os.path.join(ws2, "state.json")))

    def test_force_refresh_skips_cache_rebuild(self):
        changed = pipeline.reconcile_legacy_layout(
            _Cfg(self.skill, force_refresh=True), self.work, self.workspace, self.nested_pages)
        self.assertTrue(changed)  # layout still migrated
        self.assertTrue(os.path.exists(os.path.join(self.nested_pages, "index.md")))
        # but no cache rebuilt (a full re-scrape is coming)
        self.assertFalse(os.path.exists(os.path.join(self.workspace, "state.json")))
        self.assertFalse(os.path.exists(os.path.join(self.workspace, "map-urls.txt")))


class RebuildCacheCurrentLayout(unittest.TestCase):
    """The generalized cache rebuild: a repo already in the current nested layout
    but missing its dev/_workspace cache must still get an incremental baseline,
    so an update scrapes only new pages instead of the whole site."""

    def setUp(self):
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work, True)
        self.skill = "example-com-website-search-skill"
        self.workspace = os.path.join(self.work, "dev", "_workspace")
        self.pages = os.path.join(self.work, self.skill, "pages")
        # Current nested layout, committed pages, but NO committed cache.
        pipeline.assemble_pages([
            _page("https://example.com/", "Home", "Homepage", _LONG_SUMMARY),
            _page("https://example.com/about/", "About", "About page", _LONG_SUMMARY),
        ], self.pages)

    def test_rebuilds_cache_without_layout_migration(self):
        # Precondition: reconcile is a no-op here (already current layout).
        self.assertFalse(pipeline.is_legacy_root_layout(self.work, self.skill))
        did = pipeline.rebuild_cache_from_committed_pages(
            _Cfg(self.skill), self.workspace, self.pages)
        self.assertTrue(did)
        with open(os.path.join(self.workspace, "map-urls.txt"), encoding="utf-8") as f:
            urls = [ln.strip() for ln in f if ln.strip()]
        self.assertEqual(set(urls),
                         {"https://example.com/", "https://example.com/about/"})
        # Reconstructed pages count as already-scraped → no re-scrape of unchanged URLs.
        existing = pipeline.load_existing_pages(urls, self.workspace)
        self.assertEqual(len(existing), 2)
        self.assertEqual(pipeline.unscraped_unchanged_urls(urls, existing), [])
        state = pipeline.load_state(self.workspace)
        self.assertTrue(any(b.get("reconstructed") for b in state["batches"].values()))

    def test_only_new_urls_scraped_after_rebuild(self):
        """The whole point: mapping a superset (existing + 1 new) yields exactly the
        new URL to scrape — not the entire site."""
        pipeline.rebuild_cache_from_committed_pages(
            _Cfg(self.skill), self.workspace, self.pages)
        with open(os.path.join(self.workspace, "map-urls.txt"), encoding="utf-8") as f:
            cached = [ln.strip() for ln in f if ln.strip()]
        fresh_map = cached + ["https://example.com/new-page/"]
        cmp = pipeline.compare_maps(fresh_map, cached)
        self.assertEqual(cmp["new"], ["https://example.com/new-page/"])
        self.assertEqual(set(cmp["unchanged"]), set(cached))

    def test_noop_when_cache_exists(self):
        os.makedirs(self.workspace, exist_ok=True)
        with open(os.path.join(self.workspace, "state.json"), "w", encoding="utf-8") as f:
            f.write('{"map": {}, "batches": {}}')
        did = pipeline.rebuild_cache_from_committed_pages(
            _Cfg(self.skill), self.workspace, self.pages)
        self.assertFalse(did)
        self.assertFalse(os.path.exists(os.path.join(self.workspace, "map-urls.txt")))

    def test_noop_on_force_refresh(self):
        did = pipeline.rebuild_cache_from_committed_pages(
            _Cfg(self.skill, force_refresh=True), self.workspace, self.pages)
        self.assertFalse(did)
        self.assertFalse(os.path.exists(os.path.join(self.workspace, "state.json")))

    def test_noop_on_true_first_run(self):
        # No committed pages anywhere → genuine first run, nothing to rebuild from.
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty, True)
        ws = os.path.join(empty, "dev", "_workspace")
        did = pipeline.rebuild_cache_from_committed_pages(
            _Cfg(self.skill), ws, os.path.join(empty, self.skill, "pages"))
        self.assertFalse(did)
        self.assertFalse(os.path.exists(os.path.join(ws, "state.json")))


class DeletionCandidatePersistence(unittest.TestCase):
    """The committed dev/deletion-candidates.json sidecar: debounce counters must
    survive across runs even though each run starts from a fresh clone and many
    repos gitignore dev/_workspace/ (so state.json never reaches GitHub)."""

    def setUp(self):
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_save_load_roundtrip(self):
        candidates = {
            "https://example.com/gone/": {
                "consecutive_misses": 2,
                "first_missing_at": "2026-07-01T00:00:00+00:00",
                "last_missing_at": "2026-07-08T00:00:00+00:00",
            }
        }
        pipeline.save_committed_deletion_candidates(self.work, candidates)
        path = pipeline._deletion_candidates_path(self.work)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(pipeline.load_committed_deletion_candidates(self.work), candidates)

    def test_load_missing_returns_empty(self):
        self.assertEqual(pipeline.load_committed_deletion_candidates(self.work), {})

    def test_load_corrupt_returns_empty(self):
        path = pipeline._deletion_candidates_path(self.work)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertEqual(pipeline.load_committed_deletion_candidates(self.work), {})

    def test_save_empty_removes_file(self):
        pipeline.save_committed_deletion_candidates(
            self.work, {"https://example.com/x/": {"consecutive_misses": 1}})
        pipeline.save_committed_deletion_candidates(self.work, {})
        self.assertFalse(os.path.exists(pipeline._deletion_candidates_path(self.work)))

    def test_counters_survive_fresh_clones_and_reach_threshold(self):
        """Simulate N consecutive runs, each with a BRAND-NEW workspace (as a fresh
        temp clone gives us). Seeding from the committed sidecar must carry the miss
        count forward so the URL is deleted exactly at DELETION_MISS_THRESHOLD —
        previously each run restarted at 0 and deletion never fired."""
        gone = "https://example.com/vanished/"
        active = ["https://example.com/", "https://example.com/about/"]
        threshold = pipeline.DELETION_MISS_THRESHOLD
        deleted_on_run = None
        for run in range(1, threshold + 1):
            state = {"map": {}, "batches": {}}  # fresh workspace every run
            committed = pipeline.load_committed_deletion_candidates(self.work)
            if committed:
                state["deletion_candidates"] = committed
            to_delete = pipeline.update_deletion_candidates(state, [gone], active)
            pipeline.save_committed_deletion_candidates(
                self.work, state.get("deletion_candidates", {}))
            if to_delete:
                deleted_on_run = run
                self.assertEqual(to_delete, [gone])
        self.assertEqual(deleted_on_run, threshold,
                         "URL must be deleted exactly at the miss threshold")
        # Once deleted, the candidate is dropped — sidecar should be gone too.
        self.assertFalse(os.path.exists(pipeline._deletion_candidates_path(self.work)))

    def test_returned_url_clears_persisted_counter(self):
        """A URL that comes back after a transient miss must have its persisted
        counter cleared, not resume climbing toward deletion."""
        flaky = "https://example.com/flaky/"
        state = {"map": {}, "batches": {}}
        pipeline.update_deletion_candidates(state, [flaky], [])
        pipeline.save_committed_deletion_candidates(self.work, state["deletion_candidates"])
        # Next run: URL is back in the active map.
        state2 = {"map": {}, "batches": {},
                  "deletion_candidates": pipeline.load_committed_deletion_candidates(self.work)}
        to_delete = pipeline.update_deletion_candidates(state2, [], [flaky])
        pipeline.save_committed_deletion_candidates(
            self.work, state2.get("deletion_candidates", {}))
        self.assertEqual(to_delete, [])
        self.assertEqual(pipeline.load_committed_deletion_candidates(self.work), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
