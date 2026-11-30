"""Journal cover thumbnails, one per journal, all cropped to the same size.

For every journal article in the Crossref cache (data/crossref/), the journal is
keyed by its first Crossref ISSN. Covers come from, in order:

  1. site/covers/<ISSN>.(jpg|jpeg|png|webp)   a file you add by hand (any of the
     journal's ISSNs); use this for publishers without a public cover URL
     (Taylor & Francis, SAGE, IEEE, ACM). Re-processed when the file changes.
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

import html
import io
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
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


def journals() -> dict[str, dict]:
    """ISSN -> {journal, issns, publisher, doi} for every journal article in the cache."""
    out: dict[str, dict] = {}
    for p in sorted(CROSSREF.glob("*.json")):
        if p.name.startswith("_"):
            continue
        m = json.loads(p.read_text(encoding="utf-8")).get("message") or {}
        if m.get("type") != "journal-article" or not m.get("ISSN"):
            continue
        issn = m["ISSN"][0].upper()
        out.setdefault(issn, {"journal": html.unescape((m.get("container-title") or [""])[0]) or None,
                              "issns": [i.upper() for i in m["ISSN"]],
                              "publisher": m.get("publisher") or "", "doi": m.get("DOI") or "",
                              "links": [l.get("URL") or "" for l in m.get("link") or []]})
    return out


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
    if "ieee" in j["publisher"].lower() and (u := ieee_cover(session, j["links"])):
        urls.append(("ieee", u))
    if "elsevier" in j["publisher"].lower():
        for issn in j["issns"]:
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
    OUT.mkdir(parents=True, exist_ok=True)
    index_p, missing_p = OUT / "index.json", OUT / "_missing.json"
    index = json.loads(index_p.read_text(encoding="utf-8")) if index_p.exists() else {}
    missing = json.loads(missing_p.read_text(encoding="utf-8")) if missing_p.exists() else {}
    now = datetime.now(timezone.utc)
    session = requests.Session()
    session.headers["User-Agent"] = UA
    fetched = skipped = 0

    for issn, j in journals().items():
        dest = OUT / f"{issn}.jpg"
        manual = next((f for i in j["issns"] for f in MANUAL.glob(f"{i}.*")
                       if f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")), None)
        if manual:
            if not dest.exists() or index.get(issn, {}).get("source") != "manual" \
                    or manual.stat().st_mtime > dest.stat().st_mtime:
                save(manual.read_bytes(), dest)
                index[issn] = {"journal": j["journal"], "source": "manual"}
                missing.pop(issn, None)
                print(f"  manual   {j['journal']}")
                fetched += 1
            else:
                skipped += 1
            continue
        if dest.exists():
            skipped += 1
            continue
        last = missing.get(issn, {}).get("tried")
        if last and now - datetime.fromisoformat(last) < RETRY_AFTER:
            skipped += 1
            continue
        for source, url in candidates(j, session):
            try:
                r = session.get(url, timeout=30)
            except requests.RequestException:
                continue
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/") and len(r.content) > 2000:
                save(r.content, dest)
                index[issn] = {"journal": j["journal"], "source": source}
                missing.pop(issn, None)
                print(f"  {source:9}{j['journal']}")
                fetched += 1
                break
        else:
            missing[issn] = {"journal": j["journal"], "publisher": j["publisher"],
                             "tried": now.isoformat(timespec="seconds")}

    index_p.write_text(json.dumps(dict(sorted(index.items())), indent=2, ensure_ascii=False), encoding="utf-8")
    missing_p.write_text(json.dumps(dict(sorted(missing.items())), indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Covers: {fetched} fetched, {skipped} cached, {len(missing)} without a cover"
          + "".join(f"\n  no cover: {m['journal']} ({i}) -> add site/covers/{i}.jpg" for i, m in missing.items()))
    fetch_photos(session)


if __name__ == "__main__":
    sys.exit(main())
