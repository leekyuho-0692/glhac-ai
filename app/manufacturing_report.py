"""Korean item manufacturing reports: composition evidence, not a company catalogue."""
import re

TITLE = re.compile(r"품\s*목\s*제\s*조\s*보\s*고\s*서")
TITLE_LINES = 12


def title_evidence(text):
    for page in str(text or "").split("\f"):
        lines = [s.strip() for s in page.splitlines() if s.strip()][:TITLE_LINES]
        # OCR may put individual title words/characters on consecutive lines.
        candidates = ("\n".join(lines[start:start + width]) for start in range(len(lines))
                      for width in range(1, min(7, len(lines) - start) + 1))
        for line in candidates:
            if len(line) > 100 or not TITLE.search(line):
                continue
            remainder = TITLE.sub("", line)
            remainder = re.sub(r"식품\s*[·ㆍ.(（]\s*식품첨가물[)）]?|[()（）\s·ㆍ:：-]|갑|을|앞쪽|뒤쪽", "", remainder)
            if remainder in ("", "r", "R"):
                return line
    return None


def parse(text):
    title = title_evidence(text)
    if not title:
        return None
    lines = str(text).splitlines()
    report = {"title": title, "in_source": True, "ingredients": [], "unread_rows": []}
    labels = {"product_name": r"제\s*품\s*명", "manufacturer": r"명\s*칭\s*\(\s*상\s*호\s*\)"}
    for key, pattern in labels.items():
        for index, line in enumerate(lines):
            label = re.search(pattern, line)
            if not label:
                continue
            tail = line[label.end():].strip(" :：|\t")
            if not tail and index + 1 < len(lines):
                tail = lines[index + 1].strip(" :：|\t")
            value = re.split(r"등록요청|요청하는|품목제조보고번호|영업(?:허가|등록)번호|\s{2,}|[|]", tail)[0].strip()
            if value and not re.search(r"유통기한|소비기한|원재료|생년월일|전화번호", value):
                report[key] = value
                report[key + "_evidence"] = line if value in line else line + "\n" + lines[index + 1]
                break
    in_table = False
    for index, line in enumerate(lines):
        compact = re.sub(r"\s+", "", line)
        if re.search(r"원재료명|성분명", compact):
            in_table = True
            continue
        if re.search(r"용도|용법|보관|포장|영양성분|작성방법|품목의특성|보고합니다|위생관리법|식품위생법", compact):
            in_table = False
        if not in_table:
            continue
        row = re.match(r"^\s*(\d{1,3})(?:\s*[.)|]\s*|\s+)(.+)", line)
        if not row:
            continue
        value = re.split(r"\s{2,}|[|ㅣ]", row[2])[0]
        value = re.sub(r"\s+\d+(?:\.\d+)?\s*%(?:혼합)?\s*$", "", value)
        value = value.strip(" |\t")
        if not re.search(r"[가-힣A-Za-z]", value) or re.search(r"배합|성분명|원재료명|해당|제조일|년.*월", value):
            continue
        if value.count('(') != value.count(')') or value.count('[') != value.count(']'):
            report["unread_rows"].append({"evidence": line, "line": index + 1, "reason": "incomplete_row"})
            continue
        report["ingredients"].append({"name": value, "evidence": line, "line": index + 1, "in_source": True})
    report["composition_read"] = bool(report["ingredients"]) and not report["unread_rows"]
    return report


def owned_products(report, company_name, company_key):
    """The report's named manufacturer must match the applicant, never the filename."""
    if not report or not report.get("product_name") or not report.get("manufacturer") or not company_name:
        return []
    def names(value):
        return {company_key(v) for v in (value, re.split(r"\s*\((?!주\))", value)[0]) if company_key(v)}
    return [report["product_name"]] if names(company_name) & names(report["manufacturer"]) else []
