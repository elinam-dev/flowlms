#!/usr/bin/env python3
"""
Replace slide-image lessons with their text/diagram versions.

Every slide image that has been converted lives in backend/lesson_text/ at the
same relative path as the image under backend/uploads/images/, with .html in
place of the image extension:

    uploads/images/HR/hr_talent/hr_talent02.jpeg
    lesson_text/HR/hr_talent/hr_talent02.html

The HTML uses the "lx-*" classes from frontend/src/lesson-animations.css.

For each lesson whose content has an <img> pointing at /uploads/images/..., the
script swaps in the matching HTML. If a lesson is nothing but the image (plus
its centering wrapper), the whole content is replaced; if the image sits inside
other content, only the image (and a wrapper that holds nothing else) is
replaced.

Two extras, both reversible:
  * Title: when a lesson was only one slide, its title (often "Slide 7" or
    "Diagram 2") is replaced with the heading of the new page.
  * Removal: a lesson_text file whose content starts with REMOVE_MARKER is a
    slide that duplicated another one. Lessons that consist only of that slide
    are deleted; the full document is copied to `lessons_removed` first.

Originals are kept in `content_image_backup` / `title_backup` the first time a
lesson is changed, so --rollback can put everything back.

Usage (from backend/, with MONGO_URL and DB_NAME set):
    python replace_image_lessons.py              # dry run: report only
    python replace_image_lessons.py --apply      # write changes
    python replace_image_lessons.py --rollback   # restore original content
    python replace_image_lessons.py --missing    # list images not yet converted
"""
import argparse
import asyncio
import html as htmllib
import os
import re
from urllib.parse import unquote
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

ROOT_DIR = Path(__file__).parent
TEXT_DIR = ROOT_DIR / "lesson_text"
load_dotenv(ROOT_DIR / ".env")

REMOVE_MARKER = "<!-- lx:remove"
IMG_RE = re.compile(
    r'<img\b[^>]*?\bsrc="(?P<src>[^"]*?/uploads/images/(?P<path>[^"?#]+))[^"]*"[^>]*>',
    re.IGNORECASE,
)
# A div whose only child is the image, e.g. <div style="text-align:center"><img ...></div>
WRAPPED_RE_TMPL = r'<div\b[^>]*>\s*{img}\s*</div>'
BANNER_H2_RE = re.compile(r'class="lx-banner".*?<h2[^>]*>(?P<t>.*?)</h2>', re.IGNORECASE | re.DOTALL)
TAG_RE = re.compile(r"<[^>]+>")


def text_for(image_path: str):
    rel = Path(unquote(image_path)).with_suffix(".html")
    f = TEXT_DIR / rel
    # Guard against ../ in a stored URL escaping lesson_text/.
    try:
        f.resolve().relative_to(TEXT_DIR.resolve())
    except ValueError:
        return None
    return f.read_text(encoding="utf-8").strip() if f.is_file() else None


def heading_of(html: str):
    m = BANNER_H2_RE.search(html)
    return htmllib.unescape(TAG_RE.sub("", m.group("t"))).strip() if m else None


def convert(content: str):
    """Return (new_content, converted_paths, missing_paths, removed_paths)."""
    converted, missing, removed = [], [], []

    new = content
    for m in list(IMG_RE.finditer(content)):
        path = m.group("path")
        html = text_for(path)
        if html is None:
            missing.append(path)
            continue
        if html.startswith(REMOVE_MARKER):
            removed.append(path)
            html = ""
        img = re.escape(m.group(0))
        wrapped = re.compile(WRAPPED_RE_TMPL.format(img=img), re.IGNORECASE)
        if wrapped.search(new):
            new = wrapped.sub(lambda _m: html, new, count=1)
        else:
            new = new.replace(m.group(0), html, 1)
        converted.append(path)
    return new, converted, missing, removed


async def rollback(db):
    n = 0
    async for les in db.lessons.find({"$or": [{"content_image_backup": {"$exists": True}},
                                              {"title_backup": {"$exists": True}}]}):
        s, u = {}, {}
        if "content_image_backup" in les:
            s["content"] = les["content_image_backup"]; u["content_image_backup"] = ""
        if "title_backup" in les:
            s["title"] = les["title_backup"]; u["title_backup"] = ""
        await db.lessons.update_one({"_id": les["_id"]}, {"$set": s, "$unset": u})
        n += 1
    r = 0
    async for doc in db.lessons_removed.find({}):
        doc.pop("_id", None)
        doc.pop("removed_reason", None)
        if not await db.lessons.find_one({"id": doc.get("id")}):
            await db.lessons.insert_one(doc)
            r += 1
    await db.lessons_removed.delete_many({})
    print(f"Restored {n} lessons and re-created {r} removed lessons.")


async def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--apply", action="store_true", help="write changes to the database")
    g.add_argument("--rollback", action="store_true", help="restore originals")
    ap.add_argument("--missing", action="store_true", help="list every image with no text version")
    args = ap.parse_args()

    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]

    if args.rollback:
        await rollback(db)
        return

    verb = (lambda a, b: a) if args.apply else (lambda a, b: b)
    lessons_changed = lessons_removed = images_converted = 0
    missing = Counter()
    missing_paths = set()

    async for les in db.lessons.find({"content": {"$regex": "/uploads/images/"}}):
        content = les.get("content") or ""
        new, conv, miss, rem = convert(content)
        for p in miss:
            missing[str(Path(p).parent)] += 1
            missing_paths.add(p)
        if not conv:
            continue
        images_converted += len(conv)

        # Lesson that was nothing but a duplicate slide: delete it.
        if rem and not TAG_RE.sub("", new).strip():
            lessons_removed += 1
            print(f"  {verb('REMOVE', 'would remove')} duplicate: {les.get('title')!r} ({', '.join(rem)})")
            if args.apply:
                doc = dict(les); doc.pop("_id", None)
                doc["removed_reason"] = "duplicate slide: " + ", ".join(rem)
                await db.lessons_removed.insert_one(doc)
                await db.lessons.delete_one({"_id": les["_id"]})
            continue

        lessons_changed += 1
        update = {"content": new, "content_type": "text"}
        if "content_image_backup" not in les:
            update["content_image_backup"] = content
        title = heading_of(new) if len(conv) == 1 and not TAG_RE.sub("", content).strip() else None
        if title and title != les.get("title"):
            update["title"] = title
            if "title_backup" not in les:
                update["title_backup"] = les.get("title")
        shown = f"{les.get('title')!r}" + (f" -> {title!r}" if "title" in update else "")
        print(f"  {verb('UPDATE', 'would update')}: {shown} ({', '.join(conv)})")
        if args.apply:
            await db.lessons.update_one({"_id": les["_id"]}, {"$set": update})

    print()
    print(f"Lessons {verb('updated', 'to update')}: {lessons_changed}")
    print(f"Duplicate lessons {verb('removed', 'to remove')}: {lessons_removed}")
    print(f"Images replaced: {images_converted}")
    print(f"Images still without a text version: {sum(missing.values())}")
    for folder, n in missing.most_common():
        print(f"    {n:5d}  {folder}")
    if args.missing:
        print()
        for p in sorted(missing_paths):
            print(p)
    if not args.apply:
        print("\nDry run. Re-run with --apply to write.")


if __name__ == "__main__":
    asyncio.run(main())
