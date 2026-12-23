"""Deterministic, labelled fields from GLHAC Form.1 / Form.2."""
import re


_TITLE = re.compile(r"^\s*\(?\s*form\s*\.?\s*([12])\s*\)?\s*"
                    r"(client\s+intake\s+form|facility\s+data\s+form)\b", re.I)


def form_number(line):
    # Titles are short; bound matching before optional whitespace can backtrack.
    match = _TITLE.match(line.strip()[:200])
    if match and ((match[1] == "1") == match[2].lower().startswith("client")):
        return int(match[1])
    return None


def is_application_form(text):
    lines = (text or "").splitlines()
    if not any(form_number(cell) for line in lines[:40] for cell in line.split("|")):
        return False
    # Combined applications must still pass through ingredient/process extraction.
    return not any(re.match(r"\s*[\[(]?\s*(?:(?:시트/제품명|제품/시트)\s*:\s*)?"
                            r"(?:form\s*[. -]?\s*[3-5]\b|전성분|공정|(?:manufacturing\s+)?process\b)",
                            cell.strip()[:200], re.I) for line in lines for cell in line.split("|"))


def field_format_ok(key, value):
    """Label matching proves ownership; contact and numeric fields also need syntax checks."""
    if not isinstance(value, str) or len(value) > 200:
        return False
    if key == "email" or key.endswith("_email"):
        return bool(re.fullmatch(r"[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+", value))
    if key == "phone" or key.endswith("_phone"):
        return bool(re.fullmatch(r"\+?[\d() .-]+", value) and 7 <= len(re.sub(r"\D", "", value)) <= 15)
    if key in ("employee_count", "product_count", "annual_revenue"):
        # Accept reported quantities with grouping/units, but not form instructions.
        number = r"\d+(?:(?:,\s*|\s+)\d{3})*"
        if key == "annual_revenue":
            number += r"(?:\.\d+)?"
        currency = r"(?:USD|KRW|IDR|Rp|[$₩])"
        unit = rf"(?:명|개|종|원|억|만|천|orang|people|items|produk|{currency})"
        return bool(re.fullmatch(rf"(?:{currency}\s*)?{number}(?:\s*{unit})*", value.strip(), re.I))
    # Capacity may carry a unit and separate production lines, but must contain a quantity.
    if key == "production_capacity":
        return bool(re.search(r"\d", value))
    return True


# Bilingual labels are consumed together, so captions never become field values.
_LABELS = [
    ("company_name", r"Client Organization\s*/\s*Company Name", r"고객\s*기관/회사\s*이름|회사명"),
    ("factory_company_name", r"Manufacturer Name", r"제조업체\s*이름|제조업체명"),
    ("factory_address", r"Manufacturer Address", r"제조업체\s*주소|공장\s*주소"),
    ("factory_email", r"Facility Email Address", r"시설\s*메일\s*주소"),
    ("responsible_person", r"Client Name", r"고객\s*이름|대표자"),
    ("office_phone", r"Office Phone", r"사무실\s*전화번호"),
    ("phone", r"Cell Phone", r"핸드폰\s*전화번호"),
    ("email", r"Email Address", r"메일\s*주소"),
    ("address", r"Address", r"회사\s*주소"),
    ("city", r"City", r"도시"), ("country", r"Country", r"국가"), ("zip", r"ZIP Code", r"우편번호"),
    ("business_type", r"Occupation/Business Type", r"직종/사업\s*유형"),
    ("pic_name", r"Person In Charge\s*\(PIC\)\s*Name", r"담당자\s*이름"),
    ("pic_title", r"PIC Title", r"담당자\s*직책"),
    ("pic_phone", r"PIC Mobile\s*Phone", r"담당자\s*핸드폰\s*전화번호"),
    ("pic_email", r"PIC Email Address", r"담당자\s*메일\s*주소"),
    ("cp_name", r"Contact Person\s*\(CP\)\s*Name", r"업무담당자\s*이름"),
    ("cp_title", r"CP Title", r"업무\s*담당자\s*직책"),
    ("cp_phone", r"CP Mobile\s*Phone", r"업무\s*담당자\s*핸드폰\s*전화번호"),
    ("cp_email", r"CP Email Address", r"업무\s*담당자\s*메일\s*주소"),
    ("registration_type", r"Registration Type", r"등록유형"),
    ("application_type", r"Ap{1,2}lication Type", r"신청유형"),
    ("registration_status", r"Registration Status", r"등록현황"),
    ("product_type", r"Product Type", r"제품유형"),
    ("si_halal", r"Does Si HALAL exist", r"Si할랄\s*존재여부"),
    ("marketing_type", r"Product Marketing Type", r"제품\s*마케팅\s*유형"),
    ("employee_count", r"Total Employee", r"총\s*직원\s*수"),
    ("production_capacity", r"Production Capacity", r"생산능력"),
    ("tax_id", r"ID TAX Company", r"세금\s*ID"),
    (None, r"Date", r"날짜"),
    (None, r"Agent/Representative Name", r"에이전트/대표자\s*이름"),
    (None, r"Client Information", r"고객\s*정보"),
    (None, r"Facility Data Information", r"시설\s*데이터\s*정보"),
]
_LABELS = [(key, re.compile(r"^(?:" + en + r"(?:\s+(?:" + ko + r"))?|" + ko +
                           r")(?=$|[\s:：])\s*[:：]?\s*", re.I)) for key, en, ko in _LABELS]
_CHOICES = {"registration_type", "application_type", "registration_status", "product_type",
            "marketing_type", "tax_id"}


def parse_fields(text):
    fields, values, key, section = {}, [], None, None

    def finish():
        if not key:
            return
        value = " ".join(dict.fromkeys(values)).strip()
        if key in _CHOICES:
            value = re.sub(r"\([^)]*\)", "", value).strip()
        if re.search(r"[□☐☑☒✓✔]|\[[ xX]\]", value):
            value = " ".join(m[1].strip() for m in re.finditer(
                r"(?:[☑☒✓✔]|\[[xX]\])\s*(.*?)(?=[□☐☑☒✓✔]|\[[ xX]\]|$)", value))
        if value and len(value) <= 200 and value.casefold() not in ("n/a", "na", "-", "—", "none", "해당없음"):
            fields.setdefault(key, value)

    for line in (text or "").splitlines():
        # Merged DOCX cells or extracted repeated table cells have the same value.
        for cell in dict.fromkeys(part.strip() for part in line.split("|")):
            if not cell:
                continue
            number = form_number(cell)
            if number:
                finish()
                section, key, values = number, None, []
                continue
            if not section:
                continue
            for field, pattern in _LABELS:
                match = pattern.match(cell)
                if not match:
                    continue
                finish()
                key, values = field, []
                if section == 2:
                    key = {"office_phone": "factory_phone", "city": "factory_city",
                           "country": "factory_country", "zip": "factory_zip"}.get(key, key)
                    if key and not key.startswith("factory_"):
                        key = None  # Facility contacts never overwrite applicant contacts.
                if cell[match.end():].strip():
                    values.append(cell[match.end():].strip())
                break
            else:
                if key:
                    values.append(cell)
    finish()
    return fields
