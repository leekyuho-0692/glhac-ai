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
    lines = str(text).replace('\f', '\n\f\n').split('\n')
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
    in_table, pending_number, expected_count, table_rows = False, None, None, 0
    unread_footer = False
    numbers = []
    end_headers = {"용도", "용법", "용도용법", "용도및용법", "보관", "보관방법", "포장", "포장재질",
                   "포장방법", "영양성분", "작성방법", "품목의특성", "보고합니다", "위생관리법", "식품위생법"}

    def unread(line, index, reason):
        item = {"evidence": line, "line": index + 1, "reason": reason}
        if item not in report["unread_rows"]:
            report["unread_rows"].append(item)

    for index, line in enumerate(lines):
        if '\f' in line:
            in_table, pending_number = False, None
            unread_footer = False
            continue
        compact = re.sub(r"\s+", "", line)
        if re.search(r"원재료명|성분명", compact) and re.search(r"배합|함량|또는|^원재료명$|^성분명$", compact):
            if count := re.search(r"총\s*(\d+)\s*(?:종|개|건)", line):
                expected_count = int(count[1])
            in_table = True
            unread_footer = False
            table_rows = 0
            continue
        if unread_footer and compact:
            unread(line, index, 'unread_continuation')
        if not in_table or not compact:
            continue
        if re.match(r'^\s*[|]?\s*(?:용도\s*[·ㆍ-]?\s*용법|용도\s*및\s*용법|보관방법|포장방법|포장단위|성상|제품정보)', line):
            if pending_number is not None:
                unread(line, index, 'early_termination')
            if re.sub(r'\s+', '', line) not in end_headers:
                unread(line, index, 'unread_continuation')
                unread_footer = True
            in_table, pending_number = False, None
            continue
        cells = [c.strip() for c in re.split(r"\s{2,}|[|ㅣ\t]|(?<=%)\s+(?=\d{1,3}\s+[가-힣A-Za-z])", line) if c.strip()]
        has_ratio = bool(re.search(r"\d+(?:\.\d+)?\s*%", line))
        for column, cell in enumerate(cells):
            header = re.sub(r"^\d{1,2}[.)]\s*", "", cell)
            if re.sub(r"\s+", "", header) in end_headers:
                if pending_number is not None or column and column < len(cells) - 1:
                    unread(line, index, "early_termination")
                in_table = False
                pending_number = None
                break
            if re.fullmatch(r"(?:번호|순번|배합비율|함량|비율|비고|기타|%)", cell):
                continue
            if re.fullmatch(r"\d+(?:\.\d+)?\s*%(?:혼합)?", cell):
                continue
            row = re.match(r"^(\d{1,3})(?:\s*[.)]\s*|\s+)(.+)", cell)
            if re.fullmatch(r"\d{1,3}[.)]?", cell):
                if pending_number is not None:
                    unread(line, index, "missing_name")
                pending_number = int(cell.rstrip('.)'))
                continue
            number = int(row[1]) if row else pending_number
            value = row[2] if row else cell
            pending_number = None
            value = re.sub(r"\s+\d+(?:\.\d+)?\s*%(?:혼합)?\s*$", "", value).strip()
            if (not re.search(r"[가-힣A-Za-z]", value) or
                    (re.fullmatch(r"[가-힣A-Za-z]", value) and not has_ratio) or
                    re.search(r"판독|기재|뒤쪽|별첨|해당|제조일|발급번호|품목제조보고|처리부서|처리자|년.*월|https?://|"
                              r"합니다|하여야|적습니다|귀하|서명\s*또는|^제품정보|^및\s*포장재질|^용도\s*용법", value) or
                    number == 0 or
                    value.count('(') != value.count(')') or value.count('[') != value.count(']')):
                unread(line, index, "incomplete_row")
                continue
            # Unnumbered continuation names remain readable, but loose OCR
            # paragraphs/footer fragments are retained as unread evidence. They
            # must not become invented ingredients, nor silently end the table.
            single_name = bool(re.fullmatch(r"[가-힣]{2,}|[A-Za-z][A-Za-z-]{2,}", value))
            if number is None and not has_ratio and not (table_rows and single_name):
                unread(line, index, "unread_continuation")
                continue
            if number is not None:
                numbers.append(number)
            table_rows += 1
            report["ingredients"].append({"name": value, "evidence": line, "line": index + 1,
                                          "column": column + 1, "number": number, "in_source": True})
    if pending_number is not None:
        unread(lines[-1], len(lines) - 1, "missing_name")
    if numbers and set(numbers) != set(range(1, max(numbers) + 1)):
        unread("원재료 행 번호: " + ", ".join(map(str, numbers)), len(lines) - 1, "row_count_mismatch")
    if expected_count is not None and len(report["ingredients"]) != expected_count:
        unread(f"총 {expected_count}종 / 판독 {len(report['ingredients'])}종", len(lines) - 1, "row_count_mismatch")
    report["composition_read"] = bool(report["ingredients"]) and not report["unread_rows"]
    return report


def owned_products(report, company_name, company_key):
    """The report's named manufacturer must match the applicant, never the filename."""
    if not report or not report.get("product_name") or not report.get("manufacturer") or not company_name:
        return []
    def names(value):
        return {company_key(v) for v in (value, re.split(r"\s*\((?!주\))", value)[0]) if company_key(v)}
    return [report["product_name"]] if names(company_name) & names(report["manufacturer"]) else []
