#!/usr/bin/env python3
"""Merge Korean aliases from saved MFDS cosmetic-ingredient JSON responses.

Input dataset: data.go.kr 15111774 (화장품 원료성분정보).

No API calls or translations are performed. English names use the existing 301
index exactly; supplied CAS must equal the sole CAS of an e/f/g row.
CAS is required unless --allow-missing-cas is set: only an empty CAS may then
match a unique e/f/g row with zero or one CAS, by its exact English index key.
Missing CAS is recorded in source without inventing a CAS value.
A Korean name shared by different English/CAS identities anywhere in the input
is withheld, including synonyms and records that are not in the 301 index.

Usage: python scripts/build_kepkaban301_ko_aliases.py response.json --dry-run
Use repeated --ko-key/--en-key/--cas-key/--synonym-key options to override field
names. Nested response/body/items/item wrappers and arrays of responses work.
--include-synonyms opts in to alternate Korean names (lists or strings separated
by semicolons, pipes or newlines). Commas and slashes are not split because they
can be part of chemical names. Synonyms always participate in conflict checks.
Existing output entries must also pass alias admission and are removed when
the input proves their name ambiguous.
Generated additions still require source review: a matching name or CAS does
not establish animal, fermentation or alcohol provenance.

Counts added/conflicts/unchanged refer to normalized Korean names; excluded
counts rejected names, or records with no usable Korean name.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import screening


DATA = ROOT / "app/data"
SOURCE = "MFDS 화장품 원료성분정보"
SOURCE_MISSING_CAS = "MFDS 화장품 원료성분정보 (영문 표준명 일치, CAS 미기재)"
DEFAULT_KEYS = {
    "ko": ("INGR_KOR_NAME", "INGR_KOR_NM", "INGR_KOR", "ingrKorName"),
    "en": ("INGR_ENG_NAME", "INGR_ENG_NM", "INGR_ENG", "ingrEngName"),
    "cas": ("CAS_NO", "CAS_NUMBER", "CAS", "casNo"),
    "synonym": ("INGR_SYNONYM", "ORIGIN_MAJOR_KOR_NAME", "ORIGIN_MAJOR_KOR_NM", "originMajorKorName"),
}


def name_key(value):
    return screening._kma_key(screening._kepkaban301_colour_name(value))


def records_in(value, keys):
    """Find records in saved responses without assuming a particular wrapper."""
    if isinstance(value, list):
        for item in value:
            yield from records_in(item, keys)
    elif isinstance(value, dict):
        if any(key in value for kind in ("ko", "en") for key in keys[kind]):
            yield value
        else:
            for item in value.values():
                yield from records_in(item, keys)


def field_value(record, keys):
    for key in keys:
        value = record.get(key)
        if value is not None and value != [] and not (isinstance(value, str) and not value.strip()):
            return value
    return None


def korean_names(record, keys, include_synonyms):
    standard = field_value(record, keys["ko"])
    names = [standard.strip()] if isinstance(standard, str) and standard.strip() else []
    if include_synonyms:
        synonyms = field_value(record, keys["synonym"])
        if isinstance(synonyms, str):
            synonyms = re.split(r"[;|\n]+", synonyms)
        if isinstance(synonyms, list):
            names.extend(value.strip() for value in synonyms
                         if isinstance(value, str) and value.strip())
    return list(dict.fromkeys(names))


def merge_aliases(records, existing, names, denied, *, keys=None, include_synonyms=False,
                  allow_missing_cas=False):
    """Return preserved entries plus unambiguous additions and an audit count."""
    keys = keys or DEFAULT_KEYS
    records = list(records)
    incumbents = {key: {(r["section"], r["no"]) for r in rows}
                  for key, rows in names.items()}
    for entry in existing:
        if (not isinstance(entry, dict) or not isinstance(entry.get("alias"), str)
                or not isinstance(entry.get("section"), str) or type(entry.get("no")) is not int):
            raise ValueError("Existing output must contain alias/section/no objects")
        incumbents.setdefault(name_key(entry["alias"]), set()).add((entry["section"], entry["no"]))

    # Record identities before *any* eligibility filtering. An unlisted or
    # malformed record can still prove that a Korean name is ambiguous.
    identities, selected = {}, set()
    for record in records:
        english = field_value(record, keys["en"])
        cas = field_value(record, keys["cas"])
        identity = (name_key(english) if isinstance(english, str) else None,
                    json.dumps(cas.strip() if isinstance(cas, str) else cas, sort_keys=True))
        for alias in korean_names(record, keys, include_synonyms=True):
            identities.setdefault(name_key(alias), set()).add(identity)
        selected.update(name_key(alias) for alias in korean_names(record, keys, include_synonyms))
    ambiguous = {key for key, values in identities.items() if len(values) > 1}
    candidates, excluded = {}, Counter()
    retained = []
    for entry in existing:
        if name_key(entry["alias"]) in ambiguous:
            continue
        if screening._kepkaban301_ko_alias_risk(entry["alias"]):
            excluded["risky_korean_name"] += 1
        else:
            retained.append(entry)

    for record in records:
        aliases = korean_names(record, keys, include_synonyms)
        if not aliases:
            excluded["missing_korean_name"] += 1
            continue
        aliases = [alias for alias in aliases if name_key(alias) not in ambiguous]
        if not aliases:
            continue
        english = field_value(record, keys["en"])
        if not isinstance(english, str) or not english.strip():
            excluded["missing_english_name"] += len(aliases)
            continue
        english = english.strip()
        en_key = name_key(english)
        cas = field_value(record, keys["cas"])
        if cas is None and not allow_missing_cas:
            excluded["missing_cas"] += len(aliases)
            continue
        if isinstance(cas, str):
            cas = cas.strip()
        if cas is not None and (not isinstance(cas, str) or not screening._valid_cas(cas)):
            excluded["invalid_or_multiple_cas"] += len(aliases)
            continue
        matched = {(r["section"], r["no"]): r for r in names.get(en_key, [])}
        if not matched:
            excluded["english_not_indexed"] += len(aliases)
            continue
        if any(row["section"] not in {"e", "f", "g"} for row in matched.values()):
            excluded["non_chemical_section"] += len(aliases)
            continue
        if any(len(row["cas"]) > 1 for row in matched.values()):
            excluded["multiple_cas_row"] += len(aliases)
            continue
        if cas is None:
            if len(matched) != 1:
                excluded["multiple_english_rows"] += len(aliases)
                continue
        else:
            matched = {identity: row for identity, row in matched.items() if row["cas"] == [cas]}
            if not matched:
                excluded["cas_mismatch"] += len(aliases)
                continue
        for alias in aliases:
            key = name_key(alias)
            if (not re.search(r"[가-힣]", alias)
                    or not screening._kepkaban301_alias_valid(alias, manual=True)):
                excluded["invalid_korean_name"] += 1
                continue
            if screening._kepkaban301_ko_alias_risk(alias):
                excluded["risky_korean_name"] += 1
                continue
            # A deny is not evidence for selecting the other row of an
            # ambiguous English name; withhold the name until it is resolved.
            if any((*identity, key) in denied or (*identity, en_key) in denied for identity in matched):
                excluded["denied"] += 1
                continue
            group = candidates.setdefault(key, {"rows": set(), "entries": []})
            group["rows"].update(matched)
            if len(matched) == 1:
                section, no = next(iter(matched))
                entry = dict(alias=alias, section=section, no=no,
                             source=SOURCE_MISSING_CAS if cas is None else SOURCE, en=english)
                if cas is not None:
                    entry["cas"] = cas
                group["entries"].append(entry)

    additions = []
    conflicts = len(ambiguous & (selected | {name_key(entry["alias"]) for entry in existing}))
    unchanged = 0
    for key, group in sorted(candidates.items()):
        previous = incumbents.get(key, set())
        if len(group["rows"] | previous) != 1:
            conflicts += 1
        elif previous:
            unchanged += 1
        else:
            # Stable across input file order.
            additions.append(min(group["entries"], key=lambda e: (e["en"], e["alias"], e.get("cas", ""))))
    additions.sort(key=lambda e: (e["section"], e["no"], e["alias"]))
    return retained + additions, {
        "added": len(additions), "conflicts": conflicts,
        "removed": len(existing) - len(retained),
        "excluded": sum(excluded.values()), "unchanged": unchanged,
        "excluded_reasons": dict(sorted(excluded.items())),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inputs", nargs="+", type=Path, help="Saved MFDS JSON response files")
    parser.add_argument("--output", type=Path, default=DATA / "kepkaban301_aliases_ko.json")
    parser.add_argument("--catalogue", type=Path, default=DATA / "kepkaban301.json")
    parser.add_argument("--manual-aliases", type=Path, default=DATA / "kepkaban301_aliases.json")
    parser.add_argument("--include-synonyms", action="store_true")
    parser.add_argument("--allow-missing-cas", action="store_true",
                        help="Allow empty CAS only for an exact English key identifying one e/f/g row with 0-1 CAS")
    parser.add_argument("--dry-run", action="store_true", help="Print counts without writing any file")
    for kind in DEFAULT_KEYS:
        parser.add_argument(f"--{kind}-key", action="append", help=f"Override {kind} field names (repeatable)")
    args = parser.parse_args(argv)
    keys = {kind: getattr(args, f"{kind}_key") or defaults for kind, defaults in DEFAULT_KEYS.items()}
    try:
        existing = json.loads(args.output.read_text(encoding="utf-8")) if args.output.exists() else []
        if not isinstance(existing, list):
            raise ValueError("Existing output must be a JSON array")
        manual = json.loads(args.manual_aliases.read_text(encoding="utf-8"))
        if not isinstance(manual, (dict, list)):
            raise ValueError("Manual aliases must be an array or an aliases/deny object")
        denied = {(entry["section"], entry["no"], name_key(entry["alias"]))
                  for entry in (manual.get("deny", []) if isinstance(manual, dict) else [])}
        names, _ = screening._load_kepkaban301(args.catalogue, aliases_path=args.manual_aliases,
                                              ko_aliases_path=False)
        if not names:
            raise ValueError("The 301 name index is empty or unavailable")
        records = []
        for path in args.inputs:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            found = list(records_in(payload, keys))
            if not found:
                raise ValueError(f"No ingredient records in {path}; check --ko-key and --en-key")
            records.extend(found)
        merged, stats = merge_aliases(records, existing, names, denied, keys=keys,
                                      include_synonyms=args.include_synonyms,
                                      allow_missing_cas=args.allow_missing_cas)
        if not args.dry_run and merged != existing:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(stats, dry_run=args.dry_run), ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
