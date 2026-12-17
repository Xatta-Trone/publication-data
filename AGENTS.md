# AGENTS.md

Instructions for AI agents (and humans) working on this repository. Read this
first, then `README.md` for setup. Keep this file current when you change how
the pipeline works.

## What this repo is

A daily pipeline that collects one researcher's scholarly record and publishes
it as JSON plus a viewer page on GitHub Pages:

- **Live site:** https://xatta-trone.github.io/publication-data/
- **Repo:** https://github.com/Xatta-Trone/publication-data
- **Owner's identifiers:** ORCID iD in `data/meta.json`, Scholar id in secrets.

ORCID is the source of truth for *what is published*. Crossref, OpenAlex and
Google Scholar enrich it. Preprints are shown but **never counted**.

## Layout

```
run_all.py            entry point: runs pipeline/ in order, writes change report, builds public/
pipeline/             one script per step (each runnable on its own)
  fetch_orcid.py        ORCID works + peer reviews          -> data/works.json, data/peer_reviews.json, data/raw/
  fetch_crossref.py     Crossref record per DOI             -> data/crossref/<urlencoded-doi>.json
  fetch_openalex.py     OpenAlex record per DOI             -> data/openalex/<urlencoded-doi>.json
  fetch_journals.py     journal name per peer-review ISSN   -> data/journals/<ISSN>.json
  fetch_scholar.py      Scholar profile page (1 request,    -> data/scholar/profile.json
                        SerpApi fallback when blocked)         (+ serpapi.json, serpapi_usage.json)
  fetch_covers.py       venue covers + co-author photos     -> data/covers/<key>.jpg|.svg, data/photos/<user>.jpg,
                                                               manual_review.json (repo root)
  summarize.py          joins everything                    -> data/publications.json, preprints.json,
                                                               peer_reviews_public.json, summary.json,
                                                               other_works.json, authorship.csv
  fetch_other_works.py  full authors for Scholar-only works -> data/other_works_meta/<scholar_id>.json
site/index.html       viewer page (plain HTML/CSS/JS, no build, no dependencies)
site/covers/          covers added by hand (originals; the owner's only input folder)
manual_review.json    what still needs the owner (single source; rewritten by fetch_covers.py)
data/                 cache + intermediate outputs, committed so runs are incremental
  data/covers/          processed covers (240x320) + index.json (where each came from)
public/               built from data/ + site/ every run (run_all.build_public); NOT in git
                      (.gitignore), deployed as the Pages artifact. Rebuild locally:
                      python run_all.py --build-only
.github/workflows/update.yml   daily 06:23 UTC + manual "Run workflow"
```

Every script finds the repo root with `Path(__file__).resolve().parent.parent`
and loads `.env` from there. Run them from anywhere.

## Run order and why

`run_all.py` runs: orcid → crossref → openalex → journals → scholar → covers →
**summarize → other_works → summarize**. Summarize runs twice because the first
pass writes `data/other_works.json` (Scholar entries not on ORCID), which
`fetch_other_works.py` reads; the second pass merges the looked-up authors.

Critical steps (`fetch_orcid`, `fetch_crossref`, `summarize`) fail the run.
Optional steps (`openalex`, `journals`, `scholar`, `covers`, `other_works`) are marked
"skipped" and the previous cached data is used. Keep that split: a flaky
enrichment source must never block publishing.

## Caching rules (do not break these)

| Data | Refetched when | Key |
|---|---|---|
| ORCID full records | put-code is new, or its `last-modified-date` changed (`--full` forces all) | put-code |
| Crossref | never once saved (delete the file to refetch); 404s listed in `_not_found.json` | DOI, lowercased, URL-encoded |
| OpenAlex | older than `OPENALEX_MAX_AGE_DAYS` (workflow: 0.8); misses retried daily | same as Crossref |
| Journal names | never once saved | ISSN, uppercased |
| Scholar (direct or SerpApi) | older than `SCHOLAR_MAX_AGE_HOURS` (workflow: 20) | single file |
| Venue covers | never once saved (delete to refresh); misses retried after 30 days; `site/covers/<key>.*` (manual) wins and is re-processed when changed | `fetch_covers.cover_key()`: ISSN, `ieee-<punumber>`, `nap-<id>`, `acm-<id>`, `isbn-<n>` |
| Co-author photos | older than 30 days | Scholar user id |
| Other-works metadata | never once found; misses retried after 7 days | Scholar `citation_for_view` id |

The workflow commits `data/` and `manual_review.json` back to the repo after
each run; that is what makes the next run incremental on a fresh runner.
`public/` is not committed: it is rebuilt from scratch (old files removed) and
uploaded as the Pages artifact in the same job.

## Rules that must hold

- **Secrets:** never write `.env` values (client secret, API key, email) into
  `data/`, `public/`, logs or commits. `CROSSREF_MAILTO` is sent to Crossref
  only as a request parameter and is never stored. Check after changes:
  scan `data/` and `public/` for the values in `.env`.
- **Google Scholar:** exactly one request per run, to
  `/citations?user=<id>&pagesize=100`, which `robots.txt` allows. Do not add
  paging (`cstart=`), per-article pages (`view_op=view_citation`), proxies,
  rotating user agents, or CAPTCHA handling. On a CAPTCHA/403/429 the script
  falls back to SerpApi if `SERPAPI_KEY` is set, otherwise it exits and keeps
  the old data. Full author lists for Scholar-only works come from
  arXiv / OpenAlex / Crossref instead (`fetch_other_works.py`).
- **SerpApi budget (250 searches/month plan):** at most one search per run,
  only after the direct request failed and only when the cache is stale. Never
  page (`start=`), never call per-article or `cites` engines. Guards: local
  monthly counter `data/scholar/serpapi_usage.json` vs `SERPAPI_MONTHLY_LIMIT`
  (workflow: 200), and the free `account.json` check vs `SERPAPI_RESERVE` (20).
  `SERPAPI_KEY` is a secret: SerpApi errors are reported by status code, never
  by URL, and `search_metadata` is stripped before saving `serpapi.json`.
  `profile.json → source` says which path produced the data.
- **Preprints are not counted.** `summarize.is_preprint()` (Crossref type
  `posted-content`/`preprint`, or venue mentions arXiv/SSRN/Research Square/…)
  moves a work to `preprints.json`. All counts, journal lists and citation
  totals in `summary.json` use non-preprints only. Everything on Scholar but not
  on ORCID also goes to `preprints.json` (`kind`: `preprint` or `other`).
- **Published preprints leave the preprint list.** `summarize.link_preprints()`
  attaches a preprint to a publication (as `preprint_versions`) when an
  identifier matches — the preprint's DOI/arXiv id appears in the publication's
  OpenAlex `locations` or Crossref `relation`, or arXiv lists the journal DOI
  (`published_doi`) — or, as a fallback, titles match (ratio ≥ 0.90) **and** ≥ 2
  author surnames are shared. Linked ones are recorded in
  `data/preprints_published.json` and reported as "Preprints now published" in
  the run summary. `fetch_other_works.py` re-checks preprint metadata weekly so
  arXiv's journal DOI is noticed. When Scholar lists a preprint and its journal
  version separately, `match_scholar` gives the ORCID work the non-preprint entry.
- **Finding the owner in author lists:** ORCID iD match first; otherwise a name
  match against spellings learned from the iD-matched papers
  (`summary.json → name_variants_matched`). Never hard-code the name. A name
  match must be unique within a paper, otherwise the position is "unresolved".
- **Co-authors** (`summary.json → co_authors`, `summarize.co_author_counts()`):
  counted publications only; group authors (Crossref author without `family`,
  flagged `org: true`) are skipped. One person = same ORCID iD, else same name
  with spaces removed or same first + last name. Per person: `papers`,
  `papers_i_am_not_first`, `papers_they_are_first`, plus `scholar_user` and
  `photo` (relative `photos/<id>.jpg`, or Google's URL) when Scholar lists them.
- **Covers and photos:** covers are made for every venue published in
  (journals, proceedings, reports) and every journal reviewed for
  (`data/journals/`; one Crossref sample-article lookup finds the Springer id /
  IEEE number when needed). Sources: Elsevier (`ars.els-cdn.com/content/image/X<ISSN>.jpg`)
  Springer/Nature (`media.springernature.com/.../cover/journal/<id>.jpg`) and
  IEEE (punumber from the Crossref full-text link → Xplore's public
  `rest/publication/home/metadata?pubid=` → `coverImage`). Taylor & Francis,
  SAGE and ACM pages return 403 (bot protection: do not work around it) and
  their ScholarOne / Editorial Manager sites only have wordmark banners, so add
  those by hand. **`manual_review.json`** (repo root) lists every venue still
  without a cover (`status: needed` / `error: ...`): the owner either pastes a
  direct image link into `image_url` or saves a file at `put_file_at`
  (`site/covers/<key>.jpg|png|webp|gif|svg`); the next run processes it and
  sets `status: done` (link-based entries stay listed so the link can be
  changed). The script rewrites the file only when something changes and keeps
  the owner's `image_url` values; the workflow commits it. A failed link is not
  retried until it changes. SVGs are sanitized (scripts, `on*` handlers,
  `foreignObject`, non-local `href` removed) and stored as `<key>.svg`. National Academies Press reports: `nap.nationalacademies.org/cover/<id>/450`.
  Manual files must go in `site/covers/`, never in `data/covers/` (the output
  folder; a file there is taken as already processed) or `public/` (rebuilt and
  not committed). `manual_review.json` is also the only record of pending
  covers: `last_tried` (automatic sources retried after 30 days) and
  `failed_url` (a broken link isn't retried until changed) live in its entries. Every cover is
  center-cropped to 240×320 (3:4); the page shows a text tile when none exists.
  Co-author photos are the people in Scholar's "Co-authors" sidebar (parsed from
  the same single profile request / SerpApi answer, never an extra Scholar page),
  saved at 96×96 and served from `public/photos/`, matched to `co_authors` by
  first + last name. Both are copied into `public/` by `build_public`.
- **Venue order:** journal, other-venue and peer-review lists are sorted by count,
  then alphabetically ignoring case (`summarize.by_count_then_name()`); the
  viewer shows them in that order.
- **Matching Scholar to ORCID works:** normalized title, `SequenceMatcher`
  ratio ≥ 0.92, each Scholar entry used once.
- **Peer reviews:** publish journal/date/role/publisher only. The reviewed
  manuscript is confidential and is not in the data anyway.
- **Public output:** only the files in `run_all.PUBLIC_FILES` plus
  `last_run.json`, `manual_review.json`, `index.html`, `.nojekyll`,
  `covers/*.jpg|svg`, `photos/*.jpg`. The page shows a "Needs review" tab
  (with a count) only while `manual_review.json` has entries whose status is
  not `done`. No raw API dumps.

## Dates

- `date_online` (display): Crossref `published-online` if it has a day →
  publisher history assertion (`first_online`/`published`) → full
  `published-print` if earlier than DOI registration (conference papers) →
  `created` (DOI registration; Elsevier only deposits year-month, and its DOI is
  registered when the article goes online). `date_online_source` says which.
- `date_issue` (citation): `published-print` or `issued`, often year-month only.
- `date_created`: Crossref `created`; `publications.json` is sorted by it, newest first.

## Public JSON contracts (the viewer and any external site depend on these)

- `publications.json`: list of works — `doi, title, type, venue, year,
  date_online, date_issue, date_created, url, authors[{name, orcid, is_me}],
  my_position, volume, issue, pages, citations_scholar, citations_openalex,
  citations_crossref, is_open_access, oa_url, abstract, primary_topic, keywords,
  citations_by_year, scholar_url, is_preprint, preprint_links[{url, source}],
  cover` (relative `covers/<key>.jpg` or `.svg`, or null; journals, proceedings, reports)
  (earlier versions known to OpenAlex), and `preprint_versions[...]` when a
  preprint from our own list was linked to it. The viewer does not show these
  preprint links for published items that have a DOI (the data keeps them).
- `preprints.json`: same core fields plus `listed_on` (`orcid`/`scholar`),
  `kind`, `authors_text` (Scholar's shortened list when full authors unknown).
- `peer_reviews.json`: `total, unique_journals, by_year, by_journal[{journal,
  issns, publisher, reviews, by_year, cover}], reviews[{journal, issn, publisher, date,
  year, role, type, verified_by}]`.
- `summary.json`: counts (`author_position`, `journals`, `by_type`),
  `co_authors{unique, unique_when_i_am_not_first, papers_i_am_not_first,
  list[{name, orcid, papers, papers_i_am_not_first, papers_they_are_first,
  scholar_user, photo}]}`, `journal_covers{venue: path}`,
  `citations{scholar, openalex, crossref}`, `scholar_profile`, `peer_reviews`.
- `last_run.json`: per-step status and `changes` (new works/preprints/reviews,
  citation changes).

Adding fields is fine. Renaming or removing one breaks `site/index.html` and
any site reading these files — update both together.

## Working on it

```
pip install -r requirements.txt
python run_all.py                      # full run (needs .env, see .env.example)
python pipeline/summarize.py           # rebuild outputs from cache, no network
python run_all.py --build-only         # rebuild public/ from data/, no network
python -m http.server 8765 --directory public   # view the page at localhost:8765
```

- After changing `site/index.html`, run `python run_all.py --build-only` and check the page in a browser, light and dark mode and
  at phone width. It must not be opened via `file://` (fetch needs HTTP).
- After changing a pipeline step, run it twice: the second run should fetch
  nothing new (check the "fetched / skipped" counts).
- To trigger the GitHub run: `gh workflow run update.yml -R Xatta-Trone/publication-data`,
  then `gh run watch -R Xatta-Trone/publication-data`. The job summary shows the change report.
- Windows console: set `PYTHONIOENCODING=utf-8` when printing titles.

## Known gaps / next steps

- **Scholar from GitHub Actions** is blocked (HTTP 403, datacenter IPs), so
  the daily run uses the SerpApi fallback. If SerpApi is out of budget, the
  run reuses the last Scholar data. Check `last_run.json` → step
  `fetch_scholar.py` and `data/scholar/profile.json → source`.
- **Covers missing:** see `manual_review.json` (currently ICDMW 2025, the ACM
  SpatialConnect '25 workshop and Traffic Injury Prevention).
- **Abstracts** are missing for ~half the papers (Elsevier deposits none).
  Could add a hand-maintained overrides file.
- **Manual overrides** (featured papers, code/data links, corresponding
  author, plain-language summaries) are not implemented yet. Suggested: a
  `overrides.json` keyed by DOI, merged in `summarize.py`.
- **PINNs survey** (Scholar-only) is not indexed by arXiv/OpenAlex/Crossref,
  so only Scholar's shortened author list is known; it is retried weekly.
- **Owner's personal website** is not wired up yet; it can fetch the JSON from
  the live site (GitHub Pages sends `Access-Control-Allow-Origin: *`).
- Works missing from ORCID show up in `preprints.json` with `listed_on:
  "scholar"`; adding them to ORCID moves them into the counted list.
