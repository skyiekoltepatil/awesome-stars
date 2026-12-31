#!/usr/bin/env python3
"""Sync GitHub starred repositories into data/catalog.json and regenerate README.md.

Zero external dependencies (Python 3.9+ stdlib only).

Usage:
  python3 scripts/sync_stars.py                 # append-only: add new stars & refresh metadata, keep all past entries
  python3 scripts/sync_stars.py --check         # dry-run: report changes without writing
  python3 scripts/sync_stars.py --input f.jsonl # load stars from a JSONL snapshot
  python3 scripts/sync_stars.py --sync-unstarred # opt-in: move repos not in GitHub Stars to Previously Starred
  python3 scripts/sync_stars.py --prune         # opt-in: delete unstarred repos from catalog.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = ROOT / "data" / "catalog.json"
README_PATH = ROOT / "README.md"


def parse_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        if 'rel="next"' in part:
            m = re.search(r"<([^>]+)>", part)
            if m:
                return m.group(1)
    return None


def build_ssl_context() -> ssl.SSLContext:
    """Use default CA bundle, falling back to /etc/ssl/cert.pem on python.org macOS builds."""
    paths = ssl.get_default_verify_paths()
    if paths.cafile or paths.capath:
        return ssl.create_default_context()
    for fallback in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
        if Path(fallback).is_file():
            return ssl.create_default_context(cafile=fallback)
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def fetch_starred(owner: str, token: str | None = None) -> list[dict[str, Any]]:
    url: str | None = f"https://api.github.com/users/{owner}/starred?per_page=100"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "awesome-stars-sync",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    ssl_ctx = build_ssl_context()
    results: list[dict[str, Any]] = []
    while url:
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30, context=ssl_ctx) as resp:
                page = json.loads(resp.read().decode("utf-8"))
                for item in page:
                    results.append(normalize_github_repo(item))
                url = parse_next_link(resp.headers.get("Link"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"GitHub API error {exc.code} for {url}: {body[:300]}") from exc
    return results


def normalize_github_repo(raw: dict[str, Any]) -> dict[str, Any]:
    lic = raw.get("license")
    if isinstance(lic, dict):
        lic_id = lic.get("spdx_id")
    else:
        lic_id = lic
    if lic_id in ("", "NOASSERTION"):
        lic_id = None if lic_id == "" else lic_id
    return {
        "full_name": raw["full_name"],
        "html_url": raw["html_url"],
        "description": (raw.get("description") or "").strip(),
        "language": raw.get("language") or None,
        "topics": sorted(set(raw.get("topics") or [])),
        "stargazers_count": int(raw.get("stargazers_count") or 0),
        "archived": bool(raw.get("archived", False)),
        "updated_at": raw.get("updated_at") or "",
        "homepage": (raw.get("homepage") or "").strip(),
        "license": lic_id,
    }


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(normalize_github_repo(json.loads(line)))
    return rows


def categorize_repo(repo: dict[str, Any], categories: list[dict[str, Any]]) -> str:
    """Assign the best category ID using weighted keyword matching on name, topics, and description."""
    name_l = repo["full_name"].lower()
    desc_l = (repo.get("description") or "").lower()
    topics = {t.lower() for t in (repo.get("topics") or [])}
    lang_l = (repo.get("language") or "").lower()
    haystack = f"{name_l} {desc_l} {' '.join(topics)}"

    best_id = categories[-1]["id"]
    best_score = 0

    for cat in categories:
        score = 0
        for kw in cat.get("keywords", []):
            kw_l = kw.lower()
            pattern = r"(?<![a-z0-9])" + re.escape(kw_l) + r"(?![a-z0-9])"
            if kw_l in topics:
                score += 4
            elif re.search(pattern, name_l):
                score += 3
            elif re.search(pattern, desc_l):
                score += 2
            elif kw_l in haystack and len(kw_l) >= 5:
                score += 1
        for lang_kw in cat.get("languages", []):
            if lang_l == lang_kw.lower():
                score += 1
        if score > best_score:
            best_score = score
            best_id = cat["id"]

    return best_id


def build_auto_explanation(repo: dict[str, Any]) -> str:
    desc = (repo.get("description") or "").strip()
    if desc:
        if desc[-1] not in ".!?":
            desc += "."
        return desc
    parts = []
    if repo.get("language"):
        parts.append(f"{repo['language']} project")
    else:
        parts.append("GitHub repository")
    if repo.get("topics"):
        parts.append("tagged " + ", ".join(repo["topics"][:5]))
    return " ".join(parts) + ". (Auto-added from stars — refine explanation when convenient.)"


def format_stars(count: int) -> str:
    if count >= 1000:
        val = count / 1000.0
        return f"{val:.1f}k" if val < 100 else f"{int(round(val))}k"
    return str(count)


def escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def slugify_heading(title: str) -> str:
    slug = title.lower()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"\s+", "-", slug.strip())
    return slug


def sync_catalog(
    catalog: dict[str, Any],
    fetched: list[dict[str, Any]],
    today: str,
    prune: bool = False,
    sync_unstarred: bool = False,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Merge live GitHub stars into the permanent catalog.

    Append-only by default: GitHub Stars is treated as a temporary staging inbox.
    Past catalog entries are ALWAYS kept active in their curated categories even after
    being unstarred on GitHub. Duplicate owner/repo names are prevented case-insensitively.
    """
    categories = catalog["categories"]
    valid_cat_ids = {c["id"] for c in categories}
    existing_repos: dict[str, dict[str, Any]] = catalog.get("repos", {})
    existing_by_lower: dict[str, str] = {k.lower(): k for k in existing_repos}

    # Deduplicate fetched stars case-insensitively as well
    fetched_map: dict[str, dict[str, Any]] = {}
    for r in fetched:
        lk = r["full_name"].lower()
        if lk not in fetched_map:
            fetched_map[lk] = r

    added: list[str] = []
    removed: list[str] = []
    updated_repos: dict[str, dict[str, Any]] = {}

    for lk, fresh in fetched_map.items():
        if lk in existing_by_lower:
            prev_key = existing_by_lower[lk]
            prev = existing_repos[prev_key]
            canonical_name = fresh["full_name"]
            cat_id = prev.get("category")
            if cat_id not in valid_cat_ids:
                cat_id = categorize_repo(fresh, categories)
            updated_repos[canonical_name] = {
                **fresh,
                "category": cat_id,
                "explanation": prev.get("explanation") or build_auto_explanation(fresh),
                "added_at": prev.get("added_at") or today,
                "auto_categorized": bool(prev.get("auto_categorized", False)),
                "unstarred": False,
            }
        else:
            canonical_name = fresh["full_name"]
            cat_id = categorize_repo(fresh, categories)
            updated_repos[canonical_name] = {
                **fresh,
                "category": cat_id,
                "explanation": build_auto_explanation(fresh),
                "added_at": today,
                "auto_categorized": True,
                "unstarred": False,
            }
            added.append(canonical_name)

    for full_name, prev in existing_repos.items():
        if full_name.lower() not in fetched_map:
            if prune:
                if not prev.get("unstarred", False):
                    removed.append(full_name)
                continue
            if sync_unstarred:
                if not prev.get("unstarred", False):
                    removed.append(full_name)
                updated_repos[full_name] = {
                    **prev,
                    "unstarred": True,
                }
            else:
                # Permanent archive mode (default): keep every past entry active right where it lives
                updated_repos[full_name] = dict(prev)

    new_catalog = {
        "owner": catalog["owner"],
        "last_synced": today,
        "categories": categories,
        "repos": dict(sorted(updated_repos.items(), key=lambda kv: kv[0].lower())),
    }
    return new_catalog, sorted(added), sorted(removed)


def render_readme(catalog: dict[str, Any]) -> str:
    owner = catalog["owner"]
    last_synced = catalog["last_synced"]
    categories = catalog["categories"]
    all_repos = catalog["repos"]

    active_repos = [r for r in all_repos.values() if not r.get("unstarred", False)]
    unstarred_repos = [r for r in all_repos.values() if r.get("unstarred", False)]
    auto_added = sorted(
        [r for r in active_repos if r.get("auto_categorized", False)],
        key=lambda r: (r.get("added_at", ""), r["full_name"].lower()),
        reverse=True,
    )

    by_cat: dict[str, list[dict[str, Any]]] = {c["id"]: [] for c in categories}
    for r in active_repos:
        cid = r["category"]
        if cid not in by_cat:
            cid = categories[-1]["id"]
        by_cat[cid].append(r)
    for cid in by_cat:
        by_cat[cid].sort(key=lambda r: (-r.get("stargazers_count", 0), r["full_name"].lower()))

    lines: list[str] = []
    lines.append(f"# Awesome Stars — @{owner}")
    lines.append("")
    lines.append(
        f"A curated, automatically organized catalog of every GitHub repository starred by "
        f"[@{owner}](https://github.com/{owner}), with plain-English explanations, metadata, "
        f"and automatic daily syncing when new repos are starred."
    )
    lines.append("")
    lines.append(f"**{len(active_repos)} starred repositories** across **{sum(1 for c in categories if by_cat[c['id']])} categories** "
                 f"· Last synced: `{last_synced}`")
    lines.append("")
    lines.append("> **Note:** This repo stores an organized list and structured JSON catalog "
                 "([`data/catalog.json`](data/catalog.json)) rather than vendoring or submoduling upstream repositories.")
    lines.append("")

    # Table of Contents
    lines.append("## Contents")
    lines.append("")
    if auto_added:
        lines.append(f"- [Recently Auto-Organized](#recently-auto-organized) ({len(auto_added)})")
    for cat in categories:
        count = len(by_cat[cat["id"]])
        if count == 0:
            continue
        heading_text = cat["title"]
        anchor = slugify_heading(heading_text)
        lines.append(f"- [{heading_text}](#{anchor}) ({count})")
    lines.append("- [Auto-Sync and Organization](#auto-sync-and-organization)")
    lines.append("")

    # Highlight newly auto-organized stars if any exist
    if auto_added:
        lines.append("## Recently Auto-Organized")
        lines.append("")
        lines.append(
            "These newly starred repositories were detected automatically and placed into their "
            "best-matching category below. Edit their `explanation` or `category` in "
            "`data/catalog.json` (and set `auto_categorized` to `false`) to lock in custom notes."
        )
        lines.append("")
        cat_titles = {c["id"]: c["title"] for c in categories}
        for r in auto_added:
            lines.append(
                f"- [{r['full_name']}]({r['html_url']}) → **{cat_titles.get(r['category'], r['category'])}** "
                f"(added `{r.get('added_at', last_synced)}`)"
            )
        lines.append("")

    # Category sections
    for cat in categories:
        items = by_cat[cat["id"]]
        if not items:
            continue
        lines.append(f"## {cat['title']}")
        lines.append("")
        lines.append(f"*{cat['description']}*")
        lines.append("")
        lines.append("| Repository | Explanation | Language | Stars | License |")
        lines.append("| --- | --- | :---: | :---: | :---: |")
        for r in items:
            name_cell = f"[{r['full_name']}]({r['html_url']})"
            if r.get("homepage"):
                hp = r["homepage"]
                if not hp.startswith(("http://", "https://")):
                    hp = "https://" + hp
                if hp.rstrip("/").lower() != r["html_url"].rstrip("/").lower():
                    name_cell += f" · [site]({hp})"
            if r.get("archived"):
                name_cell += " *(archived)*"
            expl = escape_md_cell(r.get("explanation") or "")
            lang = escape_md_cell(r.get("language") or "—")
            stars = format_stars(int(r.get("stargazers_count") or 0))
            raw_lic = r.get("license")
            lic = "Custom" if raw_lic == "NOASSERTION" else escape_md_cell(raw_lic or "—")
            lines.append(f"| {name_cell} | {expl} | {lang} | {stars} | {lic} |")
        lines.append("")

    if unstarred_repos:
        unstarred_repos.sort(key=lambda r: r["full_name"].lower())
        lines.append("<details>")
        lines.append(f"<summary><strong>Previously Starred ({len(unstarred_repos)})</strong></summary>")
        lines.append("")
        for r in unstarred_repos:
            lines.append(f"- [{r['full_name']}]({r['html_url']}) — {r.get('explanation', '')}")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    # Auto-sync documentation
    lines.append("## Auto-Sync and Organization")
    lines.append("")
    lines.append("New stars are picked up and categorized automatically by "
                 "[`.github/workflows/sync-stars.yml`](.github/workflows/sync-stars.yml), which runs daily "
                 "at `04:00 UTC` (and can also be triggered manually from the **Actions** tab).")
    lines.append("")
    lines.append("How it works:")
    lines.append("")
    lines.append("1. [`scripts/sync_stars.py`](scripts/sync_stars.py) queries the public GitHub API for "
                 f"`@{owner}`'s starred repositories (Python stdlib only, zero extra dependencies).")
    lines.append("2. **Append-only archive:** this repository is the permanent master list while GitHub Stars "
                 "acts as a temporary staging inbox. Existing entries stay active in their curated categories "
                 "even if you later unstar them on GitHub.")
    lines.append("3. Newly starred repos are deduplicated case-insensitively (never added twice), assigned to the "
                 "closest category using keyword/topic scoring, flagged with `auto_categorized: true`, and listed "
                 "under **Recently Auto-Organized** until curated.")
    lines.append("4. Use `--sync-unstarred` only if you explicitly want unstarred repos moved into **Previously Starred**, "
                 "or `--prune` to delete them.")
    lines.append("")
    lines.append("Run locally at any time:")
    lines.append("")
    lines.append("```bash")
    lines.append("python3 scripts/sync_stars.py --check   # preview changes without writing")
    lines.append("python3 scripts/sync_stars.py           # update data/catalog.json and README.md")
    lines.append("```")
    lines.append("")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync GitHub stars into catalog.json and README.md")
    parser.add_argument("--input", type=Path, help="Read starred repos from a local JSONL file instead of the API")
    parser.add_argument("--check", action="store_true", help="Dry run: print changes without modifying files")
    parser.add_argument("--sync-unstarred", action="store_true", help="Opt-in: mark repos missing from GitHub Stars as unstarred")
    parser.add_argument("--prune", action="store_true", help="Opt-in: remove unstarred repos instead of keeping them")
    parser.add_argument("--date", help="Override sync date (YYYY-MM-DD); defaults to UTC today")
    args = parser.parse_args()

    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    today = args.date or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")

    if args.input:
        fetched = load_jsonl(args.input)
    else:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        fetched = fetch_starred(catalog["owner"], token=token)

    new_catalog, added, removed = sync_catalog(
        catalog,
        fetched,
        today=today,
        prune=args.prune,
        sync_unstarred=args.sync_unstarred,
    )

    old_readme = README_PATH.read_text(encoding="utf-8") if README_PATH.exists() else ""
    new_readme = render_readme(new_catalog)

    # Only bump last_synced when data or readme actually changed (ignoring date-only churn)
    catalog_no_date_old = {k: v for k, v in catalog.items() if k != "last_synced"}
    catalog_no_date_new = {k: v for k, v in new_catalog.items() if k != "last_synced"}
    data_changed = catalog_no_date_old != catalog_no_date_new
    if not data_changed and old_readme != "":
        new_catalog["last_synced"] = catalog.get("last_synced", today)
        new_readme = render_readme(new_catalog)

    readme_changed = new_readme != old_readme

    print(f"Fetched: {len(fetched)} starred repos")
    print(f"Added:   {len(added)}" + (f" -> {', '.join(added)}" if added else ""))
    print(f"Removed: {len(removed)}" + (f" -> {', '.join(removed)}" if removed else ""))
    print(f"Changed: catalog={data_changed}, readme={readme_changed}")

    if args.check:
        return 0

    if data_changed or not CATALOG_PATH.exists():
        CATALOG_PATH.write_text(json.dumps(new_catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if readme_changed or not README_PATH.exists():
        README_PATH.write_text(new_readme, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
