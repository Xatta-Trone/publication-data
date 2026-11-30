"""Journal cover thumbnails, one per journal, all cropped to the same size.

For every journal article in the Crossref cache (data/crossref/), the journal is
keyed by its first Crossref ISSN. Covers come from, in order:

  1. By hand, for anything listed in manual_review.json (repo root, rewritten by
     this script): a file site/covers/<key>.(jpg|jpeg|png|webp|gif|svg), or a
     direct image link in that entry's "image_url". Files are re-processed when
     their content changes; links when the link changes (a link that failed is
     not retried until it is changed). SVGs are sanitized (no scripts, event
     handlers or external references) and kept as SVG, drawn 240x320 "slice".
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
refresh). Venues with no cover are listed in manual_review.json (the single
record of what is pending) and the automatic sources are retried after 30 days.
data/covers/index.json records where each saved cover came from.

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
# Only for links you paste into manual_review.json (some image hosts refuse non-browser agents).
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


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
                             "links": [l.get("URL") or "" for l in m.get("link") or []], "kind": "published",
                             "type": m.get("type") or ""})
    known = {a for v in out.values() for a in v["aliases"]}
    for p in sorted((ROOT / "data" / "journals").glob("*.json")):
        j = json.loads(p.read_text(encoding="utf-8"))
        issns = [i.upper() for i in j.get("issns") or [j["issn"]]]
        if not j.get("title") or known & set(issns):
            continue
        known |= set(issns)
        out[issns[0]] = {"name": html.unescape(j["title"]), "aliases": issns, "publisher": j.get("publisher") or "",
                         "doi": "", "links": [], "kind": "reviewed", "type": "journal-article"}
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


SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
RASTER_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def clean_svg(raw: bytes) -> bytes:
    """Make an SVG safe to serve and the same 3:4 shape as the other covers:
    no scripts, event handlers, embedded HTML or external links; drawn at
    240x320 and center-cropped like the JPEG covers ("slice")."""
    import xml.etree.ElementTree as ET
    text = raw.decode("utf-8", errors="replace")
    if "<!ENTITY" in text or "<!DOCTYPE" in text.upper() and "[" in text.split(">", 2)[0]:
        raise ValueError("SVG with DOCTYPE entities is not accepted")
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    root = ET.fromstring(text)
    if root.tag.rsplit("}", 1)[-1] != "svg":
        raise ValueError("not an SVG")
    for parent in list(root.iter()):
        for child in list(parent):
            if child.tag.rsplit("}", 1)[-1].lower() in ("script", "foreignobject", "iframe", "object", "embed"):
                parent.remove(child)
    for el in root.iter():
        for a in list(el.attrib):
            local = a.rsplit("}", 1)[-1].lower()
            v = el.attrib[a].strip().lower()
            if local.startswith("on") or (local == "href" and not (v.startswith("#") or v.startswith("data:image/"))):
                del el.attrib[a]
    if "viewBox" not in root.attrib:
        w, h = (re.match(r"[\d.]+", root.attrib.get(k, "")) for k in ("width", "height"))
        if w and h:
            root.set("viewBox", f"0 0 {w.group()} {h.group()}")
    root.set("width", str(SIZE[0]))
    root.set("height", str(SIZE[1]))
    root.set("preserveAspectRatio", "xMidYMid slice")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def is_svg(raw: bytes, hint: str = "") -> bool:
    return "svg" in hint.lower() or raw.lstrip()[:200].lower().startswith((b"<svg", b"<?xml"))


def store(raw: bytes, key: str, hint: str = "") -> str:
    """Save a cover as data/covers/<key>.jpg (any raster image, incl. WebP / GIF)
    or data/covers/<key>.svg (sanitized). Returns the file name."""
    jpg, svg = OUT / f"{key}.jpg", OUT / f"{key}.svg"
    if is_svg(raw, hint):
        svg.write_bytes(clean_svg(raw))
        jpg.unlink(missing_ok=True)
        return svg.name
    save(raw, jpg)
    svg.unlink(missing_ok=True)
    return jpg.name


def has_cover(name: str) -> bool:
    return (OUT / f"{name}.jpg").exists() or (OUT / f"{name}.svg").exists()


REVIEW = ROOT / "manual_review.json"
HOW_TO = [
    "Covers the pipeline could not find by itself. For each entry, either:",
    "  (a) paste a direct link to the image into image_url (jpg, png, webp, gif or svg), or",
    "  (b) save the image at the path in put_file_at (any of those extensions).",
    "Commit + push (git pull first: the daily run also updates this file). The next run picks it up,",
    "crops it to the same 3:4 size as the other covers, and sets status to done.",
    "A done entry stays so you can change its image_url later. If status says error, use (b) instead:",
    "some publisher sites (Taylor & Francis, SAGE, ACM) block downloads by scripts.",
]


def why(j: dict) -> str:
    p = j["publisher"].lower()
    if any(x in p for x in ("taylor", "informa", "sage", "association for computing", "acm")):
        return "Publisher site blocks automated downloads"
    if "ieee" in p:
        return "IEEE lists no working cover image for it"
    return "No automatic cover source for this publisher"


def kind_label(j: dict) -> str:
    if j["kind"] == "reviewed":
        return "journal you review for"
    return {"journal-article": "journal you published in", "proceedings-article": "conference",
            "edited-book": "report / book", "book-chapter": "book"}.get(j["type"], j["type"] or "venue")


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


def write_review(all_venues: dict, index: dict, missing: dict, urls: dict, errors: dict) -> None:
    """manual_review.json: venues still without a cover (status needed / error),
    plus those covered from a link you gave (status done, so the link can be changed).
    Your image_url values are kept. Written only when something changed."""
    keys = sorted(set(missing) | set(errors) | {k for k, v in index.items() if v.get("source") == "manual-url"})
    entries = []
    for k in keys:
        j = all_venues.get(k)
        if not j:
            continue
        done = k not in missing and k not in errors
        entries.append({
            "key": k,
            "name": j["name"],
            "kind": kind_label(j),
            "why": "Cover added from your image_url" if done else why(j),
            "image_url": urls.get(k, ""),
            "put_file_at": f"site/covers/{k}.jpg   (or .png / .webp / .gif / .svg)",
            "status": "done" if done else errors.get(k, "needed"),
            # bookkeeping for the script (when the automatic sources were last tried,
            # and which image_url failed so it isn't retried until you change it)
            **({} if done else {"last_tried": missing.get(k, {}).get("tried"),
                                "failed_url": missing.get(k, {}).get("failed_url")}),
        })
    text = json.dumps({"how_to": HOW_TO, "covers": entries}, indent=2, ensure_ascii=False) + "\n"
    if not REVIEW.exists() or REVIEW.read_text(encoding="utf-8") != text:
        REVIEW.write_text(text, encoding="utf-8")


def main() -> None:
    load_dotenv(ROOT / ".env")
    OUT.mkdir(parents=True, exist_ok=True)
    index_p = OUT / "index.json"
    index = json.loads(index_p.read_text(encoding="utf-8")) if index_p.exists() else {}
    now = datetime.now(timezone.utc)
    session = requests.Session()
    session.headers["User-Agent"] = UA
    fetched = skipped = 0
    review = json.loads(REVIEW.read_text(encoding="utf-8")) if REVIEW.exists() else {}
    urls = {e["key"]: (e.get("image_url") or "").strip() for e in review.get("covers", []) if e.get("key")}
    # manual_review.json is the only record of what is still missing (no separate state file)
    missing = {e["key"]: {"name": e.get("name"), "tried": e.get("last_tried"), "failed_url": e.get("failed_url"),
                          "failed_error": e.get("status") if str(e.get("status", "")).startswith("error") else None}
               for e in review.get("covers", []) if e.get("key") and e.get("status") != "done"}
    errors: dict[str, str] = {}
    all_venues = venues()

    for key, j in all_venues.items():
        names = [key] + j["aliases"]
        manual = next((f for n in names for f in MANUAL.glob(f"{n}.*")
                       if f.suffix.lower() in RASTER_EXT + (".svg",)), None)
        if manual:
            raw = manual.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()[:16]  # content, not mtime (fresh checkouts)
            if not has_cover(key) or index.get(key, {}).get("sha") != digest:
                try:
                    store(raw, key, manual.suffix)
                except Exception as e:  # unreadable image / rejected SVG
                    errors[key] = f"error: {manual.name} could not be read ({type(e).__name__}: {e})"[:200]
                    continue
                index[key] = {"name": j["name"], "source": "manual", "sha": digest}
                missing.pop(key, None)
                print(f"  manual   {j['name']}")
                fetched += 1
            else:
                skipped += 1
            continue
        url = urls.get(key)
        if url and missing.get(key, {}).get("failed_url") == url:  # same broken link: wait for a new one
            errors[key] = missing[key].get("failed_error") or "error: image_url failed"
            skipped += 1
            continue
        if url and not (index.get(key, {}).get("url") == url and has_cover(key)):
            try:
                r = session.get(url, timeout=30, headers={"User-Agent": BROWSER_UA})
                ok = r.status_code == 200 and (r.headers.get("content-type", "").startswith("image/")
                                               or is_svg(r.content))
                if not ok:
                    raise ValueError(f"HTTP {r.status_code}, {r.headers.get('content-type', '?').split(';')[0]}"
                                     " (not an image; the site may block scripts: save the file instead)")
                store(r.content, key, r.headers.get("content-type", "") + url.split("?")[0][-4:])
            except Exception as e:
                errors[key] = f"error: image_url failed: {e}"[:200]
                missing.setdefault(key, {"name": j["name"], "publisher": j["publisher"], "kind": j["kind"],
                                         "tried": now.isoformat(timespec="seconds")})
                missing[key].update({"failed_url": url, "failed_error": errors[key]})
                continue
            index[key] = {"name": j["name"], "source": "manual-url", "url": url}
            missing.pop(key, None)
            print(f"  link     {j['name']}")
            fetched += 1
            continue
        if any(has_cover(n) for n in names):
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
                store(r.content, key, r.headers.get("content-type", ""))
                index[key] = {"name": j["name"], "source": source}
                missing.pop(key, None)
                print(f"  {source:9}{j['name']}")
                fetched += 1
                break
        else:
            missing[key] = {"name": j["name"], "publisher": j["publisher"], "kind": j["kind"],
                            "tried": now.isoformat(timespec="seconds")}

    index_p.write_text(json.dumps(dict(sorted(index.items())), indent=2, ensure_ascii=False), encoding="utf-8")
    write_review(all_venues, index, missing, urls, errors)
    print(f"Covers: {fetched} fetched, {skipped} cached, {len(missing)} without a cover"
          + "".join(f"\n  no cover: {m['name']} -> see manual_review.json ({i})" for i, m in missing.items())
          + "".join(f"\n  {k}: {e}" for k, e in errors.items()))
    fetch_photos(session)


if __name__ == "__main__":
    sys.exit(main())
