"""
Website-to-Skill Pipeline
==========================
Takes a website URL and produces a skill folder that AI agents can search
using ripgrep. Each page becomes a markdown file with YAML frontmatter.

GitHub is the source of truth. Each run clones the skill repo from the user's
GitHub account into a temp directory, updates it incrementally (scrape new
pages, delete pages that disappeared from the site), pushes the result back,
and installs it via `npx skills add`. The temp directory is removed afterward;
nothing durable lives on the local machine.

Usage:
    python pipeline.py https://csaok.com
    python pipeline.py csaok.com
    python pipeline.py https://csaok.com/about --description "Cosmetic surgery practice"
    python pipeline.py https://csaok.com --skip-scrape    # reassemble from GitHub, no scrape
    python pipeline.py https://csaok.com --force-refresh   # ignore cache, scrape all
    python pipeline.py https://csaok.com --max-pages 100   # limit skill folder to 100 pages
    python pipeline.py https://csaok.com --owner my-org --visibility public

Modes:
    Default (no flags):  Incremental update -- clone, map, compare, scrape only new URLs, push
    --skip-scrape:       Reassemble the skill from the repo's committed cache, then push
    --force-refresh:     Full refresh -- ignore cache, scrape everything

GitHub:
    Owner defaults to the authenticated gh user (gh api user); override with --owner.
    Repo name is skill-folder-{skill_name}. New repos are created private by default
    (prompted unless --visibility / --yes is given). Requires the gh CLI, authenticated.

Input handling:
    The script accepts any of these and resolves to the same domain:
      https://csaok.com            -> domain: csaok.com
      http://csaok.com/about       -> domain: csaok.com
      csaok.com                    -> domain: csaok.com
      www.csaok.com                -> domain: csaok.com (www. stripped)
      blog.example.com             -> domain: blog.example.com (subdomain kept)

    The skill name is derived from domain as: {domain}-website-search-skill
    (e.g. csaok-com-website-search-skill). The GitHub repo is
    skill-folder-{skill_name}. The {domain} variable in skill-md.template uses
    the domain.
"""

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

# Force UTF-8 on stdout/stderr so status lines with em-dashes, arrows, and box-
# drawing characters render correctly (and never crash with UnicodeEncodeError) on
# Windows consoles that default to a legacy code page (cp1252). No-op where stdout
# is already UTF-8 or not reconfigurable (e.g. piped through a non-text wrapper).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

# preflight is a stdlib-only sibling module; keep it importable even when the
# pipeline is launched by absolute path from another directory. Suppress bytecode
# so importing it never leaves a __pycache__ behind in the installed skill dir —
# the installed copy stays read-only, and the only durable artifact is the repo on GitHub.
sys.dont_write_bytecode = True
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import preflight

try:
    import requests
    from pydantic import BaseModel, field_validator
    from tenacity import (
        before_sleep_log,
        retry,
        retry_if_exception,
        stop_after_attempt,
        wait_exponential,
    )
except ImportError as _e:
    sys.stderr.write(
        f"\nERROR: a required Python package is missing ({_e.name}).\n"
        f"  Install the pipeline's dependencies:\n"
        f"    {sys.executable} -m pip install requests pydantic tenacity\n"
        f"  Or run the pre-flight check, which can fix this for you:\n"
        f"    python {os.path.join(_SCRIPT_DIR, 'preflight.py')} --fix\n\n"
    )
    sys.exit(1)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Retry configuration
# ---------------------------------------------------------------------------


def _is_retryable_error(exception: BaseException) -> bool:
    """Return True for transient errors that should be retried.

    Retries on:
      - Network timeouts
      - Connection errors
      - HTTP 429 (rate limit), 500, 502, 503, 504 (server errors)

    Does NOT retry on:
      - HTTP 400, 401, 403, 404 (permanent client errors)
      - HTTP 402 (credits exhausted) -- raised as FirecrawlCreditsExhausted instead
    """
    if isinstance(
        exception,
        (requests.exceptions.Timeout, requests.exceptions.ConnectionError),
    ):
        return True
    if isinstance(exception, requests.exceptions.HTTPError):
        status = exception.response.status_code if exception.response is not None else 0
        return status in (429, 500, 502, 503, 504)
    return False


RETRY_CONFIG = {
    "stop": stop_after_attempt(5),
    "wait": wait_exponential(multiplier=1, min=2, max=60),
    "retry": retry_if_exception(_is_retryable_error),
    "reraise": True,
    "before_sleep": before_sleep_log(logger, logging.WARNING),
}


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------


class PipelineInput(BaseModel):
    """Validates and normalizes the user's input into a clean domain.

    Accepts any URL-like string and resolves it to a domain.
    The domain is the single key that drives everything:
    - Skill name: {domain}-website-search-skill (e.g. csaok-com-website-search-skill)
    - Map API URL (https://{domain})
    - Output directory (output/{skill_name})
    - Workspace directory (_workspace/{domain})
    - Template variables ({domain} and {skill_name} in skill-md.template)

    Subdomain handling (per D6):
    - www.example.com  -> example.com (www. is cosmetic, stripped)
    - blog.example.com -> blog.example.com (different website, kept)
    - docs.stripe.com  -> docs.stripe.com (different website, kept)
    """

    url: str
    description: str = ""
    limit: int = 100_000  # Max discovery (Firecrawl API max, effectively unlimited)
    max_pages: int | None = None  # Max pages to scrape (controls final skill folder size)
    skip_scrape: bool = False
    force_refresh: bool = False
    rebuild: bool = False  # Wipe the page folder + cache and re-scrape the whole site (implies force_refresh)
    allow_mass_deletion: bool = False  # Bypass the mass-deletion circuit breaker (real removal/migration)
    link_discovery: bool = True  # First/force runs backfill discovery from homepage links when the sitemap is thin/missing
    dry_run: bool = False  # Show what would happen without scraping
    yes: bool = False  # Auto-approve cost + visibility prompts (skip interactive confirmation)
    min_credits: int = 0  # Never let a scrape take the key below this balance (0 = no floor)
    owner: str | None = None  # GitHub owner (account/org); auto-derived from gh if None
    visibility: str | None = None  # "public" | "private" | None (prompt; default private)
    no_install: bool = False  # Skip npx skills install after the GitHub push
    work_dir: str | None = None  # Persistent local working dir (temp dir if None)
    keep_temp: bool = False  # Keep the temp working dir after the run (debugging)

    # Resolved fields (set by validators)
    domain: str = ""
    map_url: str = ""
    skill_name: str = ""
    repo_name: str = ""  # GitHub repo name: skill-folder-{skill_name}

    @field_validator("url")
    @classmethod
    def normalize_url(cls, v: str) -> str:
        """Accept any URL-like input and normalize to https://domain.

        Handles real-world input from UI text fields:
        - Strips whitespace, newlines, tabs
        - Strips trailing punctuation (periods, commas)
        - Adds https:// if no scheme (bare domain input)
        - Accepts any scheme (http, ftp, etc.) -- always uses https
        - Rejects multi-word input (natural language)
        - Rejects strings without a valid TLD
        """
        v = v.strip()
        if not v:
            raise ValueError(
                "URL cannot be empty.\n"
                "Pass a website URL or domain, e.g.: https://example.com or example.com"
            )

        # Reject multi-word input (natural language, not a URL)
        # URLs never have unencoded spaces in the domain portion
        if " " in v.split("//")[-1].split("/")[0]:
            raise ValueError(
                f"'{v}' looks like text, not a URL.\n"
                f"Pass just the website URL or domain, e.g.: example.com"
            )

        # Strip trailing punctuation (copy-paste artifacts)
        v = v.rstrip(".,;:!? ")

        # Normalize scheme -- accept any, always use https
        if "://" in v:
            # Replace any scheme with https
            v = "https://" + v.split("://", 1)[1]
        elif not v.startswith(("http://", "https://")):
            v = f"https://{v}"

        parsed = urlparse(v)
        if not parsed.netloc:
            raise ValueError(
                f"Could not parse a domain from '{v}'.\n"
                f"Expected: https://example.com, example.com, or docs.stripe.com"
            )

        # Validate the domain has a TLD (at least one dot)
        netloc_clean = parsed.netloc.split(":")[0]  # strip port for check
        if "." not in netloc_clean:
            raise ValueError(
                f"'{netloc_clean}' is not a valid domain (no TLD).\n"
                f"Expected something like: example.com, docs.stripe.com"
            )

        # Strip trailing dot from domain (DNS root, copy-paste artifact)
        if parsed.netloc.endswith("."):
            v = v.replace(parsed.netloc, parsed.netloc.rstrip("."), 1)

        return v

    @field_validator("limit")
    @classmethod
    def validate_limit(cls, v: int) -> int:
        if v < 1:
            raise ValueError("Limit must be at least 1")
        if v > 100_000:
            raise ValueError("Limit cannot exceed 100,000 (Firecrawl API max)")
        return v

    def model_post_init(self, __context) -> None:
        """Resolve domain and map_url from the validated URL."""
        parsed = urlparse(self.url)
        netloc = parsed.netloc.lower()

        # Strip www. -- it's cosmetic, not a real subdomain
        if netloc.startswith("www."):
            netloc = netloc[4:]

        # Strip port if present (e.g. localhost:3000 during testing)
        if ":" in netloc:
            netloc = netloc.split(":")[0]

        # Strip trailing dot (DNS root notation artifact)
        netloc = netloc.rstrip(".")

        self.domain = netloc
        self.map_url = f"https://{self.domain}"
        self.skill_name = domain_to_skill_name(self.domain)
        self.repo_name = f"skill-folder-{self.skill_name}"

        # --rebuild is "scrape everything from scratch" + a clean page folder, so it
        # subsumes --force-refresh (ignore cache, re-scrape all). Set it here so every
        # downstream force_refresh branch applies without threading a second flag.
        if self.rebuild:
            self.force_refresh = True

        if not self.description:
            self.description = f"a website at {self.domain}."


def _tool_missing(tool: str, hint: str) -> None:
    """Print actionable guidance for a missing required tool and exit cleanly."""
    print(f"\nERROR: {tool} is required but was not found.")
    print(f"  {hint}")
    print(f"\n  For a full environment check and guidance, run:")
    print(f"    python {os.path.join(_SCRIPT_DIR, 'preflight.py')}")
    sys.exit(1)


def parse_args() -> PipelineInput:
    """Parse CLI arguments and return validated PipelineInput."""
    parser = argparse.ArgumentParser(
        description="Convert a website into an AI-searchable skill folder.",
        epilog=(
            "Examples:\n"
            "  python pipeline.py https://csaok.com\n"
            "  python pipeline.py csaok.com\n"
            "  python pipeline.py docs.stripe.com --max-pages 100\n"
            "  python pipeline.py csaok.com --skip-scrape\n"
            "  python pipeline.py csaok.com --force-refresh\n"
            "  python pipeline.py csaok.com --owner my-org --visibility public\n"
            "  python pipeline.py csaok.com --no-install\n"
            "\n"
            "Modes:\n"
            "  Default:          Incremental update (clone, map, compare, scrape new only, push)\n"
            "  --skip-scrape:    Reassemble from the repo's committed cache, then push\n"
            "  --force-refresh:  Ignore cache, scrape everything\n"
            "\n"
            "GitHub (source of truth):\n"
            "  Every run syncs with github.com/{owner}/skill-folder-{skill_name}.\n"
            "  Owner defaults to the authenticated gh user; override with --owner.\n"
            "  New repos are private by default (prompted unless --visibility/--yes).\n"
            "  Requires the gh CLI (https://cli.github.com), authenticated via gh auth login.\n"
            "\n"
            "Subdomain handling:\n"
            "  Domains and subdomains are treated as SEPARATE websites.\n"
            "  example.com and blog.example.com produce two different skill folders.\n"
            "  www. is the only prefix that gets stripped (it's cosmetic, not a real subdomain).\n"
            "\n"
            "  example.com          -> skill: example-com-website-search-skill\n"
            "  www.example.com      -> skill: example-com-website-search-skill (www. stripped)\n"
            "  blog.example.com     -> skill: blog-example-com-website-search-skill\n"
            "  docs.stripe.com      -> skill: docs-stripe-com-website-search-skill\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "url",
        help=(
            "Website URL or domain. Accepts any format: "
            "https://example.com, example.com, or a full page URL. "
            "The domain is extracted and converted to skill name format: "
            "{domain}-website-search-skill."
        ),
    )
    parser.add_argument(
        "--description",
        help="One-line site description for SKILL.md header",
        default="",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=100_000,
        help="Max URLs to discover in map step (default: 100000, effectively unlimited)",
    )
    parser.add_argument(
        "--min-credits",
        type=int,
        default=None,
        help=(
            "Credit floor: stop before the scrape (exit 4) if it would leave the key with fewer "
            "than N credits. Default: env FIRECRAWL_MIN_CREDITS, else 0 (no floor). A shared key "
            "can set a floor so one full re-scrape never drains it."
        ),
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Max pages to scrape and include in skill folder (default: all discovered URLs). Controls final skill folder size. UI-exposable parameter.",
    )
    parser.add_argument(
        "--skip-scrape",
        action="store_true",
        help="Skip map+scrape; reassemble the skill from the repo's committed cache, then push",
    )
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        help="Ignore all cache, scrape everything from scratch",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help=(
            "Full from-scratch rebuild: wipe the existing page folder and local cache, then "
            "re-scrape the ENTIRE site (no incremental comparison). The result is a clean mirror "
            "of the live site. Implies --force-refresh. Slow and uses full Firecrawl credits — "
            "use when you just want a fresh clone without thinking about diffs."
        ),
    )
    parser.add_argument(
        "--allow-mass-deletion",
        action="store_true",
        help=(
            "Bypass the safety guard that blocks deletions when a single map run would "
            "remove >=30%% of known pages (normally a glitch/outage). Use only when a real "
            "mass removal or site migration is expected."
        ),
    )
    parser.add_argument(
        "--no-link-discovery",
        action="store_true",
        help=(
            "Disable the homepage link-discovery fallback. By default, a first/force run "
            "whose sitemap is thin or missing also harvests links from the homepage (nav + "
            "footer) to recover real pages the sitemap omitted (~1 extra credit). Use this to "
            "stick to sitemap-only discovery."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Map the site and show cost estimate, but don't scrape or push. Uses 1 Firecrawl credit for the map step (or 0 if cache exists).",
    )
    parser.add_argument(
        "--yes", "-y",
        action="store_true",
        help="Auto-approve cost and visibility prompts (for scripts/agents). New repos default to private.",
    )
    parser.add_argument(
        "--owner",
        metavar="OWNER",
        help=(
            "GitHub account or org that owns the skill repo. "
            "Defaults to the authenticated gh user (gh api user)."
        ),
    )
    parser.add_argument(
        "--visibility",
        choices=["public", "private"],
        default=None,
        help=(
            "Visibility for a newly created repo. Default: prompt "
            "(or 'private' with --yes). Ignored when the repo already exists."
        ),
    )
    parser.add_argument(
        "--no-install",
        action="store_true",
        help="Skip the `npx skills add` install step after pushing to GitHub.",
    )
    parser.add_argument(
        "--work-dir",
        metavar="PATH",
        help=(
            "Local working directory for the clone/build. Persisted (not deleted). "
            "Default: a temp dir that is removed after the run."
        ),
    )
    parser.add_argument(
        "--keep-temp",
        action="store_true",
        help="Keep the temp working directory after the run (for debugging).",
    )

    args = parser.parse_args()

    # Validate mutually exclusive flags
    if args.skip_scrape and args.force_refresh:
        parser.error("--skip-scrape and --force-refresh are mutually exclusive")
    if args.skip_scrape and args.rebuild:
        parser.error("--skip-scrape and --rebuild are mutually exclusive")
    if args.dry_run and args.skip_scrape:
        parser.error("--dry-run and --skip-scrape are mutually exclusive")

    # Required external tools. Fail gracefully with actionable guidance instead
    # of an argparse usage dump; point at preflight for the full picture.
    if not preflight.git_installed():
        _tool_missing("git", f"Install git: {preflight.install_hint('git')}")
    if not preflight.gh_installed():
        _tool_missing(
            "gh (GitHub CLI)",
            f"Install: {preflight.install_hint('gh')} — then run: gh auth login",
        )

    # npx is needed only when we will install (skipped for --dry-run / --no-install).
    will_install = not args.no_install and not args.dry_run
    if will_install and not preflight.node_available():
        _tool_missing(
            "Node.js / npx",
            f"Install: {preflight.install_hint('node')} — or re-run with --no-install",
        )

    try:
        return PipelineInput(
            url=args.url,
            description=args.description or "",
            limit=args.limit,
            max_pages=args.max_pages,
            skip_scrape=args.skip_scrape,
            force_refresh=args.force_refresh,
            rebuild=args.rebuild,
            allow_mass_deletion=args.allow_mass_deletion,
            link_discovery=not args.no_link_discovery,
            dry_run=args.dry_run,
            yes=args.yes,
            min_credits=resolve_min_credits(args.min_credits),
            owner=args.owner,
            visibility=args.visibility,
            no_install=args.no_install,
            work_dir=args.work_dir,
            keep_temp=args.keep_temp,
        )
    except Exception as e:
        parser.error(str(e))


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

FIRECRAWL_BASE = "https://api.firecrawl.dev"
# Every call goes to the v2 API. Firecrawl retired v1 on 10 Dec 2026 15:00 UTC: since then
# /v1/* (scrape, crawl, batch scrape, map, account) answers HTTP 410 Gone.
FIRECRAWL_API = f"{FIRECRAWL_BASE}/v2"
CREDITS_PER_PAGE = 5      # 1 (scrape) + 4 (json format) per page, Firecrawl billing table
CREDITS_PER_MAP = 1
LOW_CREDIT_WARN = 500     # warn (not stop) when the account has fewer credits than this
EXIT_NO_CREDITS = 4       # exit code when the key is out of credits: swap the key, never top up
CREDS_PATH = os.path.join(
    os.environ.get("APPDATA", ""),
    "firecrawl-cli",
    "credentials.json",
)

BATCH_SIZE = 100          # URLs per batch scrape request
POLL_INTERVAL = 5         # seconds between status checks
MAX_POLL_TIME = 600       # 10 minutes max wait per batch
REQUEST_TIMEOUT = (10, 30)  # (connect_timeout, read_timeout) in seconds
DELETION_MISS_THRESHOLD = 3  # Consecutive map misses before deleting a page file
MAX_DELETION_RATIO = 0.30    # Circuit breaker: if a single map run would remove >= this
                             # fraction of known pages, treat the map as untrusted (a
                             # glitch/outage/parking page, not a real mass deletion), keep
                             # the last-known-good map, and skip deletions this run.
                             # Override a genuine mass removal with --allow-mass-deletion.
MAX_SLUG_LEN = 80         # Max slug length to avoid Windows MAX_PATH (260 char) crashes
LINK_DISCOVERY_MAP_THRESHOLD = 50  # On a first/force run, if the map returns <= this many
                                   # URLs (or the sitemap is missing), also harvest links from
                                   # the homepage and union them in — recovers real pages that
                                   # a thin/broken sitemap omitted (issue #4).
ERROR_PAGE_RATIO_WARN = 0.30       # Quality gate: warn if >= this fraction of scraped pages
                                   # came back as 404/soft-404 (the site's sitemap is likely stale).

# JSON extraction prompt -- tells Firecrawl's LLM what we want (see plan.md D3)
# Optimized for hybrid keyword (ripgrep) + semantic (agent reasoning) search
JSON_PROMPT = (
    "Extract structured metadata from this web page. This metadata will serve "
    "as frontmatter in a reference file that AI agents search through using "
    "ripgrep (literal keyword matching) to find relevant pages.\n\n"
    "IMPORTANT: Return ONLY plain text. Do NOT include any HTML tags, markdown "
    "syntax, or formatting codes in your extracted values. Convert HTML tags "
    "like <br> to spaces or newlines as appropriate.\n\n"
    "The summary field is critical for search quality. It must:\n"
    "1. Describe WHAT INFORMATION IS ON THIS PAGE (content manifest, not recap)\n"
    "2. Be keyword-rich with multiple term variations for ripgrep matching\n"
    "3. Include synonyms, formal/informal terms, and related concepts\n"
    "4. Mention specific searchable terms users might use\n\n"
    "For example, if a page covers 'pricing', the summary should mention "
    "'pricing', 'price', 'cost', 'fees', 'rates', 'how much', 'payment' "
    "so searches for any of these terms will match.\n\n"
    "If a page covers 'rhinoplasty', mention both 'rhinoplasty' and 'nose job'. "
    "If a page covers 'contact', mention 'contact', 'reach', 'phone', 'email', "
    "'address', 'get in touch', 'location'.\n\n"
    "Use 3-5 sentences. Be specific about topics, data points, and unique "
    "content. An AI agent reading only the summary should be able to decide "
    "whether this page is relevant to their search query.\n\n"
    "GOOD summary (content manifest, keyword-rich):\n"
    "\"This page provides pricing and cost information for Botox treatments, "
    "including per-unit rates, fees for different treatment areas (forehead, "
    "crow's feet, frown lines), and financing options. Covers payment plans, "
    "insurance considerations, and consultation costs. Mentions price ranges, "
    "how much Botox costs, and what affects the total fee.\"\n\n"
    "BAD summary (vague recap, no keywords):\n"
    "\"This page talks about one of the services offered by the clinic. It has "
    "some details about what patients can expect and information about getting "
    "started with the process.\""
)

JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {
            "type": "string",
            "description": "The page title, clean and concise (without the site name suffix). Plain text only - no HTML tags or markdown.",
        },
        "description": {
            "type": "string",
            "description": "A concise 1-2 sentence description of what this page is. Plain text only - no HTML tags or markdown.",
        },
        "summary": {
            "type": "string",
            "description": (
                "A 3-5 sentence content manifest optimized for keyword search. "
                "Describe what information this page contains, using multiple "
                "term variations (synonyms, formal/informal, related concepts) "
                "so ripgrep searches will match. For example, mention 'pricing' "
                "AND 'cost' AND 'fees', 'contact' AND 'phone' AND 'email', "
                "'procedure' AND 'treatment' AND 'service'. Include specific "
                "topics, data points, and unique content. This enables both "
                "keyword matching (ripgrep) and semantic understanding (agent reasoning). "
                "Plain text only - no HTML tags or markdown syntax."
            ),
        },
    },
    "required": ["title", "description", "summary"],
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------



def os_user_key(name: str = "FIRECRAWL_API_KEY") -> str | None:
    """The current Windows User-level value of `name` (HKCU\\Environment), or None.

    A process inherits its environment from whatever started it. Desktop apps and long-lived
    agent sessions run for days, so a key swapped at the OS level never reaches them: the
    inherited value is stale (out of credits) while the OS value is fresh. So on Windows the
    OS value wins; elsewhere (Linux, macOS, cloud containers) it returns None.
    """
    if sys.platform != "win32":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            val, _ = winreg.QueryValueEx(k, name)
        return (str(val) or "").strip() or None
    except OSError:
        return None


def get_api_key() -> str:
    """Read Firecrawl API key with multi-source fallback.

    Priority order:
    1. Windows User environment variable FIRECRAWL_API_KEY (read live from the registry,
       so a swapped key is picked up without restarting the app that started this run)
    2. FIRECRAWL_API_KEY environment variable (inherited; the source everywhere else)
    3. .env.local file next to this script
    4. Firecrawl CLI credentials file (for compatibility)

    The key's value is never printed.

    Returns:
        API key string

    Raises:
        SystemExit if no key found
    """
    # Priority 1: the OS User value (Windows only)
    os_key = os_user_key()
    if os_key:
        inherited = (os.environ.get("FIRECRAWL_API_KEY") or "").strip()
        if inherited and inherited != os_key:
            print("  Firecrawl key: using the Windows User variable (the inherited value was stale)")
        os.environ["FIRECRAWL_API_KEY"] = os_key  # child processes get the fresh key too
        return os_key

    # Priority 2: Environment variable
    api_key = os.environ.get("FIRECRAWL_API_KEY")
    if api_key and api_key.strip():
        return api_key.strip()
    # Priority 3: .env.local file next to this script
    script_dir = Path(__file__).parent
    env_local_path = script_dir / ".env.local"
    if env_local_path.exists():
        try:
            with open(env_local_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        if "=" in line:
                            key, value = line.split("=", 1)
                            key = key.strip()
                            value = value.strip().strip('"').strip("'")
                            if key == "FIRECRAWL_API_KEY" and value:
                                return value
        except (OSError, ValueError) as e:
            logger.warning(f"Could not read .env.local: {e}")
    
    # Priority 4: Firecrawl CLI credentials file (fallback for compatibility)
    if os.path.exists(CREDS_PATH):
        try:
            with open(CREDS_PATH, encoding="utf-8") as f:
                creds = json.load(f)
            key = creds.get("apiKey") or creds.get("api_key") or creds.get("key")
            if key and key.strip():
                return key.strip()
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(f"Could not read CLI credentials: {e}")
    
    # No key found
    print("ERROR: Firecrawl API key not found.")
    print("\nPlease provide the API key using one of these methods:")
    print("  1. Set environment variable: FIRECRAWL_API_KEY=your_key")
    print(f"  2. Create .env.local file with: FIRECRAWL_API_KEY=your_key")
    print(f"  3. Run `firecrawl login` (stores key at {CREDS_PATH})")
    sys.exit(1)


class FirecrawlCreditsExhausted(RuntimeError):
    """Firecrawl answered 402 Payment Required: the key has no credits left."""


def _raise_for_status(resp) -> None:
    """resp.raise_for_status(), but a 402 becomes FirecrawlCreditsExhausted (never retried)."""
    if resp.status_code == 402:
        raise FirecrawlCreditsExhausted(
            f"Firecrawl 402 Payment Required on {resp.request.method if resp.request else ''} "
            f"{resp.url}: the API key is out of credits"
        )
    resp.raise_for_status()


def print_no_credits(remaining=None, needed=None) -> None:
    """The one message a person sees when the run stops for credits."""
    print("\n" + "=" * 60)
    print("STOPPED: Firecrawl credits are exhausted or too low for this run")
    print("=" * 60)
    if remaining is not None:
        print(f"  Remaining credits: {remaining}")
    if needed is not None:
        print(f"  Needed (estimate): ~{needed}")
    print("  Nothing was bought and nothing was topped up.")
    print("  Fix: put a Firecrawl key that has credits in FIRECRAWL_API_KEY")
    print("       (on Windows: the User environment variable), then re-run the same command.")
    print("       Completed batches are cached, so the re-run resumes where this one stopped.")


@retry(**RETRY_CONFIG)
def _credit_usage_api_call(api_key: str) -> "requests.Response":
    resp = requests.get(
        f"{FIRECRAWL_API}/team/credit-usage",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=REQUEST_TIMEOUT,
    )
    if resp.status_code >= 500 or resp.status_code == 429:
        resp.raise_for_status()  # retried
    return resp


def get_remaining_credits(api_key: str) -> dict:
    """GET /v2/team/credit-usage (free). Returns
    {"status": "ok"|"invalid-key"|"no-credits"|"unknown", "remaining": int|None,
     "plan": int|None, "period_end": str|None, "error": str}.
    """
    out = {"status": "unknown", "remaining": None, "plan": None, "period_end": None, "error": ""}
    try:
        resp = _credit_usage_api_call(api_key)
    except Exception as e:  # network or 5xx after retries: don't block the run on it
        out["error"] = str(e)[:200]
        return out
    if resp.status_code == 401:
        out["status"] = "invalid-key"
        return out
    if resp.status_code == 402:
        out["status"] = "no-credits"
        out["remaining"] = 0
        return out
    if resp.status_code != 200:
        out["error"] = f"HTTP {resp.status_code}: {resp.text[:200]}"
        return out
    try:
        data = (resp.json() or {}).get("data") or {}
    except ValueError:
        out["error"] = "credit-usage response was not JSON"
        return out
    rem = data.get("remainingCredits", data.get("remaining_credits"))
    try:
        out["remaining"] = int(rem) if rem is not None else None
    except (TypeError, ValueError):
        out["remaining"] = None
    out["plan"] = data.get("planCredits")
    out["period_end"] = data.get("billingPeriodEnd")
    if out["remaining"] is None:
        out["error"] = "credit-usage response had no remainingCredits"
    else:
        out["status"] = "ok" if out["remaining"] > 0 else "no-credits"
    return out


def validate_api_key(api_key: str) -> dict:
    """Preflight before any credit is spent: the key works and has credits left.

    Uses GET /v2/team/credit-usage, which costs nothing. Exits 1 on an invalid key and
    EXIT_NO_CREDITS (4) when the account is out of credits. Returns the credit info.
    """
    if not api_key.startswith("fc-"):
        logger.warning(
            "API key doesn't start with 'fc-' — Firecrawl keys typically do. "
            "Proceeding anyway, but if you get auth errors, double-check your key."
        )

    info = get_remaining_credits(api_key)
    if info["status"] == "invalid-key":
        print("ERROR: Firecrawl API key is invalid (401 Unauthorized).")
        print("Please check your key and try again.")
        print("Get a free key at https://firecrawl.dev")
        sys.exit(1)
    if info["status"] == "no-credits":
        print_no_credits(remaining=info["remaining"])
        sys.exit(EXIT_NO_CREDITS)
    if info["status"] == "ok":
        rem = info["remaining"]
        extra = f" of {info['plan']} this period" if info.get("plan") else ""
        print(f"  Firecrawl credits remaining: {rem}{extra}")
        if rem < LOW_CREDIT_WARN:
            print(f"  [CREDITS] Low: fewer than {LOW_CREDIT_WARN} credits left. "
                  f"A big site may not fit; swap the key if this run stops.")
    else:
        logger.warning(f"Could not read Firecrawl credits ({info['error']}). Proceeding anyway.")
    return info


def resolve_min_credits(cli_value) -> int:
    """The credit floor: --min-credits wins, then env FIRECRAWL_MIN_CREDITS, else 0 (no floor)."""
    if cli_value is not None:
        raw = cli_value
    else:
        raw = os.environ.get("FIRECRAWL_MIN_CREDITS", "").strip() or 0
    try:
        val = int(raw)
    except (TypeError, ValueError):
        raise SystemExit(f"ERROR: FIRECRAWL_MIN_CREDITS must be a whole number, got {raw!r}")
    if val < 0:
        raise SystemExit(f"ERROR: the credit floor can't be negative, got {val}")
    return val


def credit_verdict(remaining, needed: int, min_credits: int = 0) -> str:
    """'ok', 'short' (can't pay for this run) or 'floor' (would cross the floor). None = unknown: 'ok'."""
    if remaining is None:
        return "ok"
    if remaining < needed:
        return "short"
    if min_credits and remaining - needed < min_credits:
        return "floor"
    return "ok"


def cost_line(pages: int, full: bool, remaining=None) -> str:
    """One honest line: how many pages, which kind of run, what it costs, what is left after."""
    cost = pages * CREDITS_PER_PAGE
    kind = "full re-scrape" if full else "incremental"
    line = f"  Scraping {_plural(pages, 'page')} ({kind}), about {cost} credits"
    if remaining is not None:
        line += f"; about {remaining - cost} left after (now {remaining})"
    return line


def require_credits(api_key: str, needed: int, min_credits: int = 0,
                    pages: int | None = None, full: bool = False) -> None:
    """Stop (exit 4) before the scrape when the key can't pay for it, or when paying would
    take it below the floor (min_credits).

    Re-reads the balance right before spending, since other runs may share the key.
    An unknown balance never blocks the run; a 402 mid-run is still caught.
    """
    info = get_remaining_credits(api_key)
    remaining = info["remaining"] if info["status"] in ("ok", "no-credits") else None
    if pages is not None:
        print(cost_line(pages, full, remaining))
    verdict = "short" if info["status"] == "no-credits" else credit_verdict(remaining, needed, min_credits)
    if verdict == "short":
        print_no_credits(remaining=remaining, needed=needed)
        sys.exit(EXIT_NO_CREDITS)
    if verdict == "floor":
        print_floor_stop(remaining, needed, min_credits)
        sys.exit(EXIT_NO_CREDITS)


def print_floor_stop(remaining: int, needed: int, min_credits: int) -> None:
    print("\n" + "=" * 60)
    print("STOPPED: this run would take the key below its credit floor")
    print("=" * 60)
    print(f"  Remaining credits: {remaining}")
    print(f"  Needed (estimate): ~{needed}")
    print(f"  Floor:             {min_credits} (left after would be ~{remaining - needed})")
    print("  Nothing was scraped and nothing was bought.")
    print("  Options: a cheaper incremental run, a lower --min-credits (0 = no floor),")
    print("           or a Firecrawl key with more credits in FIRECRAWL_API_KEY.")


def domain_to_skill_name(domain: str) -> str:
    """Convert domain to skill name format: domain-website-search-skill.

    Examples:
        csaok.com -> csaok-com-website-search-skill
        docs.stripe.com -> docs-stripe-com-website-search-skill
    """
    # Replace dots with hyphens, append suffix
    skill_name = domain.replace(".", "-") + "-website-search-skill"
    return skill_name


def url_to_slug(url: str) -> str:
    """Convert a URL path to a filesystem-safe slug (see plan.md D9).

    Truncates to MAX_SLUG_LEN chars and appends an 8-char URL hash to
    prevent Windows MAX_PATH (260 char) crashes on long blog/doc URLs.
    Truncated slugs remain unique because the hash is derived from the
    full original URL.
    """
    path = urlparse(url.rstrip("/")).path.strip("/")
    if not path:
        return "index"
    slug = path.replace("/", "--")
    slug = re.sub(r"[^a-z0-9\-]", "", slug.lower())
    if len(slug) > MAX_SLUG_LEN:
        url_hash = hashlib.sha256(url.encode()).hexdigest()[:8]
        slug = slug[:MAX_SLUG_LEN] + "-" + url_hash
    return slug


_STATIC_ASSET_RE = re.compile(
    r"(?:/_next/static/|/_nuxt/|/static/(?:js|css|media)/|/assets/(?:js|css)/)"
    r"|\.(?:css|js|mjs|jsx|ts|tsx|map|woff2?|ttf|eot|otf|ico|png|jpe?g|gif|svg|webp|avif|mp4|webm|pdf|zip|tar|gz)$",
    re.IGNORECASE,
)


def filter_content_urls(urls: list[str]) -> list[str]:
    """Remove static asset URLs that are not crawlable content pages.

    Filters out Next.js/Nuxt build artifacts, CSS/JS bundles, fonts, images,
    and other binary assets that Firecrawl's map step may include but should
    never be scraped as skill pages.
    """
    filtered = [u for u in urls if not _STATIC_ASSET_RE.search(u)]
    removed = len(urls) - len(filtered)
    if removed:
        print(f"  Filtered {removed} static asset URL(s) from map results")
    return filtered


# Soft-404 detection: a Webflow/SPA "Page Not Found" page often returns HTTP 200
# (so statusCode won't flag it) but renders a 404 body. Match a 404/not-found
# heading at the very top of the markdown, or a clearly-named not-found title.
_SOFT_404_BODY_RE = re.compile(r"^#+\s*(?:404\b|page not found)", re.IGNORECASE)
_SOFT_404_TITLE_RE = re.compile(r"\b(?:404|page not found)\b", re.IGNORECASE)


def is_error_page(page: dict) -> tuple[bool, str]:
    """Decide whether a scraped page is an HTTP error / soft-404 rather than real content.

    Firecrawl happily returns a rendered "Page Not Found" body (with metadata.statusCode)
    for dead URLs — a stale/broken sitemap then turns those into "pages." This is the
    gate that keeps them out of the skill (issue #4).

    Returns (is_error, reason). The HTTP statusCode is authoritative when present; the
    soft-404 heuristics are a backstop for sites that serve a 200 on their 404 page.
    """
    metadata = page.get("metadata", {}) or {}
    status = metadata.get("statusCode")
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = None
    if status is not None and status >= 400:
        return True, f"HTTP {status}"

    body = (page.get("markdown") or "").lstrip()
    if _SOFT_404_BODY_RE.match(body):
        return True, "soft-404 (body)"

    title = metadata.get("title") or ""
    if _SOFT_404_TITLE_RE.search(title):
        return True, "soft-404 (title)"

    return False, ""


def _norm_url(u: str) -> str:
    """Comparison key for URLs: lowercase host without www./port, no fragment/query,
    no trailing slash. Only used to compare, never stored."""
    try:
        pr = urlparse((u or "").strip())
    except ValueError:
        return (u or "").strip().lower()
    host = pr.netloc.lower().split(":")[0].rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    path = pr.path.rstrip("/") or "/"
    return f"{host}{path}"


def redirect_reason(page: dict, known: set[str]) -> str:
    """Why a redirected page should be dropped, or "" to keep it.

    Firecrawl v2 follows redirects (301/302/308) and reports both URLs:
    metadata.sourceURL is what we asked for, metadata.url is where we landed.
      - landed on another site       -> drop ("redirect off-site")
      - landed on a page we also have -> drop (a duplicate alias of that page)
      - landed on a new same-site URL -> keep (the content is real; it stays keyed by
        the mapped URL so incremental refresh keeps matching it)
    `known` holds _norm_url() of every mapped/scraped source URL.
    """
    md = page.get("metadata", {}) or {}
    src, final = md.get("sourceURL") or "", md.get("url") or ""
    if not src or not final or _norm_url(src) == _norm_url(final):
        return ""
    if not _same_domain(final, urlparse(src).netloc):
        return f"redirect off-site -> {final}"
    if _norm_url(final) in known:
        return f"redirect -> {final} (duplicate)"
    return ""


def drop_error_pages(pages: list[dict]) -> tuple[list[dict], list[tuple[str, str]]]:
    """Split scraped pages into (real_content, dropped) where dropped is [(url, reason)].

    Applied before assembly so a 404/soft-404 never becomes a skill page — and so a
    re-run can't re-pollute the folder with the same dead URLs (they're rejected every
    time, regardless of the sitemap). Redirect aliases (a mapped URL that 301s to
    another page we also have, or to another site) are dropped the same way, so the
    skill never holds two copies of one page.
    """
    known = {
        _norm_url((p.get("metadata", {}) or {}).get("sourceURL", ""))
        for p in pages
    }
    kept: list[dict] = []
    dropped: list[tuple[str, str]] = []
    for page in pages:
        url = (page.get("metadata", {}) or {}).get("sourceURL", "?")
        is_error, reason = is_error_page(page)
        if not is_error:
            reason = redirect_reason(page, known - {_norm_url(url)})
            is_error = bool(reason)
        if is_error:
            dropped.append((url, reason))
        else:
            kept.append(page)
    return kept, dropped


def yaml_escape(s: str) -> str:
    """Escape a string for YAML double-quoted scalar."""
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def strip_html_tags(text: str) -> str:
    """Remove HTML tags from text, converting <br> tags to spaces.
    
    LLM JSON extraction may include HTML tags from source content.
    This cleans them up for clean markdown frontmatter.
    """
    if not text:
        return text
    
    # Convert <br> and <br/> to spaces (preserve word boundaries)
    text = re.sub(r'<br\s*/?>', ' ', text, flags=re.IGNORECASE)
    
    # Remove all other HTML tags
    text = re.sub(r'<[^>]+>', '', text)
    
    # Clean up multiple spaces
    text = re.sub(r'\s+', ' ', text)
    
    return text.strip()


def clean_markdown(md: str) -> str:
    """Minimal cleanup - strips leading empty lines and obvious technical artifacts.
    
    Relies on Firecrawl's onlyMainContent and excludeTags for content quality.
    Only removes obvious technical artifacts (icon class names, SVG references)
    that are clearly not content. Let the AI agent use judgment for navigation
    elements (see SKILL.md guidance).
    """
    lines = md.split("\n")
    cleaned_lines = []
    
    for line in lines:
        stripped = line.strip()
        
        # Skip empty lines at the start
        if not stripped and not cleaned_lines:
            continue
        
        # Skip obvious technical artifacts: long concatenated class names (icon fonts, SVG classes)
        # Pattern: Multiple words connected by dashes/underscores, no spaces, very long
        # This catches things like "Book-Open-1--Streamline-UltimatesvgCheck-Circle..."
        if (
            len(stripped) > 100 
            and not " " in stripped 
            and (stripped.count("-") > 10 or stripped.count("_") > 10)
            and any(char.isupper() for char in stripped)  # Has capital letters (class name pattern)
        ):
            continue
        
        cleaned_lines.append(line)
    
    result = "\n".join(cleaned_lines)
    
    # Remove leading/trailing whitespace
    return result.strip()


def wrap_summary(summary: str, indent: int = 2, width: int = 80) -> str:
    """Word-wrap summary text with given indent."""
    prefix = " " * indent
    words = summary.split()
    lines = []
    line = prefix
    for word in words:
        if len(line) + len(word) + 1 > width:
            lines.append(line.rstrip())
            line = prefix + word + " "
        else:
            line += word + " "
    if line.strip():
        lines.append(line.rstrip())
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# State management
# ---------------------------------------------------------------------------


def load_state(workspace_dir: str) -> dict:
    """Load state.json or return empty state.

    Handles corruption gracefully -- falls back to empty state with a warning.
    """
    state_path = os.path.join(workspace_dir, "state.json")
    if os.path.exists(state_path):
        try:
            with open(state_path, encoding="utf-8") as f:
                state = json.load(f)
            if isinstance(state, dict):
                return state
            logger.warning("state.json is not a dict -- treating as first run")
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"state.json corrupted ({e}) -- treating as first run")
    return {"map": {}, "batches": {}}


def save_state(workspace_dir: str, state: dict) -> None:
    """Save state.json atomically using temp file + rename."""
    state_path = os.path.join(workspace_dir, "state.json")
    temp_path = state_path + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(temp_path, state_path)


def get_batch_id(urls: list[str]) -> str:
    """Generate deterministic batch ID from sorted URLs.

    Same set of URLs always produces the same batch_id (idempotency).
    """
    urls_str = "\n".join(sorted(urls))
    return hashlib.sha256(urls_str.encode()).hexdigest()[:16]


def update_deletion_candidates(
    state: dict,
    deleted_urls: list[str],
    active_urls: list[str],
) -> list[str]:
    """Track map misses per URL and return URLs ready for deletion.

    A URL must be absent from DELETION_MISS_THRESHOLD consecutive map runs
    before its page file is actually deleted. This prevents data loss from
    transient crawl failures, Firecrawl rate limiting, or temporary sitemap
    omissions.

    Logic:
    - URLs in active_urls that were candidates: clear their miss count (returned)
    - URLs in deleted_urls: increment their miss count
    - URLs hitting threshold: returned for deletion, removed from candidates

    Mutates state["deletion_candidates"] in place.

    Returns:
        List of URLs confirmed absent for DELETION_MISS_THRESHOLD runs.
    """
    if "deletion_candidates" not in state:
        state["deletion_candidates"] = {}

    candidates = state["deletion_candidates"]
    active_set = set(active_urls)
    now = datetime.now(timezone.utc).isoformat()

    # Clear candidates that returned to the map (transient miss, URL is back)
    for url in list(candidates.keys()):
        if url in active_set:
            del candidates[url]

    # Increment miss counts for currently-absent URLs
    for url in deleted_urls:
        if url in candidates:
            candidates[url]["consecutive_misses"] += 1
            candidates[url]["last_missing_at"] = now
        else:
            candidates[url] = {
                "consecutive_misses": 1,
                "first_missing_at": now,
                "last_missing_at": now,
            }

    # Collect URLs that have hit the deletion threshold
    urls_to_delete = [
        url
        for url, data in candidates.items()
        if data["consecutive_misses"] >= DELETION_MISS_THRESHOLD
    ]

    # Remove threshold-hit URLs from candidates (their files will be deleted)
    for url in urls_to_delete:
        del candidates[url]

    return urls_to_delete


def _deletion_candidates_path(work_dir: str) -> str:
    """Path of the committed deletion-debounce sidecar (dev/, NOT dev/_workspace/).

    The miss counters must survive between runs, and each run starts from a fresh
    clone of the GitHub repo. state.json carries the counters, but many repos
    gitignore dev/_workspace/ wholesale (older generators / hand-patched repos), so
    state.json never reaches GitHub and every run restarts at 0 misses — vanished
    pages then never hit DELETION_MISS_THRESHOLD and are never cleaned up. This
    sidecar lives outside _workspace/ so it is committed regardless of those rules.
    """
    return os.path.join(work_dir, "dev", "deletion-candidates.json")


def load_committed_deletion_candidates(work_dir: str) -> dict:
    """Load the committed deletion-debounce counters, or {} if absent/corrupt."""
    path = _deletion_candidates_path(work_dir)
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
            logger.warning("deletion-candidates.json is not a dict -- ignoring")
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"deletion-candidates.json corrupted ({e}) -- ignoring")
    return {}


def save_committed_deletion_candidates(work_dir: str, candidates: dict) -> None:
    """Write the deletion-debounce counters to the committed sidecar.

    Removes the file when there are no candidates, so a repo with nothing
    pending doesn't carry an empty artifact.
    """
    path = _deletion_candidates_path(work_dir)
    if not candidates:
        if os.path.exists(path):
            os.remove(path)
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp_path = path + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(candidates, f, indent=2, ensure_ascii=False, sort_keys=True)
    os.replace(temp_path, path)


def apply_page_deletions(
    state: dict,
    workspace_dir: str,
    work_dir: str,
    pages_dir: str,
    map_result: dict,
    error_urls: list[str],
) -> list[str]:
    """Advance the deletion debounce and remove page files for confirmed-dead URLs.

    A page is dead in one of two ways:
      * absent from the fresh map -- the site dropped the URL, or
      * still mapped, but the scrape returned a 404 / soft-404.

    The second kind used to be unreachable by every cleanup path: drop_error_pages
    keeps it out of `pages` (so assembly never rewrites it) while the map still
    lists it (so the map-absence debounce never considers it). Its stale file
    survived forever, and only --rebuild could clear it.

    Both kinds run through the same DELETION_MISS_THRESHOLD debounce, so a site
    that is briefly down -- and answers 404 for pages that really do exist -- costs
    one miss and recovers on the next run instead of losing content.

    Must be called after drop_error_pages: the error URLs aren't known until the
    scrape has happened.
    """
    error_set = set(error_urls)
    absent = list(map_result["deleted_urls"])
    absent_set = set(absent)
    dead = absent + [u for u in error_urls if u not in absent_set]

    # A URL serving a 404 is NOT active, even though the map still lists it.
    # update_deletion_candidates clears any candidate it finds in `active`, so
    # leaving dead-but-mapped URLs in here would reset their counter every run
    # and they would never reach the threshold.
    active = [u for u in map_result["urls"] if u not in error_set]

    urls_to_delete = update_deletion_candidates(state, dead, active)
    save_state(workspace_dir, state)
    # Persist the counters where they actually reach GitHub (see
    # _deletion_candidates_path) so the debounce progresses across runs.
    save_committed_deletion_candidates(work_dir, state.get("deletion_candidates", {}))

    pending = state.get("deletion_candidates", {})
    if pending:
        print(f"\n  {len(pending)} URL(s) pending deletion (not yet removed):")
        for url, data in list(pending.items())[:5]:
            print(f"    [{data['consecutive_misses']}/{DELETION_MISS_THRESHOLD} misses] {url}")
        if len(pending) > 5:
            print(f"    ... and {len(pending) - 5} more")
        print(f"    (will delete after {DELETION_MISS_THRESHOLD} consecutive misses)")

    if urls_to_delete:
        print(f"\n  {len(urls_to_delete)} URL(s) confirmed dead for {DELETION_MISS_THRESHOLD}+ runs -- deleting page files")
        deleted_file_count = 0
        for url in urls_to_delete:
            slug = url_to_slug(url)
            filepath = os.path.join(pages_dir, f"{slug}.md")
            if os.path.exists(filepath):
                os.remove(filepath)
                deleted_file_count += 1
                logger.info(f"Deleted dead page: {url}")
        if deleted_file_count:
            print(f"  Deleted {deleted_file_count} dead page file(s)")

    return urls_to_delete


# ---------------------------------------------------------------------------
# Map comparison (incremental update support)
# ---------------------------------------------------------------------------


def compare_maps(new_urls: list[str], cached_urls: list[str]) -> dict:
    """Compare new map vs cached map.

    Returns:
        {
            "new": [...],       # URLs in new but not cache
            "unchanged": [...], # URLs in both
            "deleted": [...]    # URLs in cache but not new
        }
    """
    new_set = set(new_urls)
    cached_set = set(cached_urls)
    return {
        "new": sorted(new_set - cached_set),
        "unchanged": sorted(new_set & cached_set),
        "deleted": sorted(cached_set - new_set),
    }


def assess_map_health(
    new_urls: list[str],
    cached_urls: list[str],
    max_deletion_ratio: float = MAX_DELETION_RATIO,
) -> dict:
    """Circuit breaker: decide whether a fresh map is trustworthy enough to act on deletions.

    A map call can return HTTP 200 yet hand back a degraded list — a site behind a
    maintenance/Cloudflare page, an empty or broken sitemap, a DNS blip resolving to a
    parking page, partial Firecrawl degradation. Retries don't catch this (the call
    "succeeded"). Acting on it would mark live pages as deleted. Production sync engines
    guard against exactly this: if a single run would remove an implausible fraction of
    known pages, treat the map as untrusted, keep the last-known-good snapshot, and skip
    deletion accounting for this run.

    Only meaningful once we HAVE a cache to compare against (the first run trusts the map
    by definition). Returns:
        {"trusted": bool, "reason": str, "deleted_ratio": float}
    """
    if not cached_urls:
        return {"trusted": True, "reason": "first run — no cache to compare", "deleted_ratio": 0.0}

    cached_set = set(cached_urls)
    deleted = cached_set - set(new_urls)
    ratio = len(deleted) / len(cached_set)

    if not new_urls:
        return {
            "trusted": False,
            "reason": f"map returned 0 URLs against a cache of {len(cached_set)} pages",
            "deleted_ratio": 1.0,
        }
    if ratio >= max_deletion_ratio:
        return {
            "trusted": False,
            "reason": (
                f"map would remove {ratio:.0%} of known pages "
                f"({len(deleted)}/{len(cached_set)}) — exceeds the {max_deletion_ratio:.0%} guard"
            ),
            "deleted_ratio": ratio,
        }
    return {"trusted": True, "reason": "", "deleted_ratio": ratio}


def load_existing_pages(urls: list[str], workspace_dir: str) -> list[dict]:
    """Load previously scraped pages for the given URLs from cache.

    Tries state.json first (more granular), falls back to batch-response.json.
    """
    if not urls:
        return []

    url_set = set(urls)
    pages = []
    seen_urls: set[str] = set()

    # Try state.json first
    state = load_state(workspace_dir)
    for batch_state in state.get("batches", {}).values():
        if batch_state.get("status") != "completed":
            continue
        for page in batch_state.get("pages", []):
            page_url = page.get("metadata", {}).get("sourceURL", "")
            if page_url in url_set and page_url not in seen_urls:
                pages.append(page)
                seen_urls.add(page_url)

    # Fallback to batch-response.json for any remaining
    if len(seen_urls) < len(url_set):
        cache_path = os.path.join(workspace_dir, "batch-response.json")
        if os.path.exists(cache_path):
            try:
                with open(cache_path, encoding="utf-8") as f:
                    all_pages = json.load(f)
                if isinstance(all_pages, list):
                    for page in all_pages:
                        page_url = page.get("metadata", {}).get("sourceURL", "")
                        if page_url in url_set and page_url not in seen_urls:
                            pages.append(page)
                            seen_urls.add(page_url)
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Could not load batch-response.json: {e}")

    return pages


def _plural(n: int, word: str) -> str:
    """Return '1 page' / '2 pages' — count plus the correctly pluralized word."""
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def unscraped_unchanged_urls(unchanged_urls: list[str], existing_pages: list[dict]) -> list[str]:
    """URLs the map calls 'unchanged' but for which we have NO cached page yet.

    Happens when an earlier run mapped a URL but never scraped it (e.g. a capped
    `--max-pages` run, or a crash mid-scrape). Both the dry-run cost estimate and
    the real-run scrape queue use this so they agree on what will actually be
    scraped — the dry-run previously ignored these and under-quoted the cost.
    """
    cached = {p.get("metadata", {}).get("sourceURL", "") for p in existing_pages}
    return [u for u in unchanged_urls if u not in cached]


# ---------------------------------------------------------------------------
# Step 1: Map -- discover all URLs
# ---------------------------------------------------------------------------


def _same_domain(url: str, domain: str) -> bool:
    """True if url's host equals domain (www. and port ignored on both sides)."""
    try:
        net = urlparse(url).netloc.lower().split(":")[0].rstrip(".")
    except ValueError:
        return False
    if net.startswith("www."):
        net = net[4:]
    d = domain.lower().rstrip(".")
    if d.startswith("www."):
        d = d[4:]
    return bool(net) and net == d


def sitemap_missing(map_url: str) -> bool | None:
    """Best-effort check: does the site expose a fetchable /sitemap.xml?

    Returns True if /sitemap.xml clearly 404s/errors, False if it returns 200,
    None if we couldn't tell (network blip). Used only to decide whether to fall
    back to homepage link discovery — never fatal.
    """
    sitemap_url = map_url.rstrip("/") + "/sitemap.xml"
    try:
        resp = requests.get(sitemap_url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        return resp.status_code != 200
    except requests.exceptions.RequestException:
        return None


@retry(**RETRY_CONFIG)
def _scrape_links_api_call(url: str, api_key: str) -> list:
    """Scrape a single page for its outbound links (no content extraction).

    Deliberately does NOT pass excludeTags — we WANT nav and footer links, since
    footer-only pages (Terms, Privacy) are exactly what link discovery must recover.
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {"url": url, "formats": ["links"], "onlyMainContent": False, "blockAds": True}
    resp = requests.post(
        f"{FIRECRAWL_API}/scrape", headers=headers, json=payload,
        timeout=(10, 90),
    )
    _raise_for_status(resp)
    data = resp.json()
    if not data.get("success"):
        raise RuntimeError(
            f"Scrape (links) returned success=false: {json.dumps(data, indent=2)[:500]}"
        )
    return (data.get("data", {}) or {}).get("links", []) or []


def discover_homepage_links(map_url: str, api_key: str) -> list[str]:
    """Harvest same-domain content URLs reachable from the homepage.

    The fallback for sites whose sitemap is broken/stale (issue #4): /map is
    sitemap-biased, so when the sitemap lies, the real hand-built pages — reachable
    from the nav and footer — are only discoverable by reading the homepage's links.
    Returns a filtered, deduped list of same-domain URLs (asset URLs stripped).
    """
    domain = urlparse(map_url).netloc
    try:
        raw_links = _scrape_links_api_call(map_url, api_key)
    except FirecrawlCreditsExhausted:
        raise
    except Exception as e:
        logger.warning(f"Homepage link discovery failed ({e}) — continuing with map URLs only")
        return []

    seen: set[str] = set()
    urls: list[str] = []
    for item in raw_links:
        link = item if isinstance(item, str) else (item or {}).get("url", "")
        if not link:
            continue
        link = link.split("#")[0].split("?")[0]  # drop fragment + query (map ignores query too)
        if link != map_url:
            link = link.rstrip("/")
        if not _same_domain(link, domain):
            continue
        if link not in seen:
            seen.add(link)
            urls.append(link)
    return filter_content_urls(urls)


@retry(**RETRY_CONFIG)
def _map_website_api_call(
    map_url: str, api_key: str, limit: int
) -> list[str]:
    """Make the Map API call with automatic retries.

    Retries on transient failures (network, rate limit, server errors).
    Raises immediately on permanent failures (400, 401, 403, 404).

    Always sends ignoreCache=True: this is a change-detection tool, so every map
    must reflect the live site. Firecrawl's /map otherwise serves a cached URL
    list (TTL of several minutes) that can miss pages published moments ago — the
    cause of an incremental re-run reporting "0 new" right after a page goes live.
    The map costs 1 credit whether cached or fresh, so there is no cost downside.

    v2 (/v2/map): `links` is a list of {url, title, description} objects (v1 returned
    strings; both are accepted). `sitemap: "include"` combines the sitemap with
    Firecrawl's own discovery, the v2 default spelled out so a change can't surprise us.
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "url": map_url,
        "includeSubdomains": False,
        "ignoreQueryParameters": True,
        "limit": limit,
        "ignoreCache": True,
        "sitemap": "include",
    }

    resp = requests.post(
        f"{FIRECRAWL_API}/map", headers=headers, json=payload,
        timeout=(10, 120),  # a big site's map can take over 30 s
    )
    _raise_for_status(resp)
    data = resp.json()

    if not data.get("success"):
        raise RuntimeError(
            f"Map API returned success=false: {json.dumps(data, indent=2)[:500]}"
        )

    return links_to_urls(data.get("links", []))


def links_to_urls(links: list) -> list[str]:
    """Map `links` (v2 objects {url,...} or v1-style strings) -> unique URL strings, in order.

    v2 /map can list one page twice, as http:// and https:// (seen live on 13 Dec 2026).
    Those collapse into one entry, and the https:// form wins.
    """
    by_key: dict[str, str] = {}
    for item in links or []:
        u = item if isinstance(item, str) else (item or {}).get("url", "")
        u = (u or "").strip()
        if not u:
            continue
        key = u.split("://", 1)[-1]
        prev = by_key.get(key)
        if prev is None or (prev.startswith("http://") and u.startswith("https://")):
            by_key[key] = u
    return list(by_key.values())


def map_website(
    map_url: str,
    api_key: str,
    limit: int,
    workspace_dir: str,
    skip_scrape: bool = False,
    force_refresh: bool = False,
    allow_mass_deletion: bool = False,
    link_discovery: bool = True,
) -> dict:
    """Map website with incremental update / idempotency / force-refresh support.

    Behavior by mode:
      Default (incremental): Always call API, compare with cache, identify new URLs.
      --skip-scrape:         Use cache if valid, skip API (idempotency).
      --force-refresh:       Ignore cache, call API, treat all URLs as new.

    Returns:
        {
            "urls": [...],           # All URLs
            "new_urls": [...],       # URLs not in cache (need scraping)
            "unchanged_urls": [...], # URLs already cached
            "deleted_urls": [...],   # URLs removed from site
            "from_cache": bool       # True if map came from cache
        }
    """
    print(f"\n{'='*60}")
    print(f"STEP 1: Map -- discovering pages on {map_url}")
    print(f"{'='*60}")

    map_path = os.path.join(workspace_dir, "map-urls.txt")
    map_request_path = os.path.join(workspace_dir, "map-request.json")

    # --- Force refresh: ignore cache, call API ---
    if force_refresh:
        print("  Force refresh: ignoring cache")
        new_urls = filter_content_urls(_map_website_api_call(map_url, api_key, limit))
        cached_urls: list[str] = []
        print(f"  Found {len(new_urls)} URLs (1 credit used)")

    # --- Idempotency (--skip-scrape): use cache if available ---
    elif skip_scrape:
        if os.path.exists(map_path) and os.path.exists(map_request_path):
            try:
                with open(map_request_path, encoding="utf-8") as f:
                    cached_request = json.load(f)
                if (
                    cached_request.get("url") == map_url
                    and cached_request.get("limit") == limit
                ):
                    with open(map_path, encoding="utf-8") as f:
                        cached_urls = [line.strip() for line in f if line.strip()]
                    print(f"  Using cached map ({len(cached_urls)} URLs, 0 credits)")
                    return {
                        "urls": cached_urls,
                        "new_urls": [],
                        "unchanged_urls": cached_urls,
                        "deleted_urls": [],
                        "from_cache": True,
                    }
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Cache read failed ({e}) -- calling API")

        # Cache miss or mismatch -- fall through to API call
        print("  No valid cache -- calling Map API")
        new_urls = filter_content_urls(_map_website_api_call(map_url, api_key, limit))
        cached_urls = []
        print(f"  Found {len(new_urls)} URLs (1 credit used)")

    # --- Default: incremental update ---
    else:
        print("  Incremental update: getting fresh map to detect changes")
        new_urls = filter_content_urls(_map_website_api_call(map_url, api_key, limit))
        print(f"  Found {len(new_urls)} URLs (1 credit used)")

        # Load cached map for comparison
        cached_urls = []
        if os.path.exists(map_path):
            try:
                with open(map_path, encoding="utf-8") as f:
                    cached_urls = [line.strip() for line in f if line.strip()]
            except OSError:
                cached_urls = []

    # Link-discovery fallback (issue #4): /map is sitemap-biased, so a site with a
    # broken/stale sitemap hands back dead URLs and omits the real pages. On a first
    # or force run, when the sitemap is missing or the map is suspiciously thin, read
    # the homepage's links (nav + footer) and union them in — that's where the real
    # pages live. Skipped on incremental runs (we already have the full URL set) and
    # disable-able with --no-link-discovery.
    if link_discovery and not skip_scrape and (force_refresh or not cached_urls):
        sm_missing = sitemap_missing(map_url)
        thin = len(new_urls) <= LINK_DISCOVERY_MAP_THRESHOLD
        if sm_missing:
            print("  [DISCOVERY] /sitemap.xml is missing or unreachable — map quality may be degraded.")
        if sm_missing or thin:
            why = "no sitemap" if sm_missing else f"only {len(new_urls)} URLs mapped"
            print(f"  [DISCOVERY] Harvesting homepage links to backfill discovery ({why})... (1 credit)")
            extra = discover_homepage_links(map_url, api_key)
            before = len(new_urls)
            new_urls = sorted(set(new_urls) | set(extra))
            gained = len(new_urls) - before
            if gained:
                print(f"  [DISCOVERY] Homepage link crawl added {_plural(gained, 'URL')} the sitemap missed")
            else:
                print("  [DISCOVERY] Homepage link crawl found no additional URLs")

    # First-run guard: an empty map with no cache means we'd publish a 0-page skill.
    # That's never what the user wants — almost always a wrong URL, an outage, or a
    # site that blocks crawling. Fail loudly instead of shipping an empty product.
    if not cached_urls and not new_urls and not force_refresh:
        raise RuntimeError(
            f"Map returned 0 URLs for {map_url} and there is no cached map to fall back on.\n"
            "  Nothing would be scraped and the skill would be empty. Likely causes:\n"
            "  - the site is down / behind a login or anti-bot wall\n"
            "  - the domain is wrong, or the site has no crawlable/sitemap pages\n"
            "  Verify the URL in a browser and try again."
        )

    # Circuit breaker: is this map trustworthy enough to act on deletions?
    # force-refresh and an explicit --allow-mass-deletion both bypass the guard.
    health = assess_map_health(new_urls, cached_urls)
    trusted = health["trusted"] or force_refresh or allow_mass_deletion

    # Persist the new map ONLY when trusted — otherwise keep the last-known-good
    # snapshot so a glitchy run can't poison the next run's comparison (which would
    # otherwise re-scrape the whole site against an emptied cache).
    if trusted:
        with open(map_path, "w", encoding="utf-8") as f:
            f.write("\n".join(new_urls))
        with open(map_request_path, "w", encoding="utf-8") as f:
            json.dump({"url": map_url, "limit": limit}, f)
        print(f"  Saved URL list to {map_path}")

    # Compare for incremental update
    comparison = compare_maps(new_urls, cached_urls)

    if not trusted:
        # Untrusted map: keep every known page, scrape only genuinely-new URLs, and
        # take NO deletions this run. The override (--allow-mass-deletion) would have
        # set trusted=True, so reaching here means the guard tripped on a likely glitch.
        print(f"\n  [SYNC GUARD] Map looks untrustworthy — {health['reason']}.")
        print("              Keeping all known pages and skipping deletions this run.")
        print("              If this really was a mass removal/migration, re-run with --allow-mass-deletion.")
        effective_urls = sorted(set(comparison["new"]) | set(cached_urls))
        return {
            "urls": effective_urls,
            "new_urls": comparison["new"],
            "unchanged_urls": sorted(cached_urls),
            "deleted_urls": [],
            "from_cache": False,
            "map_trusted": False,
            "untrusted_reason": health["reason"],
        }

    if cached_urls:
        print(
            f"  Comparison: {len(comparison['new'])} new, "
            f"{len(comparison['unchanged'])} unchanged, "
            f"{len(comparison['deleted'])} deleted"
        )
        if allow_mass_deletion and not health["trusted"]:
            print(f"  (--allow-mass-deletion: proceeding despite {health['reason']})")
    else:
        print(f"  First run -- all {len(new_urls)} URLs are new")

    return {
        "urls": new_urls,
        "new_urls": comparison["new"],
        "unchanged_urls": comparison["unchanged"],
        "deleted_urls": comparison["deleted"],
        "from_cache": False,
        "map_trusted": True,
        "untrusted_reason": "",
    }


# ---------------------------------------------------------------------------
# Step 2: Batch Scrape -- get markdown + JSON metadata
# ---------------------------------------------------------------------------


@retry(**RETRY_CONFIG)
def _batch_submit_api_call(urls: list[str], api_key: str, force_refresh: bool = False) -> dict:
    """Submit a batch scrape request with automatic retries.

    v2 notes: `maxAge` (default 2 days) lets Firecrawl answer from its page cache, which is
    faster and costs the same; --force-refresh sends maxAge 0 for a truly fresh copy.
    `ignoreInvalidURLs` keeps one malformed URL from rejecting the whole batch with a 400.
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "urls": urls,
        "formats": [
            "markdown",
            {
                "type": "json",
                "prompt": JSON_PROMPT,
                "schema": JSON_SCHEMA,
            },
        ],
        "onlyMainContent": True,
        "excludeTags": [
            "nav",
            "aside",
            "header",
            "footer",
            "sidebar",
            "menu",
            "navigation",
            "filter",
            "widget",
            "widget-area",
            "sidebar-widget",
        ],
        "removeBase64Images": True,
        "blockAds": True,
        "ignoreInvalidURLs": True,
    }
    if force_refresh:
        payload["maxAge"] = 0

    resp = requests.post(
        f"{FIRECRAWL_API}/batch/scrape", headers=headers, json=payload,
        timeout=REQUEST_TIMEOUT,
    )
    _raise_for_status(resp)
    data = resp.json()

    if not data.get("success"):
        raise RuntimeError(
            f"Batch submit failed: {json.dumps(data, indent=2)[:500]}"
        )

    return data


@retry(**RETRY_CONFIG)
def _batch_poll_api_call(batch_id: str, api_key: str) -> dict:
    """Poll batch scrape status with automatic retries."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    resp = requests.get(
        f"{FIRECRAWL_API}/batch/scrape/{batch_id}", headers=headers,
        timeout=REQUEST_TIMEOUT,
    )
    _raise_for_status(resp)
    return resp.json()


@retry(**RETRY_CONFIG)
def _batch_next_page_api_call(next_url: str, api_key: str) -> dict:
    """Fetch next page of batch results with automatic retries."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    resp = requests.get(next_url, headers=headers, timeout=REQUEST_TIMEOUT)
    _raise_for_status(resp)
    return resp.json()


def batch_scrape(
    urls: list[str],
    api_key: str,
    workspace_dir: str,
    force_refresh: bool = False,
) -> list[dict]:
    """Scrape URLs in batches with state persistence and resume capability.

    Features:
      - Checks state.json for completed batches (skip resubmission)
      - Saves state incrementally after each batch completes
      - Resumes incomplete batches (status=polling) on restart
      - All API calls have automatic retry with exponential backoff
    """
    print(f"\n{'='*60}")
    print(f"STEP 2: Batch Scrape -- scraping {_plural(len(urls), 'page')}")
    print(f"{'='*60}")

    state = load_state(workspace_dir)
    if "batches" not in state:
        state["batches"] = {}

    all_pages: list[dict] = []
    batches = [urls[i : i + BATCH_SIZE] for i in range(0, len(urls), BATCH_SIZE)]
    credits_used = 0

    for batch_num, batch_urls in enumerate(batches, 1):
        batch_id = get_batch_id(batch_urls)
        batch_state = state["batches"].get(batch_id, {})

        # --- Check if batch already completed (idempotency) ---
        if not force_refresh and batch_state.get("status") == "completed":
            cached_pages = batch_state.get("pages", [])
            print(
                f"\n  Batch {batch_num}/{len(batches)}: "
                f"Using cached result ({len(cached_pages)} pages, 0 credits)"
            )
            all_pages.extend(cached_pages)
            continue

        print(f"\n  Batch {batch_num}/{len(batches)} ({len(batch_urls)} URLs)...")

        # --- Check if batch was submitted but not completed (resume) ---
        firecrawl_batch_id = batch_state.get("firecrawl_batch_id")

        if (
            not force_refresh
            and batch_state.get("status") == "polling"
            and firecrawl_batch_id
        ):
            print(f"  Resuming polling for batch {firecrawl_batch_id}")
        else:
            # Submit new batch
            try:
                resp_data = _batch_submit_api_call(batch_urls, api_key, force_refresh)
            except FirecrawlCreditsExhausted:
                raise
            except Exception as e:
                logger.error(f"Batch {batch_num} submit failed after retries: {e}")
                state["batches"][batch_id] = {
                    "batch_id": batch_id,
                    "urls": batch_urls,
                    "status": "failed",
                    "error": str(e),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                save_state(workspace_dir, state)
                continue

            firecrawl_batch_id = resp_data["id"]
            print(f"  Batch ID: {firecrawl_batch_id}")
            invalid = resp_data.get("invalidURLs") or []
            if invalid:
                print(f"  Firecrawl skipped {_plural(len(invalid), 'invalid URL')}: "
                      + ", ".join(invalid[:5]) + (" ..." if len(invalid) > 5 else ""))

            # Save state as polling (for resume on crash)
            state["batches"][batch_id] = {
                "batch_id": batch_id,
                "firecrawl_batch_id": firecrawl_batch_id,
                "urls": batch_urls,
                "status": "polling",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            save_state(workspace_dir, state)

        # --- Poll for completion ---
        start = time.time()
        status_data: dict = {}
        poll_succeeded = False

        while True:
            time.sleep(POLL_INTERVAL)
            elapsed = time.time() - start
            if elapsed > MAX_POLL_TIME:
                print(f"  TIMEOUT after {MAX_POLL_TIME}s -- skipping batch")
                state["batches"][batch_id]["status"] = "failed"
                state["batches"][batch_id]["error"] = "poll_timeout"
                save_state(workspace_dir, state)
                break

            try:
                status_data = _batch_poll_api_call(firecrawl_batch_id, api_key)
            except FirecrawlCreditsExhausted:
                raise
            except Exception as e:
                logger.error(f"Poll failed after retries: {e}")
                state["batches"][batch_id]["status"] = "failed"
                state["batches"][batch_id]["error"] = str(e)
                save_state(workspace_dir, state)
                break

            status = status_data.get("status", "unknown")
            completed = status_data.get("completed", 0)
            total = status_data.get("total", len(batch_urls))
            print(f"    {status} -- {completed}/{total} ({int(elapsed)}s)")

            if status == "completed":
                poll_succeeded = True
                break
            if status in ("failed", "cancelled"):
                state["batches"][batch_id]["status"] = "failed"
                state["batches"][batch_id]["error"] = f"batch_{status}"
                save_state(workspace_dir, state)
                break

        if not poll_succeeded:
            continue

        # --- Collect pages (handle pagination via `next`) ---
        batch_pages = status_data.get("data", [])
        next_url = status_data.get("next")
        while next_url:
            print(f"    Fetching next page of results...")
            try:
                next_data = _batch_next_page_api_call(next_url, api_key)
                batch_pages.extend(next_data.get("data", []))
                next_url = next_data.get("next")
            except Exception as e:
                logger.error(f"Pagination failed: {e}")
                break

        batch_credits = status_data.get("creditsUsed", 0)
        credits_used += batch_credits if isinstance(batch_credits, int) else 0
        print(f"  Got {_plural(len(batch_pages), 'page')} ({batch_credits} credits)")

        # Save completed batch to state
        state["batches"][batch_id] = {
            "batch_id": batch_id,
            "firecrawl_batch_id": firecrawl_batch_id,
            "urls": batch_urls,
            "status": "completed",
            "pages": batch_pages,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        save_state(workspace_dir, state)

        all_pages.extend(batch_pages)

    print(f"\n  Total pages scraped: {len(all_pages)}")
    if credits_used:
        print(f"  Credits used this run: {credits_used}")
    return all_pages


# ---------------------------------------------------------------------------
# Legacy-layout migration (repos built by older generator versions)
# ---------------------------------------------------------------------------
#
# Early versions of this generator wrote the skill at the REPO ROOT (pages/ +
# SKILL.md directly under the repo) and did NOT commit a scrape cache. The
# current pipeline expects the NESTED layout ({skill_name}/pages/ + a committed
# dev/_workspace cache). Updating an old-layout repo with the current code would
# otherwise (a) build a *second* nested copy and orphan the root pages, and
# (b) silently re-scrape the entire site — with no committed map/cache to diff
# against, every page looks new. These helpers reconcile the layout and rebuild
# the incremental cache from the committed page files (validated to round-trip
# byte-for-byte through assemble_pages), so an update stays cheap and clean.


def _yaml_unquote(v: str) -> str:
    """Reverse yaml_escape() for a double-quoted scalar as written by assemble_pages."""
    v = v.strip()
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        v = v[1:-1]
    # yaml_escape did \\ then " ; undo in reverse order (quotes first, then backslashes)
    return v.replace('\\"', '"').replace("\\\\", "\\")


def _parse_page_frontmatter(text: str) -> dict | None:
    """Parse a page .md produced by assemble_pages back into its fields.

    Returns {"url","title","description","summary","body"} or None if the text
    isn't in our frontmatter format. The summary is un-wrapped back to a single
    space-joined string so wrap_summary() re-emits identical output.
    """
    if not text.startswith("---\n") or "\n---\n\n" not in text:
        return None
    fm_block, body = text.split("\n---\n\n", 1)
    fields = {"url": "", "title": "", "description": "", "summary": "", "body": body}
    summary_lines: list[str] = []
    in_summary = False
    for ln in fm_block[len("---\n"):].split("\n"):
        if in_summary:
            summary_lines.append(ln.strip())
        elif ln.startswith("title: "):
            fields["title"] = _yaml_unquote(ln[len("title: "):])
        elif ln.startswith("description: "):
            fields["description"] = _yaml_unquote(ln[len("description: "):])
        elif ln.startswith("url: "):
            fields["url"] = _yaml_unquote(ln[len("url: "):])
        elif ln.startswith("summary:"):
            in_summary = True
    fields["summary"] = " ".join(s for s in summary_lines if s)
    return fields


def reconstruct_pages_from_files(pages_dir: str) -> list[dict]:
    """Rebuild Firecrawl-style page dicts from committed page .md files.

    Lets a repo with no committed scrape cache still do an incremental update:
    the reconstructed pages serve as the baseline that load_existing_pages reuses,
    so only genuinely-new URLs get scraped. Round-trips byte-identically through
    assemble_pages, so unchanged pages produce zero git churn.
    """
    pages: list[dict] = []
    if not os.path.isdir(pages_dir):
        return pages
    for fname in sorted(os.listdir(pages_dir)):
        if not fname.endswith(".md"):
            continue
        try:
            with open(os.path.join(pages_dir, fname), encoding="utf-8") as f:
                parsed = _parse_page_frontmatter(f.read())
        except OSError:
            continue
        if not parsed or not parsed.get("url"):
            continue
        pages.append({
            "markdown": parsed["body"],
            "metadata": {
                "sourceURL": parsed["url"],
                "title": parsed["title"],
                "description": parsed["description"],
                "statusCode": 200,
            },
            "json": {
                "title": parsed["title"],
                "description": parsed["description"],
                "summary": parsed["summary"],
            },
        })
    return pages


def is_legacy_root_layout(work_dir: str, skill_name: str) -> bool:
    """True if the cloned repo stores pages at the repo root (old layout) rather
    than under {skill_name}/ (current layout). A first-run/empty tree is False."""
    root_pages = os.path.join(work_dir, "pages")
    nested_pages = os.path.join(work_dir, skill_name, "pages")

    def _has_md(d: str) -> bool:
        try:
            return any(f.endswith(".md") for f in os.listdir(d))
        except OSError:
            return False

    return _has_md(root_pages) and not _has_md(nested_pages)


def reconcile_legacy_layout(config, work_dir: str, workspace_dir: str, pages_dir: str) -> bool:
    """Migrate an old root-layout repo to the current nested layout in place.

    Moves root pages/ into {skill_name}/pages/, drops the stray root SKILL.md /
    CLAUDE.md (SKILL.md is regenerated nested), and — unless we're going to
    re-scrape everything anyway — rebuilds the dev/_workspace incremental cache
    from the committed pages so the update scrapes only new/changed pages.

    No-op (returns False) for current-layout repos and first runs.
    """
    skill_name = config.skill_name
    if not is_legacy_root_layout(work_dir, skill_name):
        return False

    print(f"\n{'='*60}")
    print(f"MIGRATION: repo uses the old root layout — reconciling to {skill_name}/")
    print(f"{'='*60}")

    root_pages = os.path.join(work_dir, "pages")
    os.makedirs(pages_dir, exist_ok=True)
    moved = 0
    for fname in os.listdir(root_pages):
        if not fname.endswith(".md"):
            continue
        src = os.path.join(root_pages, fname)
        dst = os.path.join(pages_dir, fname)
        if os.path.exists(dst):
            os.remove(src)  # nested copy already present — drop the root duplicate
        else:
            shutil.move(src, dst)
            moved += 1
    # Remove the (now page-less) root pages dir and stray root docs. The nested
    # SKILL.md is regenerated later; CLAUDE.md is dropped by design.
    try:
        os.rmdir(root_pages)
    except OSError:
        pass
    for stray in ("SKILL.md", "CLAUDE.md"):
        p = os.path.join(work_dir, stray)
        if os.path.isfile(p):
            os.remove(p)
    print(f"  Moved {_plural(moved, 'page file')} to {skill_name}/pages/ "
          f"and removed root SKILL.md / CLAUDE.md")

    # Rebuild the incremental cache from the now-migrated committed pages. Shared
    # with the current-layout path (see rebuild_cache_from_committed_pages) so a repo
    # missing its cache is handled identically no matter which layout it arrived in.
    rebuild_cache_from_committed_pages(config, workspace_dir, pages_dir)
    return True


def rebuild_cache_from_committed_pages(
    config, workspace_dir: str, pages_dir: str
) -> bool:
    """Rebuild the incremental cache from committed page .md files when a repo has
    pages but no committed dev/_workspace cache — regardless of its layout.

    Repos built by older generator versions (or whose _workspace was gitignored)
    ship pages but no state.json / map-urls.txt. Without this, the next update finds
    an empty cache, `compare_maps` classifies every mapped URL as new, and the whole
    site gets re-scraped (hundreds of wasted Firecrawl credits). Reconstructing the
    cache from the committed pages restores the baseline `compare_maps` and
    `load_existing_pages` need, so only genuinely-new/changed pages are scraped.
    reconstruct_pages_from_files() round-trips byte-identically through
    assemble_pages, so unchanged pages produce zero git churn.

    Layout-agnostic: reads whatever pages exist at `pages_dir`. This is the
    generalization of the legacy-migration cache rebuild — the migration only fires
    for old *root*-layout repos, but a current-layout repo can just as easily lack a
    cache. Call it on every update, after reconcile_legacy_layout.

    No-op (returns False) when a full re-scrape is coming (force_refresh/rebuild),
    when a cache already exists, or when there are no committed pages (true first run).
    """
    # A full re-scrape is coming (force-refresh / rebuild) — a baseline is pointless.
    if config.force_refresh:
        return False
    # Cache already present (from a live scrape or an earlier reconstruct) — leave it.
    has_cache = any(
        os.path.exists(os.path.join(workspace_dir, n))
        for n in ("map-urls.txt", "state.json")
    )
    if has_cache:
        return False

    pages = reconstruct_pages_from_files(pages_dir)
    if not pages:
        return False  # genuine first run — nothing committed to rebuild a baseline from

    os.makedirs(workspace_dir, exist_ok=True)
    urls = sorted({p["metadata"]["sourceURL"] for p in pages})
    with open(os.path.join(workspace_dir, "map-urls.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(urls))
    with open(os.path.join(workspace_dir, "map-request.json"), "w", encoding="utf-8") as f:
        json.dump({"url": config.map_url, "limit": config.limit}, f)

    state = load_state(workspace_dir)
    state.setdefault("batches", {})
    batch_id = get_batch_id(urls)
    state["batches"][batch_id] = {
        "batch_id": batch_id,
        "urls": urls,
        "status": "completed",
        "pages": pages,
        "reconstructed": True,  # marker: cache rebuilt from committed .md, not a live scrape
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    save_state(workspace_dir, state)
    print(f"  Rebuilt incremental cache from {_plural(len(pages), 'committed page')} "
          f"— update will scrape only new/changed pages (no full re-scrape).")
    return True


# ---------------------------------------------------------------------------
# Step 3: Assemble -- build the skill folder
# ---------------------------------------------------------------------------


def assemble_pages(pages: list[dict], pages_dir: str) -> dict:
    """Write individual page markdown files with YAML frontmatter.

    Idempotent: a page whose rendered content is byte-for-byte identical to the file
    already in the cloned repo is left untouched. This keeps git diffs minimal (only
    pages that actually changed show up) and gives an honest added/updated/unchanged
    report — the content dimension of the sync, since Firecrawl's /map can't tell us
    which existing pages changed.

    Returns {"total", "added", "updated", "unchanged"} where total is the number of
    page files now present (the skill's page count).
    """
    os.makedirs(pages_dir, exist_ok=True)
    added = updated = unchanged = 0

    for page in pages:
        metadata = page.get("metadata", {})
        json_data = page.get("json", {})
        markdown = page.get("markdown", "")

        if not markdown or not markdown.strip():
            continue

        source_url = metadata.get("sourceURL") or metadata.get("ogUrl", "")
        # Prioritize SEO meta tags over LLM extraction (SEO team's work is authoritative)
        title = metadata.get("title") or json_data.get("title", "Untitled")
        description = metadata.get("description") or metadata.get("ogDescription") or json_data.get("description", "")
        summary = json_data.get("summary", "")
        
        # Clean HTML tags from LLM-extracted fields (may contain <br> tags from source HTML)
        if not metadata.get("title"):  # Only clean if from LLM extraction
            title = strip_html_tags(title)
        if not metadata.get("description") and not metadata.get("ogDescription"):  # Only clean if from LLM extraction
            description = strip_html_tags(description)
        summary = strip_html_tags(summary)  # Summary is always LLM-extracted

        slug = url_to_slug(source_url)
        filepath = os.path.join(pages_dir, f"{slug}.md")

        # Convert <br> tags to newlines in markdown (Firecrawl may preserve some HTML)
        markdown = re.sub(r'<br\s*/?>', '\n', markdown, flags=re.IGNORECASE)
        
        clean_md = clean_markdown(markdown)

        new_content = (
            "---\n"
            f'title: "{yaml_escape(title)}"\n'
            f'description: "{yaml_escape(description)}"\n'
            f'url: "{source_url}"\n'
            "summary: |\n"
            f"{wrap_summary(summary)}\n"
            "---\n\n"
            f"{clean_md}"
        )

        existed = os.path.exists(filepath)
        if existed:
            try:
                with open(filepath, encoding="utf-8") as f:
                    if f.read() == new_content:
                        unchanged += 1
                        continue  # byte-identical — don't rewrite (no git churn)
            except OSError:
                pass  # unreadable — fall through and rewrite it

        with open(filepath, "w", encoding="utf-8") as f:
            f.write(new_content)
        if existed:
            updated += 1
        else:
            added += 1

    # The skill's page count is what's on disk, not what this run happened to process.
    # Pages held back by the deletion debounce -- and pages dropped as 404s -- exist as
    # files but never appear in `pages`, so summing the counters undercounts them. That
    # number reaches users (SKILL.md, the commit message) and gates the page_count == 0
    # wipeout guard, which asks "is the folder empty?", not "did we process nothing?".
    total = sum(1 for f in os.listdir(pages_dir) if f.endswith(".md"))
    retained = total - (added + updated + unchanged)
    return {
        "total": total,
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "retained": retained,
    }


def extract_site_description(
    pages: list[dict],
    domain: str,
    manual_description: str | None = None,
) -> str:
    """Extract site description with multi-tier fallback.
    
    Priority order:
    1. Manual override (if provided)
    2. Homepage metadata (json.description, metadata.description, ogDescription)
    3. Infer from page titles (simple pattern matching)
    4. Generic fallback
    
    Args:
        pages: List of scraped page dictionaries
        domain: Website domain
        manual_description: Optional manual description override
        
    Returns:
        Site description string
    """
    # Tier 1: Manual override (highest priority)
    if manual_description and manual_description.strip():
        return manual_description.strip()
    
    # Tier 2: Extract from homepage metadata
    homepage_url = f"https://{domain}"
    homepage_url_www = f"https://www.{domain}"
    homepage_url_alt = f"http://{domain}"
    homepage_url_www_alt = f"http://www.{domain}"
    homepage_candidates = {
        u.rstrip("/") for u in [
            homepage_url, homepage_url_www, homepage_url_alt, homepage_url_www_alt
        ]
    }

    homepage = None
    for page in pages:
        metadata = page.get("metadata", {})
        source_url = (
            metadata.get("sourceURL", "") or metadata.get("ogUrl", "")
        ).rstrip("/")

        if source_url in homepage_candidates:
            homepage = page
            break
    
    if homepage:
        json_data = homepage.get("json", {})
        metadata = homepage.get("metadata", {})
        
        # Priority: json.description > condensed json.summary > metadata.description > ogDescription
        # json.description is LLM-extracted 1-2 sentences (already perfect length)
        if json_data.get("description"):
            desc = json_data["description"].strip()
            if desc and len(desc) > 20:  # Minimum length check
                return desc
        
        # json.summary is LLM-extracted 3-5 sentences (very rich, condense to 1-2 sentences)
        # Note: Summary describes PAGE CONTENT, not business identity, but contains business info
        if json_data.get("summary"):
            summary = json_data["summary"].strip()
            if summary and len(summary) > 50:
                # Extract business identity from summary (remove page-focused language)
                sentences = [s.strip() for s in summary.split(". ") if s.strip()]
                
                # Filter out page-structure sentences, keep business-focused ones
                business_sentences = []
                for sentence in sentences:
                    # Skip sentences about page structure/navigation
                    if any(phrase in sentence.lower() for phrase in [
                        "this page", "the page", "additional resources", "includes links",
                        "provides links", "contains links", "links to", "page also"
                    ]):
                        continue
                    business_sentences.append(sentence)
                
                # If no business sentences after filtering, use original sentences
                if not business_sentences:
                    business_sentences = sentences
                
                # Build condensed description from complete sentences (max 250 chars)
                condensed_parts = []
                current_length = 0
                max_length = 250
                
                for sentence in business_sentences[:3]:  # Max 3 sentences
                    # Add period if not last sentence
                    sentence_with_period = sentence + "."
                    potential_length = current_length + len(sentence_with_period)
                    if len(condensed_parts) > 0:
                        potential_length += 1  # +1 for space between sentences
                    
                    if potential_length <= max_length:
                        condensed_parts.append(sentence_with_period)
                        current_length = potential_length
                    else:
                        break
                
                if condensed_parts:
                    condensed = " ".join(condensed_parts)
                    # Ensure we don't exceed limit (safety check)
                    if len(condensed) > max_length:
                        # Truncate at last complete sentence
                        if len(condensed_parts) > 1:
                            condensed = " ".join(condensed_parts[:-1])
                        else:
                            # Single sentence too long - truncate at word boundary
                            words = condensed_parts[0].split()
                            truncated = []
                            for word in words:
                                if len(" ".join(truncated + [word])) <= max_length - 3:
                                    truncated.append(word)
                                else:
                                    break
                            condensed = " ".join(truncated) + "..."
                    return condensed
        
        if metadata.get("description"):
            desc = metadata["description"].strip()
            if desc and len(desc) > 20:
                return desc
        
        if metadata.get("ogDescription"):
            desc = metadata["ogDescription"].strip()
            if desc and len(desc) > 20:
                return desc
    
    # Tier 3: Infer from page titles
    titles = []
    for page in pages[:20]:  # First 20 pages
        json_data = page.get("json", {})
        metadata = page.get("metadata", {})
        title = json_data.get("title") or metadata.get("title", "")
        if title:
            titles.append(title.lower())
    
    # Simple pattern matching
    all_titles = " ".join(titles)
    
    if any(term in all_titles for term in ["api", "reference", "documentation", "docs", "guide"]):
        return "API documentation and developer resources"
    
    if any(term in all_titles for term in ["service", "treatment", "procedure", "services"]):
        return "Service-based business"
    
    if any(term in all_titles for term in ["doctor", "surgeon", "clinic", "medical", "healthcare", "patient"]):
        return "Medical practice or healthcare provider"
    
    if any(term in all_titles for term in ["product", "feature", "saas", "platform", "software"]):
        return "Product or SaaS platform"
    
    if any(term in all_titles for term in ["portfolio", "work", "projects", "agency", "design"]):
        return "Creative agency or service provider"
    
    # Tier 4: Generic fallback
    return f"a website at {domain}"


def generate_site_expansions(pages: list[dict]) -> str:
    """Analyze page titles and summaries to generate site-specific query expansion hints.

    Scans all page metadata for recurring domain-specific terms and produces
    3-5 expansion categories tailored to this specific website. These are
    injected into the generated SKILL.md alongside the generic expansions.

    Returns a markdown-formatted string of site-specific expansion lines,
    or an empty string if no meaningful patterns are found.
    """
    # Collect all titles and summaries into one searchable corpus
    corpus_parts = []
    for page in pages:
        metadata = page.get("metadata", {})
        json_data = page.get("json", {})
        title = metadata.get("title") or json_data.get("title") or ""
        summary = json_data.get("summary") or ""
        corpus_parts.append(f"{title} {summary}".lower())
    corpus = " ".join(corpus_parts)

    if not corpus.strip():
        return ""

    # Define domain categories to detect, each with keywords to search for
    # and the expansion line to emit if enough matches are found
    domain_categories = [
        {
            "keywords": ["api", "sdk", "endpoint", "webhook", "authentication", "oauth"],
            "min_hits": 2,
            "line": '- **API/Developer**: `api|sdk|endpoint|endpoints|webhook|webhooks|authentication|oauth|token|rest|graphql|developer|docs`',
        },
        {
            "keywords": ["changelog", "release", "version", "update", "migration"],
            "min_hits": 2,
            "line": '- **Changelog/Releases**: `changelog|release|releases|version|update|updates|migration|what\'s new|breaking changes`',
        },
        {
            "keywords": ["recipe", "ingredient", "cooking", "meal", "nutrition"],
            "min_hits": 2,
            "line": '- **Recipes/Food**: `recipe|recipes|ingredient|ingredients|cooking|meal|meals|nutrition|calories|diet|prep time`',
        },
        {
            "keywords": ["doctor", "surgeon", "patient", "treatment", "procedure", "clinic", "medical"],
            "min_hits": 3,
            "line": '- **Medical/Health**: `doctor|surgeon|patient|treatment|procedure|clinic|appointment|consultation|recovery|symptoms`',
        },
        {
            "keywords": ["course", "lesson", "tutorial", "curriculum", "enrollment", "learning"],
            "min_hits": 2,
            "line": '- **Education/Courses**: `course|courses|lesson|lessons|tutorial|curriculum|enrollment|enroll|learning|certificate|module`',
        },
        {
            "keywords": ["listing", "property", "bedroom", "sqft", "real estate", "mortgage"],
            "min_hits": 2,
            "line": '- **Real Estate**: `listing|listings|property|properties|bedroom|sqft|mortgage|rent|buy|sell|neighborhood`',
        },
        {
            "keywords": ["cart", "checkout", "shipping", "product", "add to cart", "shop"],
            "min_hits": 2,
            "line": '- **E-commerce/Shopping**: `product|products|cart|checkout|shipping|order|buy|shop|store|catalog|collection`',
        },
        {
            "keywords": ["integration", "plugin", "extension", "marketplace", "connector"],
            "min_hits": 2,
            "line": '- **Integrations/Plugins**: `integration|integrations|plugin|plugins|extension|connector|marketplace|connect|third-party|app`',
        },
        {
            "keywords": ["blog", "article", "post", "author", "published", "read time"],
            "min_hits": 3,
            "line": '- **Blog/Articles**: `blog|article|articles|post|posts|author|published|read|guide|guides|news|insights`',
        },
        {
            "keywords": ["legal", "privacy", "terms", "compliance", "gdpr", "policy"],
            "min_hits": 2,
            "line": '- **Legal/Compliance**: `legal|privacy|terms|compliance|gdpr|policy|disclaimer|cookie|consent|regulation`',
        },
    ]

    matched_lines = []
    for cat in domain_categories:
        hits = sum(1 for kw in cat["keywords"] if kw in corpus)
        if hits >= cat["min_hits"]:
            matched_lines.append(cat["line"])

    if not matched_lines:
        return ""

    # Cap at 5 most relevant (they're already ordered by specificity)
    matched_lines = matched_lines[:5]

    header = "\n**Site-specific expansions** (detected from page content):\n\n"
    return header + "\n".join(matched_lines)


def generate_skill_md(
    output_dir: str,
    domain: str,
    skill_name: str,
    site_description: str,
    page_count: int = 0,
    site_expansions: str = "",
) -> None:
    """Generate SKILL.md by rendering skill-md.template with variables.

    The template file (skill-md.template) is the single source of truth
    for SKILL.md content. Edit the template to change what agents see.
    Five variables are substituted:
      {domain}             -- the website domain (e.g. csaok.com)
      {skill_name}        -- the skill name (e.g. csaok-com-website-search-skill)
      {site_description}   -- one-line description of the website
      {page_count}         -- total number of pages in the skill folder
      {site_expansions}    -- site-specific query expansion hints (may be empty)
    See plan.md D6 for rationale.
    """
    script_dir = os.path.dirname(os.path.abspath(__file__))
    template_path = os.path.join(script_dir, "skill-md.template")

    with open(template_path, encoding="utf-8") as f:
        template = f.read()

    skill_md = template.format(
        domain=domain,
        skill_name=skill_name,
        site_description=site_description,
        page_count=page_count,
        site_expansions=site_expansions,
    )

    skill_path = os.path.join(output_dir, "SKILL.md")
    with open(skill_path, "w", encoding="utf-8") as f:
        f.write(skill_md)


# ---------------------------------------------------------------------------
# Cost approval
# ---------------------------------------------------------------------------


def prompt_cost_approval(
    urls_to_scrape: list[str],
    output_dir: str,
    auto_approve: bool,
    max_pages: int | None = None,
) -> bool:
    """Show estimated Firecrawl credit cost and ask user to approve.

    Called after the map step (1 credit already spent) and before the
    expensive batch scrape step.  Returns True if approved, False if
    the user declines.

    Cost model:
      - Map:   1 credit (already spent by this point)
      - Scrape: ~5 credits per page
    """
    scrape_count = len(urls_to_scrape)
    scrape_cost = scrape_count * CREDITS_PER_PAGE
    total_cost = CREDITS_PER_MAP + scrape_cost

    # Detect new vs update by checking for existing SKILL.md
    skill_md_path = os.path.join(output_dir, "SKILL.md")
    is_update = os.path.exists(skill_md_path)
    action = "Update existing" if is_update else "Create new"

    print(f"\n{'='*60}")
    print(f"COST ESTIMATE")
    print(f"{'='*60}")
    print(f"  Action:           {action} skill folder")
    print(f"  Pages to scrape:  {scrape_count}")
    if max_pages:
        print(f"  Max pages limit:  {max_pages}")
    print(f"")
    print(f"  Credits already used:  1  (map)")
    print(f"  Credits remaining:     ~{scrape_cost}  ({_plural(scrape_count, 'page')} x 5 credits)")
    print(f"  Total estimated cost:  ~{total_cost} credits")
    print(f"{'='*60}")

    if auto_approve:
        print(f"  Auto-approved (--yes flag)")
        return True

    try:
        answer = input(f"\n  Proceed with scraping? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        # Non-interactive stdin or Ctrl+C
        print("")
        return False

    return answer in ("y", "yes")


def print_cancelled_message(domain: str) -> None:
    """Print a descriptive message when the user declines the cost approval."""
    print(f"\n{'='*60}")
    print(f"PIPELINE CANCELLED")
    print(f"{'='*60}")
    print(f"  What happened:")
    print(f"    - The map step completed (1 credit used)")
    print(f"    - No pages were scraped (no additional credits used)")
    print(f"    - Nothing was committed or pushed to GitHub")
    print(f"")
    print(f"  To proceed later:")
    print(f"    - Re-run the same command and approve when prompted")
    print(f"    - Use --yes to skip the approval prompt")
    print(f"    - Use --max-pages N to limit scope and reduce cost")
    print(f"{'='*60}")


# ---------------------------------------------------------------------------
# GitHub sync helpers
# ---------------------------------------------------------------------------


def resolve_owner(explicit_owner: str | None) -> str:
    """Return the GitHub owner: explicit --owner, else the authenticated gh user."""
    if explicit_owner:
        return explicit_owner
    result = subprocess.run(
        ["gh", "api", "user", "--jq", ".login"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    login = result.stdout.strip()
    if result.returncode != 0 or not login:
        print("ERROR: Could not determine your GitHub account.")
        print("  Run `gh auth login`, or pass --owner <account-or-org>.")
        sys.exit(1)
    return login


def repo_exists(owner: str, repo_name: str) -> bool:
    """True if the GitHub repo already exists and is visible to the user."""
    result = subprocess.run(
        ["gh", "repo", "view", f"{owner}/{repo_name}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return result.returncode == 0


def get_repo_visibility(owner: str, repo_name: str) -> str | None:
    """Return 'public' or 'private' for an existing repo, or None if unknown."""
    result = subprocess.run(
        ["gh", "repo", "view", f"{owner}/{repo_name}",
         "--json", "visibility", "-q", ".visibility"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    vis = result.stdout.strip().lower()
    return vis if vis in ("public", "private") else None


def prepare_work_dir(
    work_dir_opt: str | None, owner: str, repo_name: str
) -> tuple[str, bool, bool]:
    """Set up the local working tree, syncing from GitHub when the repo exists.

    GitHub is the source of truth: when the repo exists we clone (or pull) it so
    the committed skill pages and dev/_workspace/state.json drive the incremental
    update. When it doesn't exist we init a fresh tree to push later.

    Returns:
        (work_dir, is_temp, repo_existed)
    """
    repo_url = f"https://github.com/{owner}/{repo_name}.git"
    existed = repo_exists(owner, repo_name)

    if work_dir_opt:
        work_dir = os.path.abspath(work_dir_opt)
        os.makedirs(work_dir, exist_ok=True)
        is_temp = False
    else:
        work_dir = tempfile.mkdtemp(prefix="website-to-skill-")
        is_temp = True

    has_git = os.path.isdir(os.path.join(work_dir, ".git"))
    non_empty = bool(os.listdir(work_dir))

    if existed:
        if has_git:
            print(f"  Syncing existing clone from GitHub ({owner}/{repo_name})")
            subprocess.run(["git", "pull", "--ff-only"], cwd=work_dir)
        elif non_empty:
            print(f"ERROR: --work-dir {work_dir} is not empty and is not a git clone.")
            print("  Use an empty directory, or omit --work-dir to use a temp dir.")
            sys.exit(1)
        else:
            print(f"  Cloning {owner}/{repo_name} from GitHub (source of truth)")
            res = subprocess.run(["git", "clone", repo_url, work_dir])
            if res.returncode != 0:
                print("ERROR: git clone failed. Check your gh auth and repo access.")
                if is_temp:
                    shutil.rmtree(work_dir, ignore_errors=True)
                sys.exit(1)
    else:
        if not has_git:
            subprocess.run(["git", "init"], cwd=work_dir, capture_output=True)
        print(f"  No existing repo yet — will create {owner}/{repo_name} on push")

    return work_dir, is_temp, existed


def prompt_visibility(visibility_opt: str | None, auto_approve: bool) -> str:
    """Resolve repo visibility for a new repo: flag, else prompt (default private)."""
    if visibility_opt in ("public", "private"):
        return visibility_opt
    if auto_approve:
        return "private"
    try:
        answer = input(
            "\n  New GitHub repo: make it public or private? [public/PRIVATE] "
        ).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("")
        answer = ""
    return "public" if answer in ("public", "pub") else "private"


# ---------------------------------------------------------------------------
# Repo scaffolding helpers
# ---------------------------------------------------------------------------


def _share_note(visibility: str | None) -> str:
    """One-line note describing who can install, given repo visibility."""
    if visibility == "public":
        return "This repo is public — anyone can run the command above, no GitHub access needed."
    if visibility == "private":
        return ("This repo is private — give teammates read access first "
                "(add them as collaborators, or host it in a shared org).")
    return ("If this repo is public, anyone can run the command above. "
            "If it's private, teammates need read access to it first.")


def _generate_repo_scaffolding(
    config,
    owner: str,
    repo_name: str,
    work_dir: str,
    visibility: str | None,
    page_count: int,
    new_page_count: int,
    total_urls_mapped: int,
) -> None:
    """Generate README.md, .gitignore, and dev/notes.md in the repo root.

    README.md is the single root doc (renders on GitHub, also readable by agents);
    any CLAUDE.md from older generator versions is removed.
    """
    domain = config.domain
    skill_name = config.skill_name
    install_cmd = f"npx skills add {owner}/{repo_name} -g --all"

    # README.md: the GitHub landing page. Write only if it doesn't exist.
    readme_path = os.path.join(work_dir, "README.md")
    if not os.path.exists(readme_path):
        readme = (
            f"# {domain} — website search skill\n"
            f"\n"
            f"An installable AI-agent skill that makes **{domain}** searchable offline.\n"
            f"It contains {page_count} pages of the site as markdown with keyword-rich\n"
            f"frontmatter; agents search it locally with ripgrep — no live browsing.\n"
            f"\n"
            f"_Produced by [website-to-skill-folder](https://github.com/chirag2653/website-to-skill-folder)._\n"
            f"\n"
            f"## Install\n"
            f"\n"
            f"Requires [Node.js](https://nodejs.org). In any AI agent (Claude Code, Gemini CLI, Cursor, Codex, …):\n"
            f"\n"
            f"```bash\n"
            f"{install_cmd}\n"
            f"```\n"
            f"\n"
            f"That's it. Your agent can now answer questions about {domain} offline,\n"
            f"with citations back to the original page URLs. Re-run the same command\n"
            f"any time to pull the latest version.\n"
            f"\n"
            f"## Share with your team\n"
            f"\n"
            f"Send teammates the exact same command:\n"
            f"\n"
            f"```bash\n"
            f"{install_cmd}\n"
            f"```\n"
            f"\n"
            f"{_share_note(visibility)}\n"
            f"\n"
            f"## Update\n"
            f"\n"
            f"This skill stays current by re-running the generator, which clones this repo,\n"
            f"scrapes only new pages, deletes pages removed from the site, and pushes back:\n"
            f"\n"
            f"```bash\n"
            f'FIRECRAWL_API_KEY="fc-..." python path/to/pipeline.py https://{domain} --owner {owner}\n'
            f"```\n"
            f"\n"
            f"## What's inside\n"
            f"\n"
            f"```\n"
            f"{skill_name}/   ← the installable skill (this is what npx installs)\n"
            f"  ├── SKILL.md  ← how agents search the site\n"
            f"  └── pages/    ← one markdown file per page\n"
            f"dev/_workspace/ ← scrape cache (state.json); travels with the repo so any\n"
            f"                  clone can do incremental updates. Don't delete it.\n"
            f"```\n"
        )
        with open(readme_path, "w", encoding="utf-8") as f:
            f.write(readme)
        print(f"  Created README.md")

    # Compute credit estimate
    if config.skip_scrape:
        credits_used = 0
    elif new_page_count == 0 and not config.force_refresh:
        credits_used = 1
    else:
        credits_used = 1 + new_page_count * 5

    # .gitignore: write only if doesn't exist
    gitignore_path = os.path.join(work_dir, ".gitignore")
    if not os.path.exists(gitignore_path):
        with open(gitignore_path, "w", encoding="utf-8") as f:
            f.write("dev/_workspace/batch-response.json\n")
        print(f"  Created .gitignore")

    # dev/notes.md: append if exists, create if doesn't
    os.makedirs(os.path.join(work_dir, "dev"), exist_ok=True)
    notes_path = os.path.join(work_dir, "dev", "notes.md")
    today = datetime.now().strftime("%Y-%m-%d")

    if os.path.exists(notes_path):
        with open(notes_path, "a", encoding="utf-8") as f:
            if config.skip_scrape:
                f.write(f"\n## {today}: Reassembled from cache (--skip-scrape)\n\n")
            else:
                f.write(f"\n## {today}: Incremental update\n\n")
            f.write(f"- New pages scraped: {new_page_count}\n")
            f.write(f"- Total pages now: {page_count}\n")
            f.write(f"- Credits used: ~{credits_used}\n")
        print(f"  Appended to dev/notes.md")
    else:
        notes_content = (
            f"# {skill_name} — Dev Notes\n"
            f"\n"
            f"## {today}: Initial creation\n"
            f"\n"
            f"- Crawled {domain} using website-to-skill-folder pipeline\n"
            f"- URLs discovered: {total_urls_mapped}\n"
            f"- Pages scraped: {new_page_count}\n"
            f"- Pages assembled (with content): {page_count}\n"
            f"- Firecrawl credits used: ~{credits_used}\n"
            f"\n"
            f"## Updating\n"
            f"\n"
            f"Re-run the pipeline against this domain. It clones this repo, scrapes only\n"
            f"new pages, deletes pages that disappeared from the site, pushes, and reinstalls:\n"
            f"```bash\n"
            f'FIRECRAWL_API_KEY="fc-..." python path/to/pipeline.py https://{domain} --owner {owner}\n'
            f"```\n"
        )
        with open(notes_path, "w", encoding="utf-8") as f:
            f.write(notes_content)
        print(f"  Created dev/notes.md")

    # README.md is the single root doc (it renders on GitHub and agents read it too).
    # Remove a CLAUDE.md left by older generator versions so updated repos converge
    # on the README-only layout. These are generated repos, not hand-edited, so a
    # root CLAUDE.md is always our own stale artifact.
    claude_path = os.path.join(work_dir, "CLAUDE.md")
    if os.path.exists(claude_path):
        os.remove(claude_path)
        print(f"  Removed CLAUDE.md (README is the single root doc)")


def _run_git_push(
    config,
    owner: str,
    repo_name: str,
    work_dir: str,
    visibility: str | None,
    repo_existed: bool,
    page_count: int,
) -> bool:
    """Commit the working tree and push to GitHub.

    Creates the repo (with the chosen visibility) when it doesn't exist yet.
    Returns True if a push/create succeeded or there was nothing to push.
    """
    domain = config.domain

    print(f"\n{'='*60}")
    print(f"STEP 5: GitHub — pushing to {owner}/{repo_name}")
    print(f"{'='*60}")

    subprocess.run(["git", "add", "."], cwd=work_dir)

    commit_msg = (
        f"Update: {page_count} pages from {domain}"
        if repo_existed
        else f"Initial commit: {page_count}-page website search skill for {domain}"
    )
    commit = subprocess.run(
        ["git", "commit", "-m", commit_msg],
        cwd=work_dir, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    nothing_to_commit = (
        commit.returncode != 0
        and "nothing to commit" in (commit.stdout + commit.stderr).lower()
    )
    if nothing_to_commit and repo_existed:
        print(f"  No changes since last run — GitHub already up to date")
        return True
    if commit.returncode != 0 and not nothing_to_commit:
        print(f"  WARNING: git commit failed:\n{commit.stdout}{commit.stderr}")
        print(f"  Is git configured? Set user.name / user.email and retry.")
        return False

    if repo_existed:
        # Remote is already set from the clone.
        result = subprocess.run(["git", "push", "-u", "origin", "HEAD"], cwd=work_dir)
        if result.returncode != 0:
            print(f"  WARNING: git push failed — push manually:")
            print(f"    cd {work_dir} && git push -u origin HEAD")
            return False
        return True

    # New repo: create with the chosen visibility and push in one step.
    vis = visibility or "private"
    print(f"  Creating new GitHub repo {owner}/{repo_name} ({vis})")
    result = subprocess.run(
        ["gh", "repo", "create", f"{owner}/{repo_name}",
         f"--{vis}", "--source", ".", "--push"],
        cwd=work_dir,
    )
    if result.returncode != 0:
        print(f"  WARNING: gh repo create failed — create and push manually:")
        print(f"    cd {work_dir}")
        print(f"    gh repo create {owner}/{repo_name} --{vis} --source . --push")
        return False
    return True


def _run_install(owner: str, repo_name: str, skill_name: str) -> None:
    """Remove old skill version and install from GitHub."""
    github_url = f"{owner}/{repo_name}"

    print(f"\n{'='*60}")
    print(f"STEP 6: Install — installing skill from GitHub")
    print(f"{'='*60}")

    # Remove old version if exists (suppress output — ok if not installed)
    subprocess.run(
        ["npx", "skills", "remove", "-g", "-s", skill_name, "-y"],
        capture_output=True,
    )

    # Install from GitHub
    result = subprocess.run(["npx", "skills", "add", github_url, "-g", "--all"])
    if result.returncode == 0:
        print(f"  Installed: ~/.agents/skills/{skill_name}/")
    else:
        print(f"  WARNING: Installation failed")
        print(f"  To install manually: npx skills add {github_url} -g --all")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    try:
        _main()
    except FirecrawlCreditsExhausted as e:
        logger.error(str(e))
        print_no_credits()
        sys.exit(EXIT_NO_CREDITS)


def _main():
    config = parse_args()
    # --skip-scrape reassembles from the repo's committed cache; no Firecrawl key needed.
    api_key = ""
    if not config.skip_scrape:
        api_key = get_api_key()
        validate_api_key(api_key)

    owner = resolve_owner(config.owner)
    repo_name = config.repo_name

    # Gate on git identity BEFORE any scraping, so we never spend Firecrawl
    # credits and then fail at commit time. (dry-run never commits.)
    if not config.dry_run:
        identity_ok, _, _ = preflight.git_identity()
        if not identity_ok:
            print("\nERROR: git commit identity is not configured.")
            print("  The skill is committed to GitHub, so git needs your name + email:")
            print('    git config --global user.name "Your Name"')
            print('    git config --global user.email "you@example.com"')
            print(f"\n  Full environment check: python {os.path.join(_SCRIPT_DIR, 'preflight.py')}")
            sys.exit(1)

    # Determine mode label for display
    if config.dry_run:
        mode = "dry-run (map only, no scraping, no push)"
    elif config.skip_scrape:
        mode = "skip-scrape (reassemble from GitHub)"
    elif config.force_refresh:
        mode = "force-refresh"
    else:
        mode = "incremental update"

    print(f"Website-to-Skill Pipeline")
    print(f"  Input:       {config.url}")
    print(f"  Domain:      {config.domain}")
    print(f"  Skill Name:  {config.skill_name}")
    print(f"  GitHub repo: {owner}/{repo_name}")
    print(f"  Map URL:     {config.map_url}")
    print(f"  Mode:        {mode}")

    # Step 0: Sync the working tree from GitHub (source of truth)
    print(f"\n{'='*60}")
    print(f"STEP 0: Sync — preparing working tree from GitHub")
    print(f"{'='*60}")
    work_dir, is_temp, repo_existed = prepare_work_dir(
        config.work_dir, owner, repo_name
    )

    try:
        _run_pipeline(config, api_key, owner, repo_name, work_dir, repo_existed)
    finally:
        if is_temp and not config.keep_temp:
            shutil.rmtree(work_dir, ignore_errors=True)
        elif is_temp:
            print(f"\n  Temp working dir kept at: {work_dir}")


def _run_pipeline(
    config,
    api_key: str,
    owner: str,
    repo_name: str,
    work_dir: str,
    repo_existed: bool,
) -> None:
    """Run map/scrape/assemble/push inside the prepared working tree."""
    workspace_dir = os.path.join(work_dir, "dev", "_workspace")
    skill_output = os.path.join(work_dir, config.skill_name)
    pages_dir = os.path.join(skill_output, "pages")

    os.makedirs(pages_dir, exist_ok=True)
    os.makedirs(workspace_dir, exist_ok=True)

    print(f"  Work dir:    {work_dir}")
    print(f"  Skill dir:   {skill_output}")
    print(f"  Workspace:   {workspace_dir}")

    # Reconcile repos built by older generator versions (pages/ + SKILL.md at the
    # repo root, no committed cache) BEFORE anything reads pages or cache. Migrates
    # them to the nested layout and rebuilds the incremental cache from committed
    # pages so an update doesn't orphan the old pages or re-scrape the whole site.
    # No-op for current-layout repos and first runs.
    reconcile_legacy_layout(config, work_dir, workspace_dir, pages_dir)

    # A current-layout repo can still lack a committed cache (older generator, or a
    # gitignored dev/_workspace) — in which case the update would re-scrape the ENTIRE
    # site instead of just new pages. Rebuild the cache from the committed pages so the
    # incremental diff works regardless of layout. No-op if a cache already exists (incl.
    # one the legacy migration just rebuilt), a full re-scrape is coming, or there are no
    # committed pages (true first run).
    rebuild_cache_from_committed_pages(config, workspace_dir, pages_dir)

    # --rebuild: drop the cloned page folder + local cache so this run is a clean,
    # from-scratch mirror of the live site (no incremental comparison, no orphans
    # left over from pages that have since disappeared). rebuild implies force_refresh,
    # so every page is re-scraped below; here we just clear the slate.
    if config.rebuild:
        removed = 0
        for fname in os.listdir(pages_dir):
            if fname.endswith(".md"):
                os.remove(os.path.join(pages_dir, fname))
                removed += 1
        for cache_file in ("state.json", "batch-response.json", "map-urls.txt", "map-request.json"):
            fp = os.path.join(workspace_dir, cache_file)
            if os.path.exists(fp):
                os.remove(fp)
        # A rebuild is a clean mirror — no pages linger, so no debounce to carry over.
        save_committed_deletion_candidates(work_dir, {})
        print(
            f"\n  Rebuild: cleared {_plural(removed, 'existing page file')} and local cache — "
            f"re-scraping the entire site from scratch."
        )

    total_urls_mapped = 0  # Updated after map step (0 if --skip-scrape)

    urls_to_delete: list[str] = []  # URLs confirmed dead enough times to delete
    # Only set in active mode; --skip-scrape never maps, so there is nothing to debounce.
    map_result: dict | None = None

    if config.skip_scrape:
        # ---------------------------------------------------------------
        # Idempotent mode: use cache, zero API calls
        # ---------------------------------------------------------------
        # Reassemble from the repo's committed cache (zero API calls).
        if not repo_existed:
            print(f"\nERROR: --skip-scrape needs an existing GitHub repo to reassemble from.")
            print(f"  {owner}/{repo_name} does not exist yet. Run without --skip-scrape first.")
            sys.exit(1)

        # Try state.json first (more granular), fall back to batch-response.json
        state = load_state(workspace_dir)

        if state.get("batches"):
            print(f"\nLoading cached data from state.json")
            pages: list[dict] = []
            for batch_state in state["batches"].values():
                if batch_state.get("status") == "completed":
                    pages.extend(batch_state.get("pages", []))
            print(f"  Loaded {len(pages)} pages from state cache")
        else:
            # Backward compatibility: load from batch-response.json
            cache_path = os.path.join(workspace_dir, "batch-response.json")
            if not os.path.exists(cache_path):
                print(f"\nERROR: No committed cache in {owner}/{repo_name} (dev/_workspace/).")
                print("Run without --skip-scrape first.")
                sys.exit(1)
            print(f"\nSkipping map+scrape, loading cached data from {cache_path}")
            with open(cache_path, encoding="utf-8") as f:
                scrape_data = json.load(f)
            pages = (
                scrape_data
                if isinstance(scrape_data, list)
                else scrape_data.get("data", [])
            )
            print(f"  Loaded {len(pages)} pages from batch-response.json")

        new_page_count = 0  # Nothing scraped in idempotent mode

    else:
        # ---------------------------------------------------------------
        # Active mode: map + scrape (incremental or force-refresh)
        # ---------------------------------------------------------------

        # Step 1: Map
        map_result = map_website(
            config.map_url,
            api_key,
            limit=config.limit,
            workspace_dir=workspace_dir,
            skip_scrape=False,
            force_refresh=config.force_refresh,
            allow_mass_deletion=config.allow_mass_deletion,
            link_discovery=config.link_discovery,
        )

        total_urls_mapped = len(map_result["urls"])

        # Record the fresh map snapshot (persisted only on a real run, below).
        state = load_state(workspace_dir)
        state["map"] = {
            "urls": map_result["urls"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": {"url": config.map_url, "limit": config.limit},
        }

        # Seed the debounce counters from the committed sidecar when the workspace
        # cache didn't carry them (fresh clone + state.json gitignored). Without
        # this, repos whose .gitignore hides dev/_workspace/ restart at 0 misses
        # every run and never actually delete vanished pages.
        if not state.get("deletion_candidates"):
            committed_candidates = load_committed_deletion_candidates(work_dir)
            if committed_candidates:
                state["deletion_candidates"] = committed_candidates

        # Deletion handling. A dry-run is a PURE preview: it must not advance the
        # debounce counters or remove files. A real run advances the counters and
        # deletes confirmed-dead pages later, once the scrape has revealed which
        # still-mapped URLs are serving 404s (see apply_page_deletions).
        if config.dry_run:
            absent = map_result["deleted_urls"]
            if absent:
                # Read-only peek at the persisted counters: a URL is deleted when a
                # real run pushes it to the threshold, i.e. current misses >= N-1.
                pending = state.get("deletion_candidates", {})
                ripe = sum(
                    1 for u in absent
                    if pending.get(u, {}).get("consecutive_misses", 0)
                    >= DELETION_MISS_THRESHOLD - 1
                )
                progress = (
                    f"{ripe} would be removed by the next real run"
                    if ripe else "none would be removed yet"
                )
                print(
                    f"\n  {_plural(len(absent), 'URL')} absent from this map — deletion is "
                    f"debounced over {DELETION_MISS_THRESHOLD} runs, so {progress} "
                    f"(a dry-run changes no counters)."
                )
        else:
            # Deletion is decided after the scrape, in apply_page_deletions(). A URL
            # can be dead in two ways -- gone from the map, or still mapped but serving
            # a 404 -- and the second kind is only visible once we've scraped it. Both
            # go through one debounce there, so we only snapshot the map here.
            save_state(workspace_dir, state)

        # Dry-run: show summary and exit without scraping
        if config.dry_run:
            total_urls = len(map_result["urls"])
            new_urls = len(map_result["new_urls"])
            unchanged = len(map_result["unchanged_urls"])
            deleted = len(map_result["deleted_urls"])

            # Account for pages the map calls "unchanged" but that were never
            # actually scraped (e.g. an earlier capped --max-pages run). The real
            # run backfills these, so the estimate must include them or it lies
            # — this is what made a "~6 credit" dry-run become a ~386 credit run.
            backfill = 0
            if not config.force_refresh and map_result["unchanged_urls"]:
                existing = load_existing_pages(map_result["unchanged_urls"], workspace_dir)
                backfill = len(unscraped_unchanged_urls(map_result["unchanged_urls"], existing))

            pages_to_scrape = total_urls if config.force_refresh else new_urls + backfill
            capped = bool(config.max_pages and pages_to_scrape > config.max_pages)
            scrape_count = config.max_pages if capped else pages_to_scrape
            scrape_cost = scrape_count * 5

            print(f"\n{'='*60}")
            print(f"DRY RUN — summary (no scraping performed)")
            print(f"{'='*60}")
            print(f"  Domain:       {config.domain}")
            print(f"  Total URLs:   {total_urls}")
            print(f"  New:          {new_urls}")
            print(f"  Unchanged:    {unchanged}")
            print(f"  Deleted:      {deleted}")
            if backfill:
                print(f"  Backfill:     {backfill} (mapped earlier but never scraped)")
            if capped:
                print(f"  Max pages:    {config.max_pages} (would cap scraping)")
            print(f"\n  Estimated cost to scrape: ~{1 + scrape_cost} Firecrawl credits")
            print(f"    (1 credit for map already used + ~{scrape_cost} for {_plural(scrape_count, 'page')})")
            print(f"  Run type:     {'full re-scrape (--force-refresh)' if config.force_refresh else 'incremental (new pages only)'}")
            if scrape_count:
                info = get_remaining_credits(api_key)
                rem = info["remaining"] if info["status"] in ("ok", "no-credits") else None
                verdict = credit_verdict(rem, scrape_cost, config.min_credits)
                if rem is not None:
                    floor = f", floor {config.min_credits}" if config.min_credits else ""
                    print(f"  Credits:      {rem} now, about {rem - scrape_cost} after{floor}")
                if verdict == "short":
                    print("\n  The real run WOULD STOP: the key can't pay for this scrape.")
                elif verdict == "floor":
                    print(f"\n  The real run WOULD STOP: it would go below the {config.min_credits}-credit floor.")
            if scrape_count == 0 and deleted == 0:
                print(f"\n  Already up to date — nothing to scrape or remove.")
            elif scrape_count == 0:
                print(f"\n  Nothing to scrape; {_plural(deleted, 'page')} would be removed — rerun without --dry-run to apply.")
            else:
                print(f"\n  To proceed: rerun without --dry-run")
            sys.exit(0)

        # Step 2: Determine what to scrape
        if config.force_refresh:
            # Force refresh: scrape everything
            urls_to_scrape = map_result["urls"]
            existing_pages: list[dict] = []
            print(
                f"\n  Force refresh: will scrape all {len(urls_to_scrape)} URLs"
            )
        elif map_result["new_urls"]:
            # Incremental: only scrape new URLs, load existing from cache
            urls_to_scrape = map_result["new_urls"]
            existing_pages = load_existing_pages(
                map_result["unchanged_urls"], workspace_dir
            )
            print(
                f"\n  Incremental: scraping {_plural(len(urls_to_scrape), 'new URL')} "
                f"(reusing {_plural(len(existing_pages), 'cached page')})"
            )
        elif map_result["unchanged_urls"] and not map_result["new_urls"]:
            # No new URLs -- load everything from cache
            urls_to_scrape = []
            existing_pages = load_existing_pages(
                map_result["unchanged_urls"], workspace_dir
            )
            print(
                f"\n  No new URLs -- reusing {len(existing_pages)} cached pages"
            )
        else:
            # First run with no cached URLs: scrape everything
            urls_to_scrape = map_result["urls"]
            existing_pages = []
            print(
                f"\n  First run: will scrape all {len(urls_to_scrape)} URLs"
            )

        # Safety net: detect "unchanged" URLs with no cached scrape data.
        # This happens when a previous run saved the map cache but the scrape
        # was cancelled (e.g., interactive prompt timed out, crash mid-run).
        # Without this check, the pipeline would silently produce an empty/
        # incomplete skill folder because it thinks all URLs are "cached".
        if not config.force_refresh and map_result.get("unchanged_urls"):
            unscraped = unscraped_unchanged_urls(
                map_result["unchanged_urls"], existing_pages
            )
            if unscraped:
                urls_to_scrape.extend(unscraped)
                print(
                    f"\n  Found {_plural(len(unscraped), 'previously-mapped URL')} with "
                    f"no scrape data — adding to scrape queue"
                )

        # Apply max_pages limit if set (controls final skill folder size)
        if config.max_pages and len(urls_to_scrape) > config.max_pages:
            original_count = len(urls_to_scrape)
            urls_to_scrape = urls_to_scrape[:config.max_pages]
            print(
                f"\n  Max pages limit: limiting to first {_plural(config.max_pages, 'page')} "
                f"(discovered {original_count} URLs, will scrape {_plural(len(urls_to_scrape), 'page')})"
            )

        # Cost approval gate: ask before the expensive scrape step
        if urls_to_scrape:
            approved = prompt_cost_approval(
                urls_to_scrape,
                skill_output,
                auto_approve=config.yes,
                max_pages=config.max_pages,
            )
            if not approved:
                print_cancelled_message(config.domain)
                sys.exit(0)
            require_credits(api_key, len(urls_to_scrape) * CREDITS_PER_PAGE,
                            min_credits=config.min_credits, pages=len(urls_to_scrape),
                            full=config.force_refresh)

        # Step 2b: Batch scrape new URLs
        if urls_to_scrape:
            new_pages = batch_scrape(
                urls_to_scrape,
                api_key,
                workspace_dir,
                force_refresh=config.force_refresh,
            )
        else:
            new_pages = []
            print(f"\n  No URLs to scrape -- skipping batch step")

        pages = existing_pages + new_pages
        new_page_count = len(new_pages)

        # Save consolidated batch-response.json (backward compatibility)
        cache_path = os.path.join(workspace_dir, "batch-response.json")
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(pages, f, indent=2, ensure_ascii=False)
        print(f"  Cached scrape data to {cache_path}")

    # -------------------------------------------------------------------
    # Drop 404 / soft-404 pages so dead URLs never become skill content (issue #4).
    # A stale/broken sitemap can return error pages for URLs that no longer exist;
    # rejecting them here (every run, regardless of the sitemap) keeps the skill clean
    # and prevents re-pollution. The page_count==0 guard below still aborts a total wipeout.
    # -------------------------------------------------------------------
    pages, dropped_errors = drop_error_pages(pages)
    if dropped_errors:
        total_scraped = len(pages) + len(dropped_errors)
        print(f"\n  Skipped {_plural(len(dropped_errors), 'page')} "
              f"(404 / not-found / redirect alias) — not adding to the skill:")
        for url, reason in dropped_errors[:8]:
            print(f"    [{reason}] {url}")
        if len(dropped_errors) > 8:
            print(f"    ... and {len(dropped_errors) - 8} more")

        n_errors = sum(1 for _u, r in dropped_errors if not r.startswith("redirect"))
        ratio = n_errors / total_scraped if total_scraped else 0.0
        if ratio >= ERROR_PAGE_RATIO_WARN:
            print(f"\n  [QUALITY] {ratio:.0%} of scraped pages were error pages "
                  f"({len(dropped_errors)}/{total_scraped}). The site's sitemap is likely "
                  f"stale or broken — published skill keeps only the "
                  f"{_plural(len(pages), 'page')} that returned real content.")
            if not config.link_discovery:
                print("            (Tip: omit --no-link-discovery to recover real pages "
                      "the sitemap missed.)")

    # -------------------------------------------------------------------
    # Deletion: now that the scrape has told us which still-mapped URLs are dead,
    # run both kinds of dead page (map-absent + 404) through one debounce.
    # Skipped for --dry-run (pure preview) and --skip-scrape (no map, nothing to
    # compare against).
    # -------------------------------------------------------------------
    if map_result is not None and not config.dry_run:
        urls_to_delete = apply_page_deletions(
            state,
            workspace_dir,
            work_dir,
            pages_dir,
            map_result,
            [url for url, _reason in dropped_errors],
        )

    # -------------------------------------------------------------------
    # Step 3: Assemble
    # -------------------------------------------------------------------
    print(f"\n{'='*60}")
    print(f"STEP 3: Assemble -- building skill folder")
    print(f"{'='*60}")

    assembly = assemble_pages(pages, pages_dir)
    page_count = assembly["total"]
    breakdown = (f"{assembly['added']} added, {assembly['updated']} updated, "
                 f"{assembly['unchanged']} unchanged")
    if assembly["retained"]:
        # Files on disk this run didn't touch: pending-deletion pages awaiting the
        # debounce. Naming them keeps the total reconcilable with the breakdown.
        breakdown += f", {assembly['retained']} retained pending deletion"
    print(f"  {_plural(page_count, 'page file')} in {pages_dir}/ ({breakdown})")

    if page_count == 0:
        print(f"\n{'='*60}")
        print(f"ERROR: No pages assembled — skill folder would be empty")
        print(f"{'='*60}")
        print(f"  This usually means a previous run cached the map but the")
        print(f"  scrape was cancelled, timed out, or crashed.")
        print(f"")
        print(f"  To fix: rerun with --force-refresh")
        print(f"{'='*60}")
        sys.exit(1)

    # Extract site description with auto-extraction fallback
    site_description = extract_site_description(
        pages,
        config.domain,
        config.description if config.description else None,
    )
    print(f"  Site description: {site_description}")

    site_expansions = generate_site_expansions(pages)
    if site_expansions:
        print(f"  Generated site-specific query expansions")

    generate_skill_md(
        skill_output, config.domain, config.skill_name, site_description,
        page_count=page_count,
        site_expansions=site_expansions,
    )
    print(f"  Wrote SKILL.md")

    # Step 4: Resolve visibility (chosen for new repos, looked up for existing)
    # so the README and final orchestration can state it accurately.
    if not repo_existed:
        visibility = prompt_visibility(config.visibility, config.yes)
    else:
        visibility = get_repo_visibility(owner, repo_name)

    # Step 4: Generate repo scaffolding (README.md, dev/notes.md, .gitignore)
    print(f"\n{'='*60}")
    print(f"STEP 4: Scaffolding -- generating repo files")
    print(f"{'='*60}")
    _generate_repo_scaffolding(
        config, owner, repo_name, work_dir, visibility,
        page_count, new_page_count, total_urls_mapped,
    )

    # Step 5: Push to GitHub
    pushed = _run_git_push(
        config, owner, repo_name, work_dir, visibility, repo_existed, page_count,
    )

    # Step 6: Install skill from GitHub (unless skipped or push failed)
    installed = False
    if config.no_install:
        print(f"\n  Skipping install (--no-install)")
    elif not pushed:
        print(f"\n  Skipping install — push did not succeed")
    else:
        _run_install(owner, repo_name, config.skill_name)
        installed = True

    # Compute credit string for summary
    if config.skip_scrape:
        credits_str = "0 (reassembled from cache)"
    elif new_page_count == 0 and not config.force_refresh:
        credits_str = "~1 (map only, no new pages)"
    else:
        credits_str = (
            f"~{1 + new_page_count * 5} "
            f"(1 map + {_plural(new_page_count, 'page')} x 5 scrape)"
        )

    # Summary — clear, copy-paste orchestration for install + share + update.
    repo_url = f"https://github.com/{owner}/{repo_name}"
    install_cmd = f"npx skills add {owner}/{repo_name} -g --all"
    vis_label = f"  ({visibility})" if visibility else ""
    owner_flag = f" --owner {owner}" if config.owner else ""

    print(f"\n{'='*60}")
    print(f"DONE — your {config.domain} search skill is live on GitHub")
    print(f"{'='*60}")
    print(f"  Repo:         {repo_url}{vis_label}")
    print(f"  Pages:        {page_count}")
    print(f"  Credits used: {credits_str}")
    print(f"")
    if installed:
        print(f"  Installed for you:  ~/.agents/skills/{config.skill_name}/")
    else:
        print(f"  Install it (or let your agent do it on request):")
        print(f"    {install_cmd}")
        print(f"    -> installs to ~/.agents/skills/{config.skill_name}/")
    print(f"")
    print(f"  Share with teammates — send them this one command:")
    print(f"    {install_cmd}")
    print(f"    {_share_note(visibility)}")
    print(f"")
    print(f"  Update later (clones the repo, scrapes only new pages, deletes removed):")
    print(f"    python pipeline.py https://{config.domain}{owner_flag}")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
