#!/usr/bin/env python3
"""Extract the numbered annex of Kepkaban 301/2026, as amended by 378/2026.

Usage: python scripts/extract_kepkaban301.py [k301.pdf] [k378.pdf] [--output PATH]
Requires PyMuPDF with find_tables (tested with 1.28.0). Inputs are read only.

The PDF's ruled cells, not reading-order text or CAS counts, define rows. The
original numbers are preserved: a=28, b=10, c=36, d=1, e=32, f=3548, g=16.
The last three CAS tables therefore have 3596 numbered rows, not 3596 unique
substances or valid registry numbers. There are no numbered subtables. In a/b,
category and detail cells are retained together, separated by ': ' and '; '.
In particular a No.28 is ONE numbered group of essential oils and fractions,
not hundreds of independently numbered exemptions. These conditional groups
must not be indexed as individual chemical identities by the runtime loader.

378 is an image-only, three-page scan. Its b No.7 table on PDF page 2 was
visually transcribed; the transcription is applied ONLY to the reviewed file
hash. This avoids nondeterministic OCR and silently accepting a different
amendment. KETIGA (pages 2-3) now refers to KEDUA a-e; KESEMBILAN (page 3)
says 'paling lama 6 (enam) bulan sejak tanggal ditetapkan'. Neither dictum is
an ingredient row. The requested 2027-03-01 transition lives in screening.py.

Source anomalies are retained, not guessed: f No.1296 has a genuinely blank
name cell (page 97); f Nos.1942-1943 share one name cell (page 124); f No.448
has two different names in one numbered row (page 56). Invalid CAS text goes
in cas_raw and names use the same conservative translation splitter as KMA.
"""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sys
import unicodedata

import fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.build_kma1360 import join_name, split_translation, valid_cas


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_301 = ROOT / ".review/kepkaban/k301.pdf"
DEFAULT_378 = ROOT / ".review/kepkaban/k378.pdf"
DEFAULT_OUTPUT = ROOT / "app/data/kepkaban301.json"
SOURCE = "Kepkaban 301/2026"
AMENDMENT_SOURCE = "Kepkaban 378/2026"
AMENDMENT_MD5 = "dac53bb03a353fecd6cbd725929c865f"
AMENDED_FISHERY = "Hasil Perikanan: Cangkang atau kulit kerang Mutiara; Mutiara"
SECTIONS = tuple("abcdefg")
EXPECTED_COUNTS = dict(zip(SECTIONS, (28, 10, 36, 1, 32, 3548, 16)))
_CAS = re.compile(
    r"(?<![\w.-])([0-9](?:[ \t]*[0-9]){1,6})\s*-\s*([0-9]{2})\s*-\s*"
    r"([0-9]+)(?![\w-]|\.[0-9])")


def parse_cas(parts):
    """Validate complete tokens; keep malformed/checksum-failing source text.

    Whitespace around a hyphen can wrap across a page. Digits, leading zeroes
    and overlong check digits are never corrected or partially accepted.
    """
    raw = "\n".join(part for part in parts if part)
    text = unicodedata.normalize("NFKC", raw)
    valid, rejected = [], []
    for match in _CAS.finditer(text):
        cas = re.sub(r"\s+", "", "-".join(match.groups()))
        if valid_cas(cas):
            valid.append(cas)
        else:
            rejected.append(match.group())
    remainder = _CAS.sub("", text)
    for line in remainder.splitlines():
        if line.strip(" \t.,;:/()[]"):
            rejected.append(line.strip())
    # Preserve the original cell text, including punctuation and line breaks,
    # whenever anything in it failed validation.
    return sorted(set(valid)), ([raw] if rejected else [])


def _clean(value):
    return " ".join((value or "").split())


def _shared_name(table, cells, index):
    """Resolve only a geometrically merged cell, never forward-fill blanks."""
    number_cell = table.rows[index].cells[0]
    if number_cell is None:
        raise ValueError("Numbered row has no number cell")
    middle = (number_cell[1] + number_cell[3]) / 2
    for previous in range(index - 1, -1, -1):
        rect = table.rows[previous].cells[-1]
        if rect and rect[1] <= middle <= rect[3]:
            return cells[previous][-1]
    raise ValueError("Name cell is missing without a spanning cell")


def extract_document(document):
    """Return rows and an audit from the searchable 301 PDF's ruled tables."""
    pending, section = [], None
    audit = {"page_continuations": [], "shared_names": [], "blank_names": []}
    for page_no, page in enumerate(document, 1):
        words = page.get_text("words")
        # The section markers occur outside table cells, at the left margin.
        headings = [(w[1], w[4][0]) for w in words
                    if w[0] < 85 and re.fullmatch(r"[a-g]\.", w[4])
                    and any(v[4] == "Produk" and abs(v[1] - w[1]) < 3
                            and 0 < v[0] - w[0] < 35 for v in words)]
        if section is None and not headings:
            continue  # cover and dicta, not annex tables
        for table in sorted(page.find_tables().tables, key=lambda t: t.bbox[1]):
            above = [(y, s) for y, s in headings if y < table.bbox[1]]
            if above:
                section = max(above)[1]
            if section is None:
                continue
            cells = table.extract()
            if table.col_count not in ({3, 4} if section == "a" else
                                       {3} if section in "befg" else {2}):
                raise ValueError(f"Unexpected table on page {page_no}: {section}")
            for index, values in enumerate(cells):
                first = _clean(values[0])
                if first.lower().rstrip(".") == "no":
                    continue
                number = re.fullmatch(r"([0-9]+)\.", first)
                if number:
                    # Extraction scratch data, not reserved DocumentAsset fields.
                    row = {"no": int(number[1]), "section": section, "page": page_no,
                           "category_parts": [], "_names": [], "_cas": []}
                    pending.append(row)
                else:
                    if first:
                        raise ValueError(f"Unexpected row number {first!r} on page {page_no}")
                    if not any(values):
                        continue
                    if not pending or pending[-1]["section"] != section:
                        raise ValueError(f"Orphan continuation on page {page_no}")
                    row = pending[-1]
                    if row["page"] != page_no:
                        location = {"section": section, "no": row["no"], "page": page_no}
                        if location not in audit["page_continuations"]:
                            audit["page_continuations"].append(location)
                if section in "ab":
                    if values[1]:
                        row["category_parts"].append(_clean(values[1]))
                    if section == "a" and row["no"] == 28:
                        cas, detail = values[2:]
                        # Embedded header and its vertically split 'Bahan'.
                        if _clean(cas) == "CAS Number" or _clean(detail) == "Bahan":
                            continue
                        if cas:
                            row["_cas"].append(cas)
                    else:
                        detail = values[2]
                    if detail:
                        detail = join_name(detail.splitlines())
                        continuation = (not number and row["_names"] and
                                        ((section == "a" and row["no"] == 28 and cas is None)
                                         or bool(values[1])))
                        if continuation:
                            row["_names"][-1] = join_name([row["_names"][-1], detail])
                        else:
                            row["_names"].append(detail)
                else:
                    name = values[-1]
                    if number and name is None:
                        name = _shared_name(table, cells, index)
                        audit["shared_names"].append(
                            {"section": section, "no": row["no"], "page": page_no})
                    if name:
                        row["_names"].extend(name.splitlines())
                    if section in "efg" and values[1]:
                        row["_cas"].append(values[1])

    rows = []
    for row in pending:
        if row["section"] in "ab":
            name = " ".join(row["category_parts"]) + ": " + "; ".join(row["_names"])
            name_id, name_en = name, None
        else:
            name = join_name(row["_names"])
            name_id, name_en = split_translation(name)
        if row["section"] == "a" and row["no"] == 28:
            # These are separate detail cells within one numbered category;
            # do not repeat every valid oil CAS when one cell has a typo.
            parsed = [parse_cas([part]) for part in row["_cas"]]
            cas = sorted({value for valid, _ in parsed for value in valid})
            cas_raw = [raw for _, invalid in parsed for raw in invalid]
        else:
            cas, cas_raw = parse_cas(row["_cas"])
        entry = {"no": row["no"], "section": row["section"], "name_id": name_id,
                 "name_en": name_en, "cas": cas, "page": row["page"], "source": SOURCE}
        if cas_raw:
            entry["cas_raw"] = cas_raw
        if not name:
            audit["blank_names"].append({k: entry[k] for k in ("section", "no", "page")})
        rows.append(entry)
    rows.sort(key=lambda r: (SECTIONS.index(r["section"]), r["no"]))
    keys = [(r["section"], r["no"]) for r in rows]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate section/number; inspect the source")
    return rows, audit


def apply_amendment(rows, path):
    """Read and verify the scanned amendment before applying its reviewed text."""
    data = Path(path).read_bytes()
    if hashlib.md5(data).hexdigest() != AMENDMENT_MD5:
        raise ValueError("Unreviewed 378 PDF: verify page 2 before updating the transcription")
    with fitz.open(stream=data, filetype="pdf") as document:
        if len(document) != 3 or not document[1].get_images():
            raise ValueError("Expected the reviewed three-page scanned amendment")
    matching = [r for r in rows if (r["section"], r["no"]) == ("b", 7)]
    if len(matching) != 1 or matching[0]["name_id"] != "Hasil Perikanan: Kerang Mutiara/ Pinctada":
        raise ValueError("Original b No.7 does not match the reviewed amendment target")
    matching[0].update(name_id=AMENDED_FISHERY, name_en=None, cas=[],
                       page=2, source=AMENDMENT_SOURCE)


def build_catalogue(pdf301=DEFAULT_301, pdf378=DEFAULT_378):
    with fitz.open(pdf301) as document:
        rows, audit = extract_document(document)
    apply_amendment(rows, pdf378)
    return rows, audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf301", nargs="?", type=Path, default=DEFAULT_301)
    parser.add_argument("pdf378", nargs="?", type=Path, default=DEFAULT_378)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    rows, audit = build_catalogue(args.pdf301, args.pdf378)
    counts = Counter(row["section"] for row in rows)
    for section in SECTIONS:
        print(f"{section}: {counts[section]}")
        numbers = [r["no"] for r in rows if r["section"] == section]
        if numbers != list(range(1, max(numbers, default=0) + 1)):
            raise ValueError(f"Non-contiguous printed numbering in {section}: inspect the source")
    chemical = sum(counts[s] for s in "efg")
    print(f"Chemical table rows (e+f+g): {chemical}; reference: 3596; delta: {chemical - 3596:+d}")
    if dict(counts) != EXPECTED_COUNTS:
        raise ValueError(f"Unexpected source coverage: {dict(counts)}; inspect before writing")
    print(f"Total rows: {len(rows)}")
    print(f"Rows with valid CAS: {sum(bool(r['cas']) for r in rows)}")
    print(f"Rows retaining cas_raw: {sum(bool(r.get('cas_raw')) for r in rows)}")
    print(f"Blank source names: {audit['blank_names']}")
    print(f"Merged source name cells: {audit['shared_names']}")
    print("378: b No.7 replaced from reviewed scan, PDF page 2")
    args.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
