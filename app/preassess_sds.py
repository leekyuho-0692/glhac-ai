"""Section-scoped SDS purpose evidence; never infer use from toxicology."""
import re
from functools import lru_cache

from . import measurement_context as mc

_ONE = re.compile(r"^\s*(?:section\s*)?1\s*[.:)．-]?\s*(?:identification|product\s+and\s+company|"
                  r"화학\s*제품과|제품\s*및\s*회사)", re.I)
_LABEL = re.compile(r"^\s*(?:[가-힣a-z][.)]\s*|[-○•]\s*)?(?:제품명|product\s*name|"
                    r"(?:제품의\s*)?(?:권고\s*)?용도|recommended\s*use|identified\s*use)"
                    r"\s*(?:\([^\n)]*\))?\s*[:：]?\s*(.*)$", re.I)
_END_USE = re.compile(r"사용상\s*주의|일반적\s*주의|제품의\s*사용상의\s*제한|^사용상의\s*제한|"
                      r"공급자|제조자|회사명|긴급\s*(?:전화|연락)|supplier|manufacturer|"
                      r"restrictions?\s+(?:on\s+)?use|uses?\s+advised\s+against", re.I)
_PERSONAL = re.compile(r"피부|구강|외음부|여성|청결제|(?<!비)인체|바디|얼굴|헤어|두피|샴푸|클렌|가글|치약|"
                       r"손\s*(?:소독|세정)|hand\s*(?:saniti[sz]er|wash|soap)|\bskin\b|\boral\b|"
                       r"feminine|intimate|personal\s*care|facial|body\s*wash|shampoo|cosmetic|화장품", re.I)
_FACILITY = re.compile(r"살충|방역|구서|살서|살생물제|개미의\s*구제|해충\s*(?:포획|유인)|쥐\s*및\s*해충|insecticide|rodenticide|"
                       r"pesticide(?![\s_-]+residue)|소독제|살균제|소독약|세정제|세척제|"
                       r"시설|기계|기구|detergent|disinfectant|saniti[sz]er|cleaning|disinfection|"
                       r"세척|세정|소독|살균", re.I)
_RESIDUE = re.compile(r"잔류\s*(?:살충제|농약|방역제)|pesticides?[\s_-]+residues?|"
                     r"residues?\s+of\s+pesticides?", re.I)


@lru_cache(maxsize=64)
def sections(text):
    """Read every GHS section 1 and retain its own composition, including bundles.

    Layout-sorted PDF text is used by the caller when labels and values occupy
    separate columns. No whole-file facility classification leaks into a sibling SDS.
    """
    result, item, section, collecting = [], None, None, False
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if _ONE.match(line):
            item = {"section": len(result) + 1, "line": number, "purpose": [], "composition": []}
            result.append(item)
            section, collecting = 1, False
            continue
        if (mc._heading(mc._REPORT, line) or re.fullmatch(r"사\s*업\s*자\s*등\s*록\s*증.*", stripped)):
            item, section, collecting = None, None, False
        if item is None:
            continue
        if heading := mc._SECTION.match(line):
            section, collecting = int(heading[1]), False
        if section == 1:
            label = _LABEL.match(line)
            if _END_USE.search(re.sub(r'^[-○•]\s*', '', stripped)) and not (label and '용도와' in line):
                collecting = False
            elif label:
                collecting = True
                item['purpose'].append(stripped)
            elif collecting and stripped:
                item['purpose'].append(stripped)
        elif section == 3:
            item['composition'].append(line)
    for item in result:
        item['purpose'] = '\n'.join(item['purpose'])
        item['composition'] = '\n'.join(item['composition'])
        purpose = _RESIDUE.sub(' ', item['purpose'])
        item['personal_care'] = bool(_PERSONAL.search(purpose))
        item['group'] = ('processing_aid' if purpose and _FACILITY.search(purpose)
                         and not item['personal_care'] else 'product')
    return result


def material_uses(name, sections):
    from . import intake
    def composition(section):
        # A narrow CAS/concentration-only column may interrupt a wrapped IUPAC
        # name in sorted PDF text. Preserve the original and join only hyphenated
        # continuations after removing those numeric-only rows for matching.
        text = re.sub(r'(?m)^\s*\d{2,7}-\d{2}-\d\s+[0-9.]+\s*$', '', section['composition'])
        return re.sub(r'-\s*\n\s*(?=\w)', '-', text)
    return [section for section in sections if intake._material_in_source(name, composition(section))]
