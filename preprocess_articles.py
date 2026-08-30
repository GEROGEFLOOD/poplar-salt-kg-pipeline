#!/usr/bin/env python3
"""Turn collector text into compact, traceable article evidence packets."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent
INPUT = ROOT / "inputs" / "articles"
OUTPUT = ROOT / "prepared"

SECTION_NAMES = {
    "abstract": "ABSTRACT", "introduction": "INTRODUCTION",
    "materials and methods": "MATERIALS_AND_METHODS", "material and methods": "MATERIALS_AND_METHODS",
    "methods": "METHODS", "results": "RESULTS", "results and discussion": "RESULTS_AND_DISCUSSION",
    "discussion": "DISCUSSION", "conclusion": "CONCLUSION", "conclusions": "CONCLUSION",
}
STOP_HEADINGS = re.compile(
    r"^(references|bibliography|literature cited|author contributions|funding|acknowledg(?:e)?ments?|"
    r"data availability(?: statement)?|conflict of interest|competing interests|supplementary material)$", re.I)
PAGE_NOISE = [
    re.compile(r"^Frontiers in .*\|.*Volume .*Article", re.I),
    re.compile(r"^\d+\s+Page \d+ of \d+$", re.I),
    re.compile(r"^Page \d+ of \d+$", re.I),
    re.compile(r"^© .*"),
]
SALT_RELEVANCE = re.compile(
    r"\b(?:salt|salinity|saline|nacl|sodium|potassium|na\+|k\+|ion homeostasis|osmotic|"
    r"mannitol|betaine|proline|malondialdehyde|mda|electrolyte leakage|ros|h2o2|"
    r"antioxidant|sod|pod|cat|apx|aba|stomatal|chlorophyll|photosynth|survival|"
    r"biomass|fresh weight|dry weight|root length|salt[- ]toler|salt[- ]resist)\b", re.I)


def clean_line(line: str) -> str:
    line = unicodedata.normalize("NFKC", line).replace("\u00ad", "")
    return re.sub(r"\s+", " ", line).strip()


def is_noise(line: str) -> bool:
    return not line or any(p.search(line) for p in PAGE_NOISE)


def source_and_title(lines: list[str], doi: str) -> tuple[str, str | None]:
    source = "unknown"
    if lines and "来源:" in lines[0]:
        source = lines[0].split("来源:", 1)[1].strip().lower()
    collector_title = lines[1].split(":", 1)[1].strip() if len(lines) > 1 and lines[1].startswith("标题:") else None
    if collector_title and collector_title.lower() != doi.lower().replace("/", "_"):
        return source, collector_title
    # PDF records usually place a wrapped title directly after the two collector header lines.
    parts = []
    for line in lines[2:12]:
        s = clean_line(line)
        if not s:
            if parts: break
            continue
        if re.search(r"(?:\d[,†*]|\bdoi:|received:|accepted:|published:)", s, re.I):
            break
        parts.append(s)
    return source, " ".join(parts) or collector_title


def body_lines(lines: list[str], source: str) -> tuple[list[tuple[str, str]], bool]:
    cleaned = [clean_line(x) for x in lines]
    if source != "pdf":
        payload = [x for x in cleaned[2:] if not is_noise(x)]
        return [("ABSTRACT_OR_RECORD", x) for x in payload], False
    stop = next((i for i, x in enumerate(cleaned) if STOP_HEADINGS.fullmatch(x)), len(cleaned))
    kept = cleaned[2:stop]
    section = "FRONT_MATTER"
    tagged = []
    seen = set()
    for line in kept:
        if is_noise(line):
            continue
        if re.fullmatch(r"[A-Z][A-Za-z'’-]+ et al\.", line):
            continue
        key = line.lower().strip(":")
        if key in SECTION_NAMES:
            section = SECTION_NAMES[key]
            continue
        # Remove common editorial blocks without discarding the abstract/title area.
        if re.match(r"^(edited by|reviewed by|\*correspondence|specialty section|citation:)$", line, re.I):
            continue
        if line in seen:
            continue
        seen.add(line)
        tagged.append((section, line))
    return tagged, stop < len(cleaned)


def sentences(tagged: list[tuple[str, str]]) -> list[dict]:
    # Rejoin PDF line wraps section-wise, including hyphenated line breaks.
    groups: list[tuple[str, str]] = []
    for section, line in tagged:
        if groups and groups[-1][0] == section:
            old = groups[-1][1]
            groups[-1] = (section, old[:-1] + line if old.endswith("-") and line[:1].islower() else old + " " + line)
        else:
            groups.append((section, line))
    result, n = [], 0
    splitter = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")
    for section, block in groups:
        for sentence in splitter.split(block):
            sentence = sentence.strip()
            if len(sentence) < 2:
                continue
            n += 1
            result.append({"sentence_id": f"S{n:04d}", "section": section, "text": sentence})
    return result


def prepare(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8", errors="replace")
    lines = raw.splitlines()
    doi = path.stem.replace("_", "/", 1)
    source, title = source_and_title(lines, doi)
    tagged, references_removed = body_lines(lines, source)
    evidence = sentences(tagged)
    hits = {i for i, row in enumerate(evidence) if SALT_RELEVANCE.search(row["text"])}
    selected = set()
    for i in hits:
        selected.update(range(max(0, i - 1), min(len(evidence), i + 2)))
    # The beginning normally carries title/abstract metadata; keep a small fixed window.
    selected.update(range(min(15, len(evidence))))
    ai_excerpt = [row for i, row in enumerate(evidence) if i in selected]
    return {
        "format": "pskg_evidence_packet_v1",
        "doi": doi,
        "title": title,
        "collector_source": source,
        "content_level": "FULL_TEXT" if source == "pdf" else "ABSTRACT_OR_RECORD",
        "references_removed": references_removed,
        "source_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "evidence_sentences": evidence,
        "ai_excerpt_sentences": ai_excerpt,
    }


def main() -> None:
    p = argparse.ArgumentParser(); p.add_argument("--file"); p.add_argument("--all", action="store_true")
    args = p.parse_args()
    paths = [Path(args.file)] if args.file else sorted(INPUT.glob("10.*.txt")) if args.all else []
    if not paths: p.error("use --file or --all")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for path in paths:
        packet = prepare(path)
        out = OUTPUT / (path.stem + ".prepared.json")
        out.write_text(json.dumps(packet, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        plain = OUTPUT / (path.stem + ".prepared.txt")
        header = [f"DOI: {packet['doi']}", f"TITLE: {packet['title']}",
                  f"CONTENT_LEVEL: {packet['content_level']}", "EVIDENCE:"]
        rows = header + [f"[{x['sentence_id']}][{x['section']}] {x['text']}" for x in packet["evidence_sentences"]]
        plain.write_text("\n".join(rows) + "\n", encoding="utf-8")
        excerpt = OUTPUT / (path.stem + ".excerpt.txt")
        excerpt_rows = header + [f"[{x['sentence_id']}][{x['section']}] {x['text']}" for x in packet["ai_excerpt_sentences"]]
        excerpt.write_text("\n".join(excerpt_rows) + "\n", encoding="utf-8")
        print(json.dumps({"input": str(path), "output": str(out), "title": packet["title"],
                          "sentences": len(packet["evidence_sentences"]), "bytes": out.stat().st_size,
                          "plain_bytes": plain.stat().st_size,
                          "excerpt_sentences": len(packet["ai_excerpt_sentences"]),
                          "excerpt_bytes": excerpt.stat().st_size,
                          "references_removed": packet["references_removed"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
