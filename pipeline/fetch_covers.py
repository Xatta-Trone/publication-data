"""Journal cover thumbnails, one per journal, all cropped to the same size.

For every journal article in the Crossref cache (data/crossref/), the journal is
keyed by its first Crossref ISSN. Covers come from, in order:

  1. site/covers/<ISSN>.(jpg|jpeg|png|webp)   a file you add by hand (any of the
     journal's ISSNs); use this for publishers without a public cover URL
     (Taylor & Francis, SAGE, IEEE, ACM). Re-processed when the file content changes.
  2. Elsevier      https://ars.els-cdn.com/content/image/X<ISSN digits>.jpg
  3. Springer / Nature (DOI 10.1007/sNNNNN-... or 10.1038/sNNNNN-...)
                   https://media.springernature.com/w306/springer-static/cover/journal/NNNNN.jpg
  4. IEEE          the journal's number from the Crossref full-text link
                   (.../ielx8/<punumber>/...), then IEEE Xplore's public
                   /rest/publication/home/metadata?pubid=<punumber> -> coverImage

Not available automatically (checked 2026-11): Taylor & Francis, SAGE and ACM
journal pages answer 403 to scripts (bot protection; not worked around), and
their ScholarOne / Editorial Manager submission sites only have small
landscape wordmark banners, not covers. Add those by hand (1.).

Each cover is center-cropped to 3:4 and saved as data/covers/<ISSN>.jpg
(240 x 320 px). Saved covers are never re-downloaded (delete the file to
refresh). Journals with no cover are listed in data/covers/_missing.json and
retried after 30 days. data/covers/index.json maps ISSN -> {journal, source}.

Also saves the Google Scholar profile photos of the co-authors listed in
data/scholar/profile.json ("Co-authors" sidebar) as data/photos/<user>.jpg
(96 x 96 px), so the page serves them itself instead of hotlinking Google.
Refreshed after 30 days; on failure the old photo (or the remote URL) is used.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent.parent  # repo root (scripts live in pipeline/)
CROSSREF = ROOT / "data" / "crossref"
OUT = ROOT / "data" / "covers"
MANUAL = ROOT / "site" / "covers"
SIZE = (240, 320)
RETRY_AFTER = timedelta(days=30)
PHOTOS = ROOT / "data" / "photos"
PHOTO_MAX_AGE = timedelta(days=30)
UA = "publication-data/1.0 (journal cover thumbnails; one request per journal, cached)"


def cover_key(m: dict) -> str | None:
    """File name (without .jpg) for the cover of a Crossref record's venue.

    Journals: first Crossref ISSN. Proceedings / books: IEEE proceedings number
    (ieee-<punumber>), National Academies Press book (nap-<id>), ACM proceedings
    DOI (acm-<id>), otherwise ISBN (isbn-<digits>). Shared with summarize.py.
    """
    doi = (m.get("DOI") or "").lower()
    if m.get("type") == "journal-article":
        return (m.get("ISSN") or [""])[0].upper() or None
    links = [l.get("URL") or "" for l in m.get("link") or []]
    pub = next((x.group(1) for l in links if (x := re.search(r"ieee\.org/ielx?\d*/(\d+)/", l))), None)
    if pub:
        return f"ieee-{pub}"
    if x := re.match(r"10\.17226/(\d+)", doi):
        return f"nap-{x.group(1)}"
    if x := re.match(r"10\.1145/(\d+)\.\d+", doi):
        return f"acm-{x.group(1)}"
    isbn = re.sub(r"\D", "", (m.get("ISBN") or [""])[0])
    return f"isbn-{isbn}" if isbn else None


def venues() -> dict[str, dict]:
    """key -> {name, aliases, publisher, doi, links, kind} for every published venue
    (Crossref cache) and every journal reviewed for (data/journals/)."""
    out: dict[str, dict] = {}
    for p in sorted(CROSSREF.glob("*.json")):
        if p.name.startswith("_"):
            continue
        m = json.loads(p.read_text(encoding="utf-8")).get("message") or {}
        key = cover_key(m)
        if not key or m.get("type") in ("posted-content", "preprint"):
            continue
        name = html.unescape((m.get("container-title") or [""])[0]) or html.unescape((m.get("title") or [""])[0])
        out.setdefault(key, {"name": name or key, "aliases": [i.upper() for i in m.get("ISSN") or []],
                             "publisher": m.get("publisher") or "", "doi": m.get("DOI") or "",
                             "links": [l.get("URL") or "" for l in m.get("link") or []], "kind": "published"})
    known = {a for v in out.values() for a in v["aliases"]}
    for p in sorted((ROOT / "data" / "journals").glob("*.json")):
        j = json.loads(p.read_text(encoding="utf-8"))
        issns = [i.upper() for i in j.get("issns") or [j["issn"]]]
        if not j.get("title") or known & set(issns):
            continue
        known |= set(issns)
        out[issns[0]] = {"name": html.unescape(j["title"]), "aliases": issns, "publisher": j.get("publisher") or "",
                         "doi": "", "links": [], "kind": "reviewed"}
    return out


def sample_work(session: requests.Session, issns: list[str]) -> tuple[str, list[str]]:
    """DOI + full-text links of one article of a journal (Crossref), to find a
    Springer journal id or IEEE publication number for a journal we only review for."""
    mailto = os.getenv("CROSSREF_MAILTO")
    for issn in issns:
        try:
            r = session.get(f"https://api.crossref.org/journals/{issn}/works",
                            params={"rows": 1, "select": "DOI,link", **({"mailto": mailto} if mailto else {})},
                            timeout=30)
            items = r.json()["message"]["items"] if r.status_code == 200 else []
        except (requests.RequestException, ValueError, KeyError):
            items = []
        if items:
            return items[0].get("DOI") or "", [l.get("URL") or "" for l in items[0].get("link") or []]
    return "", []


def ieee_cover(session: requests.Session, links: list[str]) -> str | None:
    pub = next((m.group(1) for l in links if (m := re.search(r"ieee\.org/ielx?\d*/(\d+)/", l))), None)
    if not pub:
        return None
    try:
        r = session.get("https://ieeexplore.ieee.org/rest/publication/home/metadata", params={"pubid": pub},
                        headers={"Referer": f"https://ieeexplore.ieee.org/xpl/RecentIssue.jsp?punumber={pub}"},
                        timeout=30)
        path = r.json().get("coverImage") if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None
    return f"https://ieeexplore.ieee.org{path}" if path and path.startswith("/") else None


def candidates(j: dict, session: requests.Session) -> list[tuple[str, str]]:
    urls = []
    pubr = j["publisher"].lower()
    if j["kind"] == "reviewed" and ("springer" in pubr or "ieee" in pubr) and not j["doi"]:
        j["doi"], j["links"] = sample_work(session, j["aliases"])
    if "ieee" in pubr and (u := ieee_cover(session, j["links"])):
        urls.append(("ieee", u))
    if x := re.match(r"10\.17226/(\d+)", j["doi"]):
        urls.append(("nap", f"https://nap.nationalacademies.org/cover/{x.group(1)}/450"))
    if "elsevier" in pubr:
        for issn in j["aliases"]:
            urls.append(("elsevier", f"https://ars.els-cdn.com/content/image/X{issn.replace('-', '')}.jpg"))
    m = re.match(r"10\.10(?:07|38)/s(\d{5})-", j["doi"], re.I)
    if m:
        urls.append(("springer", f"https://media.springernature.com/w306/springer-static/cover/journal/{m.group(1)}.jpg"))
    return urls


def save(img_bytes: bytes, dest: Path, size: tuple[int, int] = SIZE) -> None:
    img = Image.open(io.BytesIO(img_bytes))
    img = ImageOps.exif_transpose(img).convert("RGB")
    ImageOps.fit(img, size, Image.LANCZOS, centering=(0.5, 0.35 if size[0] == size[1] else 0.5)) \
        .save(dest, "JPEG", quality=84, optimize=True)


def fetch_photos(session: requests.Session) -> None:
    prof_p = ROOT / "data" / "scholar" / "profile.json"
    people = json.loads(prof_p.read_text(encoding="utf-8")).get("co_authors") or [] if prof_p.exists() else []
    PHOTOS.mkdir(parents=True, exist_ok=True)
    got = kept = 0
    for c in people:
        user, url = c.get("scholar_user"), c.get("photo")
        if not user or not url or not re.fullmatch(r"[\w-]+", user):
            continue
        dest = PHOTOS / f"{user}.jpg"
        if dest.exists() and datetime.now().timestamp() - dest.stat().st_mtime < PHOTO_MAX_AGE.total_seconds():
            kept += 1
            continue
        try:
            r = session.get(url, timeout=30)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                save(r.content, dest, (96, 96))
                got += 1
                continue
        except (requests.RequestException, OSError):
            pass
        kept += dest.exists()
    print(f"Co-author photos: {got} fetched, {kept} kept")


def main() -> None:
    load_dotenv(ROOT / ".env")
    OUT.mkdir(parents=True, exist_ok=True)
    index_p, missing_p = OUT / "index.json", OUT / "_missing.json"
    index = json.loads(index_p.read_text(encoding="utf-8")) if index_p.exists() else {}
    missing = json.loads(missing_p.read_text(encoding="utf-8")) if missing_p.exists() else {}
    now = datetime.now(timezone.utc)
    session = requests.Session()
    session.headers["User-Agent"] = UA
    fetched = skipped = 0

    for key, j in venues().items():
        dest = OUT / f"{key}.jpg"
        names = [key] + j["aliases"]
        manual = next((f for n in names for f in MANUAL.glob(f"{n}.*")
                       if f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")), None)
        if manual:
            raw = manual.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()[:16]  # content, not mtime (fresh checkouts)
            if not dest.exists() or index.get(key, {}).get("sha") != digest:
                save(raw, dest)
                index[key] = {"name": j["name"], "source": "manual", "sha": digest}
                missing.pop(key, None)
                print(f"  manual   {j['name']}")
                fetched += 1
            else:
                skipped += 1
            continue
        if any((OUT / f"{n}.jpg").exists() for n in names):
            skipped += 1
            continue
        last = missing.get(key, {}).get("tried")
        if last and now - datetime.fromisoformat(last) < RETRY_AFTER:
            skipped += 1
            continue
        for source, url in candidates(j, session):
            try:
                r = session.get(url, timeout=30)
            except requests.RequestException:
                continue
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/") and len(r.content) > 1500:
                save(r.content, dest)
                index[key] = {"name": j["name"], "source": source}
                missing.pop(key, None)
                print(f"  {source:9}{j['name']}")
                fetched += 1
                break
        else:
            missing[key] = {"name": j["name"], "publisher": j["publisher"], "kind": j["kind"],
                            "tried": now.isoformat(timespec="seconds")}

    index_p.write_text(json.dumps(dict(sorted(index.items())), indent=2, ensure_ascii=False), encoding="utf-8")
    missing_p.write_text(json.dumps(dict(sorted(missing.items())), indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Covers: {fetched} fetched, {skipped} cached, {len(missing)} without a cover"
          + "".join(f"\n  no cover: {m['name']} -> add site/covers/{i}.jpg" for i, m in missing.items()))
    fetch_photos(session)


if __name__ == "__main__":
    sys.exit(main())
