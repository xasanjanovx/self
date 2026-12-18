"""Модульные Skills-as-Markdown для JES (вдохновлено HKUDS/nanobot и OpenClaw).

Вместо раздувания системного промпта на все случаи жизни, экспертные сценарии лежат
в виде компактных `.md`-файлов:
- встроенные (bot/skills/*.md): проверка договоров, переговоры и торг, рост @ishdasiz, совет директоров;
- личные пользовательские (DATA_DIR/skills_{uid}/*.md): владелец может словами создавать и менять свои скиллы.

Во время хода JES подгружается МАКСИМУМ 1 совпавший скилл (~600–1200 символов) в блок `[АКТИВНЫЙ СКИЛЛ]`.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BUILTIN_DIR = Path(__file__).resolve().parent / "skills"
MAX_CUSTOM_SKILLS = 25
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


@dataclass(frozen=True)
class Skill:
    slug: str
    title: str
    triggers: tuple[str, ...]
    body: str
    custom: bool = False


def _user_dir(uid: int, *, create: bool = False) -> Path | None:
    folder = (os.getenv("DATA_DIR") or "").strip()
    if not folder:
        return None
    p = Path(folder) / f"skills_{int(uid)}"
    if create:
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
    return p


def _parse_md(text: str, *, default_slug: str, custom: bool) -> Skill | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    slug = default_slug
    title = default_slug.replace("_", " ").title()
    triggers: list[str] = []
    body = raw
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", raw, re.S)
    if m:
        header, body = m.group(1), m.group(2).strip()
        for line in header.splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            k, v = k.strip().lower(), v.strip()
            if k == "slug" and v:
                slug = _clean_slug(v)
            elif k == "title" and v:
                title = v[:80]
            elif k == "triggers" and v:
                triggers = [t.strip().lower() for t in v.split(",") if t.strip()]
    if not body:
        return None
    return Skill(slug=slug, title=title, triggers=tuple(triggers), body=body[:2400], custom=custom)


def _clean_slug(raw: str) -> str:
    s = _SLUG_RE.sub("_", str(raw or "").strip().lower()).strip("_")
    return (s or "skill")[:40]


def list_skills(uid: int) -> list[Skill]:
    by_slug: dict[str, Skill] = {}
    if BUILTIN_DIR.exists():
        for fp in sorted(BUILTIN_DIR.glob("*.md")):
            try:
                sk = _parse_md(fp.read_text(encoding="utf-8"), default_slug=fp.stem, custom=False)
                if sk:
                    by_slug[sk.slug] = sk
            except OSError:
                continue
    udir = _user_dir(uid, create=False)
    if udir is not None and udir.exists():
        for fp in sorted(udir.glob("*.md")):
            try:
                sk = _parse_md(fp.read_text(encoding="utf-8"), default_slug=fp.stem, custom=True)
                if sk:
                    by_slug[sk.slug] = sk
            except OSError:
                continue
    return list(by_slug.values())


def get_skill(uid: int, slug_or_title: str) -> Skill | None:
    q = str(slug_or_title or "").strip().lower()
    if not q:
        return None
    for sk in list_skills(uid):
        if sk.slug == q or q in sk.title.lower():
            return sk
    return None


def save_custom_skill(uid: int, slug: str, title: str, triggers: list[str], instructions: str) -> dict[str, Any]:
    udir = _user_dir(uid, create=True)
    if udir is None:
        return {"error": "DATA_DIR not configured"}
    clean_slug = _clean_slug(slug or title)
    existing = list(udir.glob("*.md"))
    target = udir / f"{clean_slug}.md"
    if not target.exists() and len(existing) >= MAX_CUSTOM_SKILLS:
        return {"error": f"достигнут лимит личных скиллов ({MAX_CUSTOM_SKILLS})"}
    trig_line = ", ".join(str(t).strip().lower() for t in (triggers or []) if str(t).strip())[:300]
    body = str(instructions or "").strip()[:2400]
    if len(body) < 15:
        return {"error": "опиши инструкцию скилла подробнее (минимум 15 символов)"}
    md = f"---\nslug: {clean_slug}\ntitle: {title.strip()[:80]}\ntriggers: {trig_line}\n---\n{body}\n"
    target.write_text(md, encoding="utf-8")
    return {"ok": True, "slug": clean_slug, "title": title.strip()[:80], "triggers": trig_line}


def delete_custom_skill(uid: int, slug: str) -> bool:
    udir = _user_dir(uid, create=False)
    if udir is None or not udir.exists():
        return False
    target = udir / f"{_clean_slug(slug)}.md"
    if target.exists():
        target.unlink()
        return True
    return False


def match_skill(uid: int, text: str) -> Skill | None:
    """Найти один наиболее подходящий скилл по триггерам фразы пользователя."""
    low = str(text or "").casefold().replace("ё", "е")
    if len(low.strip()) < 6:
        return None
    best: tuple[int, Skill] | None = None
    for sk in list_skills(uid):
        hits = sum(2 if len(tr) >= 7 else 1 for tr in sk.triggers if tr in low)
        if hits > 0 and (best is None or hits > best[0]):
            best = (hits, sk)
    return best[1] if best is not None else None


def active_skill_block(uid: int, text: str) -> str:
    sk = match_skill(uid, text)
    if sk is None:
        return ""
    return f"[АКТИВНЫЙ СКИЛЛ: {sk.title} ({sk.slug})]\n{sk.body}\n[/СКИЛЛ]"


__all__ = [
    "Skill", "BUILTIN_DIR", "list_skills", "get_skill",
    "save_custom_skill", "delete_custom_skill", "match_skill", "active_skill_block",
]
