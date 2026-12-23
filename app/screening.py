"""원재료 스크리닝 — 설계 24.13.5 결정 로직."""
import json
import logging
import os
from contextvars import ContextVar
from datetime import date
from functools import lru_cache
from pathlib import Path
import re
import unicodedata
from .models import IngredientOntology
from .kma1360 import name_exclusion_reasons, normalize_name as _kma_key

_CACHE = {"by_e": {}, "by_alias": {}, "alias_tok": [], "negated": None}


def _kma_name_only_allowed(*, e_number=None, source=None, cert_no=None, note="", docs=None,
                           source_known=True):
    """모든 KMA 파생 경로가 공유하는 이름 단독 조건."""
    return (source_known and not docs
            and not any(str(value).strip() for value in (note, source, e_number, cert_no)
                        if value is not None))


def load_ontology(db):
    _CACHE["by_e"], _CACHE["by_alias"], _CACHE["alias_tok"] = {}, {}, []
    _CACHE["by_kma_name"] = {}
    for it in db.query(IngredientOntology).all():
        if it.e_number:
            _CACHE["by_e"][extract_e_number(it.e_number)] = it
        names = [it.canonical_name]
        for v in (it.aliases or {}).values():
            names += v if isinstance(v, list) else [v]
        for n in names:
            if n:
                identity = _kma_key(n)
                previous = _CACHE["by_kma_name"].get(identity)
                if previous is None or _item_rank(it) < _item_rank(previous):
                    _CACHE["by_kma_name"][identity] = it
                key = _norm_key(n)
                previous = _CACHE["by_alias"].get(key)
                if previous is None or _item_rank(it) < _item_rank(previous):
                    _CACHE["by_alias"][key] = it
                tok = _tokens(key)
                if len(tok) >= 2:          # 단일 토큰 별칭은 과잉매칭이라 토큰매칭에서 제외
                    _CACHE["alias_tok"].append((tok, key, it))
    _CACHE["negated"] = _negation_pattern()


# 표기 변형 흡수용 불용어 — 의미를 담지 않는 연결어만. 'powder/extract' 같은 형태어는
# 성분 구분에 쓰이므로 절대 넣지 마라(과잉매칭이 난다).
_STOPWORDS = {"of", "and", "the", "with", "for", "a", "an", "in", "on", "de", "dan"}


# 상품명에 붙는 계량 단위 — 인도네시아 실무 자료는 성분명이 아니라 상품명으로 적힌다
# ('Minyak Bimoli 5 Liter', 'DAGING POTONG 1 KG BRAVOO'). 수량·단위는 성분 구분에
# 기여하지 않으므로 토큰에서 뺀다. 브랜드는 열거할 수 없어 제거하지 않는다
# (부분문자열 매칭이 'minyak'을 잡아주므로 굳이 지울 필요도 없다).
_UNITS = {"kg", "g", "gr", "gram", "mg", "l", "liter", "litre", "ltr", "ml", "cc",
          "pcs", "pack", "pak", "box", "dus", "btl", "botol", "sachet", "renceng",
          "bungkus", "kaleng", "galon", "lusin", "ton"}


def _tokens(text):
    """어순·복수형·구두점 차이를 흡수한 토큰 집합.
    'Sucrose Fatty Acid Esters' 와 'sucrose esters of fatty acids' 가 같은 집합이 된다.
    숫자·계량단위는 제외한다(상품명의 용량 표기가 매칭을 방해하지 않게)."""
    out = set()
    for t in re.split(r"[^0-9a-z가-힣]+", (text or "").lower()):
        if not t or t in _STOPWORDS or t in _UNITS or t.isdigit():
            continue
        # 단순 복수형 정규화: acids→acid, esters→ester. 'ss'로 끝나거나 짧은 말은 건드리지 않는다.
        if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.add(t)
    return out


_STATUS_RANK = {"haram": 0, "mushbooh": 1, "halal": 2}
_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y",
    "і": "i", "ї": "i", "ј": "j", "ѕ": "s", "к": "k", "м": "m", "т": "t",
    "в": "b", "н": "h", "ӏ": "l", "α": "a", "ε": "e", "ο": "o", "ρ": "p",
    "χ": "x", "ι": "i", "κ": "k", "τ": "t", "ν": "v", "υ": "y", "β": "b",
    "η": "h", "μ": "m", "ζ": "z", "Ν": "n",
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "−": "-",
})
_E_NUMBER_RE = re.compile(r"(?<![a-z0-9])(?:e|ins)[-\s]?(\d{3,4}[a-z]?)(?![a-z0-9])", re.I)
_SPELLED_WORD_RE = re.compile(r"(?<!\w)[a-z](?:[ \t.,:;!?/·_+|\\-]+[a-z](?!\w))+(?!\w)")
_HIGH1_LATIN = (
    "pork|pig|hog|swine|babi|porcine|lard|bacon|ham|gammon|prosciutto|pepperoni|"
    "pancetta|chorizo|blood|darah|carrion|bangkai|human|placenta|khamr|wine|beer|rum|"
    "rhum|mirin|ang ciu|sake|champagne|tuak|brem|vodka|whisky|whiskey|brandy|liquor"
).split("|")
_HIGH1_KOREAN = ("돼지|돈육|돈지|돈피|돈골|삼겹살|라드|맛술|미림|청주|주정|베이컨|포크|돈까스|돈가스|"
                 "와인|맥주|소주|위스키|브랜디|막걸리|사케").split("|")
_HIGH2_WORDS = (
    "animal|hewani|beef|bovine|cow|chicken|turkey|duck|mutton|lamb|poultry|meat|fat|gelatin|collagen|rennet|tallow|bone|skin"
).split("|")
_HIGH2_KOREAN = "비프|치킨|햄|소시지|육포|미트볼|햄버거".split("|")
_KOREAN_RISK_STEMS = frozenset(_HIGH1_KOREAN + _HIGH2_KOREAN)


def _item_rank(it):
    return (_STATUS_RANK.get(it.default_status, 3), _SEVERITY_RANK.get(it.severity, 3))


def _fold_unicode(s):
    s = unicodedata.normalize("NFKC", s or "").translate(_CONFUSABLES).casefold().translate(_CONFUSABLES)
    s = "".join(c for c in unicodedata.normalize("NFD", s)
                if unicodedata.category(c) not in ("Mn", "Cf"))
    return unicodedata.normalize("NFC", s)


def extract_e_numbers(text):
    """E/INS 번호를 숫자 치환 전에 읽어 E 번호로 통일한다. E1200을 E120으로 읽지 않는다."""
    return list(dict.fromkeys("E" + m.group(1).upper()
                             for m in _E_NUMBER_RE.finditer(_fold_unicode(text))))


def extract_e_number(text):
    numbers = extract_e_numbers(text)
    # 복수 번호를 단일 DB 필드에 담을 때도 가장 위험한 번호를 대표값으로 남긴다.
    return min(numbers, key=lambda n: _item_rank(_CACHE["by_e"][n])
               if n in _CACHE["by_e"] else (4, 4)) if numbers else None


def _norm_key(s, one="i"):
    """유니코드·발음 기호·혼동문자·철자 숫자를 접되 E 번호는 보존한다."""
    # PDF line wrapping must not split the verb in a negative declaration.
    # Other line/sentence boundaries still stop negation propagation.
    s = re.sub(r"\b((?:does|do|is|are|was|were|that|which)[ \t]+not)[ \t]*\r?\n[ \t]*"
               r"(contain(?:ing)?\b)", r"\1 \2", s or "", flags=re.I)
    s = re.sub(r"[\r\n]+", ";", _fold_unicode(s))
    for a, b in (("\u201c", '"'), ("\u201d", '"'), ("\u2018", "'"), ("\u2019", "'"),
                 ("\u00a0", " ")):
        s = s.replace(a, b)
    digits = str.maketrans({"4": "a", "0": "o", "1": one, "3": "e"})
    def fold_words(part):
        return re.sub(r"[a-z0-9]*[a-z][a-z0-9]*", lambda m: m.group().translate(digits), part)
    out, start = [], 0
    for m in _E_NUMBER_RE.finditer(s):
        out.extend((fold_words(s[start:m.start()]), "e" + m.group(1)))
        start = m.end()
    s = "".join(out) + fold_words(s[start:])
    return re.sub(r"\s+", " ", s).strip()


def _negation_pattern():
    """별칭에 인접한 부정만 읽는다. 병렬 목록도 접속어 바로 뒤의 별칭까지만."""
    targets = set(_HIGH1_LATIN + _HIGH1_KOREAN + _HIGH2_WORDS + _HIGH2_KOREAN)
    targets.update(("동물성", "동물", "ethanol", "에탄올", "alcoholic"))
    for alias, it in {**_CACHE["by_alias"], **_CACHE["by_e"]}.items():
        if it.default_status == "haram" or it.severity == "high":
            key = _norm_key(alias)
            targets.update((key, _punctuation_key(key)))
    targets.discard("")
    # non-pork gelatin / 무돼지 젤라틴의 generic gelatin 증빙 요구는 남긴다.
    # free from pork gelatin / pork gelatin-free는 명시된 전체 별칭을 부정한다.
    ordered = sorted(targets, key=lambda t: (len(t), t))
    short = "(?:" + "|".join(re.escape(t) for t in ordered) + ")"
    long = "(?:" + "|".join(re.escape(t) for t in reversed(ordered)) + ")"
    # 'no pork or lard'는 병렬 부정이지만 'no pork or contains lard'의 두 번째
    # 구에는 전파하지 않는다. 임의의 중간 단어를 건너뛰는 wildcard는 쓰지 않는다.
    listed = long + r"(?!\w)(?:\s+(?:and|or|dan|atau|및|또는)\s+" + long + r"(?!\w))*"
    prefix = (r"free[\s-]*from[\s-]+|without\s+|no\s+(?:added\s+)?|"
              r"(?:does\s+not|do\s+not|(?:is\s+|are\s+)?not)\s+contain(?:ing)?\s+|contains?\s+no\s+|"
              r"bebas\s+(?:dari\s+)?|tanpa\s+|tidak\s+mengandung\s+")
    suffix = (r"[\s-]*(?:free|프리)(?!\w)|"
              r"\s+(?:(?:is|are)\s+)?(?:not\s+(?:present|contained|included)|absent)(?!\w)|"
              r"(?:[이가은는을를])?\s*(?:유래\s*)?(?:성분\s*)?(?:전혀\s*)?(?:무첨가|불포함|미함유|"
              r"(?:함유하|포함하|들어\s*있)지\s*않(?:는다|음|는|다)|"
              r"없(?:지\s*않(?:은|다|음)|다는|음|는|다))(?!\w)")
    beverages = sorted({alias for alias, item in _CACHE["by_alias"].items()
                        if item.ingredient_uid == "ing.ethanol_beverage"}, key=lambda s: (-len(s), s))
    nonalcohol_beverage = (
        r"(?:non[\s-]*alcoholic|alcohol[\s-]*free|무\s*알(?:코올|콜)|알(?:코올|콜)\s*프리)"
        r"\s*(?P<beverage>" + "|".join(re.escape(alias) for alias in beverages) + r")(?!\w)"
        if beverages else r"(?!)")
    return re.compile(
        r"(?<!\w)(?:(?P<nonalcohol_beverage>" + nonalcohol_beverage + r")|"
        r"(?P<narrow>non[\s-]*|[무無비][\s-]*)(?P<narrow_risk>" + short + r")(?!\w)|"
        r"(?P<prefix>" + prefix + r")(?P<risks>" + listed + r")|"
        r"(?P<suffix_risk>" + long + r")(?P<suffix>" + suffix + r"))")


_OUTER_NEGATION = re.compile(r"(?<!\w)(?:(?:not|never|tidak|bukan)[\s-]+"
                             r"(?:(?:entirely|completely|fully|totally|always|necessarily|guaranteed|sepenuhnya)\s+|"
                             r"assured\s+to\s+be\s+)?|"
                             r"(?:cannot|can't|can\s+not)\s+(?:guarantee|certify|confirm)\s+)$")


def _without_negated_risks(key):
    pattern = _CACHE["negated"]
    if pattern is None:  # ontology 적재 전에도 v1 키워드는 같은 부정 규칙을 쓴다.
        pattern = _negation_pattern()
    def replace(match):
        # not free from / not pork-free / tidak bebas 는 함유 쪽으로 남긴다.
        # 바로 앞의 부정만 확인하므로 다른 구의 not은 영향을 주지 않는다.
        if _double_negation(key, match):
            if match.group("nonalcohol_beverage"):
                return match.group("beverage")
            return (match.group("narrow_risk") or match.group("risks")
                    or match.group("suffix_risk"))
        return " "

    return pattern.sub(replace, key)


def _double_negation(key, match):
    return bool(_OUTER_NEGATION.search(key[:match.start()])
                or re.search(r"없지\s*않", match.group("suffix") or "")
                or ((match.group("suffix") or "") and re.match(
                    r"\s*(?:뜻(?:은|이)?\s*아니|것(?:은|이)?\s*아(?:님|니)|(?:다고|다고는|다는)\s*(?:말|할|뜻)|"
                    r"(?:것이라고|것이\s*아니라고)\s*할\s*수\s*없)", key[match.end():])))


def negated_declarations(text):
    """Keep negative assertions as evidence, without treating them as certification."""
    pattern = _CACHE["negated"] or _negation_pattern()
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n\s*\n", text or ""):
        key = _norm_key(sentence)
        for match in pattern.finditer(key):
            if not _double_negation(key, match):
                item = {"declaration": match[0], "evidence": sentence.strip(), "reason": "negative_declaration"}
                if item not in out:
                    out.append(item)
    return out


def _mask_with_boundary(match):
    """Keep offsets/newlines and stop negation crossing an excluded span."""
    masked = re.sub(r"[^\r\n]", " ", match[0])
    return re.sub(r"[^\r\n]", ";", masked, count=1)


def risk_evidence(text, uid):
    """Find source sentences for one detected concept; never substitute its display name."""
    aliases = [(alias, it) for alias, it in _CACHE["by_alias"].items() if it.ingredient_uid == uid]
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n", text or ""):
        contextual = sentence
        for phrase, _ in _CONTEXT_PHRASES:
            contextual = phrase.sub(_mask_with_boundary, contextual)
        # Use the detector's spelling restoration and chemical disambiguation
        # here too: a raw substring prefilter loses L a r d / P.O.R.K evidence.
        keys = _name_keys(contextual, ethanol_aliases=uid == "ing.ethanol")
        alcohol_keys = keys if uid == "ing.ethanol" else None
        for alias, it in aliases:
            if not any(_contains_alias(key, alias, it) for key in keys):
                continue
            if _generic_alcohol_alias(alias, it):
                if alcohol_keys is None:
                    alcohol_keys = _name_keys(contextual, ethanol_aliases=True)
                if not any(_contains_alias(key, alias, it) for key in alcohol_keys):
                    continue
            if sentence.strip() and sentence.strip() not in out:
                out.append(sentence.strip())
            break
    return out


def _punctuation_key(key):
    # 철자 복원은 _name_keys에서 전체 구간에만 적용한다. 일반 문장 경계는 유지한다.
    return re.sub(r"[^\w\s,;:!?().\[\]{}/·-]|_", "", key)


_NONRISK_HOMONYMS = re.compile(
    r"\bindigo\s+carmine\b|인디고\s*카민|돼지(?:감자|호박)|(?:코|글루)카민|우지\s*녹차|"
    r"그라햄|그래햄|햄프|소시지나무|아포크린|포크\s*레인|포크베리|포크위드|리포크림|"
    r"비프로폴리스|비프로스트|비프리|치킨무(?=$|[\s,;()/]|절임|피클|즙|국|우|액|채)|"
    r"(?:와인|맥주|주정|막걸리|청주)(?=\s*식초)|맥주(?=\s*(?:건조\s*)?효모)|"
    r"\b(?:wine|beer|spirit)(?=[\s-]+vinegars?\b)|"
    r"\b(?:beer|brewer'?s?)(?=[\s-]+(?:dried[\s-]+)?yeasts?\b)", re.I)
_NON_PORK_HAM = re.compile(r"\b((?:chicken|turkey|beef|bovine|duck|poultry|mutton|lamb)\s+)ham\b", re.I)
_NON_ETHANOL_PREFIX = (
    r"benzyl|benzil|벤질|cetyl|setil|세틸|stearyl|stearil|스테아릴|"
    r"cetearyl|setearil|세테아릴|lauryl|lauril|라우릴|myristyl|miristil|미리스틸|"
    r"behenyl|behenil|베헤닐|oleyl|oleil|올레일|isostearyl|isostearil|이소스테아릴|"
    r"phenethyl|phenyl\s+ethyl|fenil\s+etil|fenetil|페네틸|"
    r"isopropyl|isopropil|이소프로필|polyvinyl|polivinil|폴리비닐|"
    r"fatty")  # Explicit non-ethanol name in intake's former chemical mask.
# Exact additional chemical names from app/data/kepkaban301.json, section f.
# Keep the complete registered names (including salts/derivatives), not arbitrary
# modifiers or carbon-number families. Tests verify every name against the table.
_REGISTERED_NON_ETHANOL_NAMES = (
    "Nicotinyl Alcohol Tartrate",                 # 241
    "4-Methoxybenzyl Alcohol",                   # 450
    "4-Methylbenzyl Alcohol",                    # 502
    "Patchouli Alcohol",                        # 1083
    "Beta.-Caryophyllene Alcohol",               # 1180
    "2-Cyclohexylethyl Alcohol",                 # 1226
    "Alcohols, C6-10, Ethoxylated Propoxylated",   # 1234
    "Alcohols, C8-10-Iso-, C9-Rich",              # 1235
    "Dihydro Cuminyl Alcohol",                   # 1244
    "Isodecyl Alcohol",                         # 1249
    "P-Hydroxybenzyl Alcohol",                   # 1474
    "Furfuryl Alcohol",                         # 1497
    "Cinnamyl Alcohol",                         # 1505
    "4-Isopropylbenzyl Alcohol",                 # 1509
    "Anisyl Alcohol",                           # 1510
    "Allyl Alcohol",                            # 1535
    "Isobutyl Alcohol",                         # 2611
    "Normal Buthyl Alcohol",                    # 2695 (table spelling)
    "2,4-Dichlorobenzyl Alcohol",                # 2937
    "Dichlorobenzyl Alcohol",                    # 2937, name_en
    "Arachidyl Alcohol",                        # 3417
    "C9-15 Fluoroalcohol Phosphate",             # 3427
)
# A registered '<chemical> Alcohol' also owns '(Alcohol)' and translated
# alcohol suffixes. Derive the chemical prefix only from these explicit rows.
_NON_ETHANOL_PREFIX += "|" + "|".join(
    re.escape(prefix).replace(r"\ ", r"\s+") for prefix in sorted(
        {_norm_key(name.removesuffix(" Alcohol"), one)
         for name in _REGISTERED_NON_ETHANOL_NAMES if name.endswith(" Alcohol") for one in ("i", "l")},
        key=lambda prefix: (-len(prefix), prefix)))
_REGISTERED_NON_ETHANOL_PATTERN = "|".join(
    re.escape(name).replace(r"\ ", r"\s+") for name in sorted(
        {_norm_key(name, one) for name in _REGISTERED_NON_ETHANOL_NAMES for one in ("i", "l")},
        key=lambda name: (-len(name), name)))
_ALCOHOL_LABEL = r"(?:alcohols?|alkohol|알코올|알콜)"
# Numeric suffixes survive punctuation normalization even when '%' is removed.
_ALCOHOL_END = r"(?=[가-힣\d]|(?!\w))"
# Shared certificate guidance consumes this only after chemical masking.
_KOREAN_ETHANOL = re.compile(r"에탄올(?!아민)|알(?:코올|콜)")
_NON_ETHANOL_ALCOHOLS = re.compile(
    r"(?<![\w.-])(?:" + _REGISTERED_NON_ETHANOL_PATTERN + r")" + _ALCOHOL_END + r"|"
    r"(?<![\w.-])(?:" + _NON_ETHANOL_PREFIX + r")[\s-]*"
    r"(?:\(\s*" + _ALCOHOL_LABEL + r"\s*\)|" + _ALCOHOL_LABEL + _ALCOHOL_END + r")|"
    # Only an entire item can be an inverted INCI name. A preceding comma
    # belongs to a list; a trailing parenthesis must contain only a percentage.
    r"(?:^|(?<=[;\r\n/+(\[]))[^\S\r\n]*" + _ALCOHOL_LABEL + r"\s*,\s*(?:" + _NON_ETHANOL_PREFIX + r")"
    r"(?=[^\S\r\n]*(?:$|[\r\n);/+\]]|\d+(?:\.\d+)?[^\S\r\n]*%|"
    r"\([^\S\r\n]*\d+(?:\.\d+)?[^\S\r\n]*%[^\S\r\n]*\)))|"
    # Existing code's named ethanol derivatives; Korean spellings are retained.
    r"\b(?:phenoxy|butoxy|amino)-?ethanol\b|\b(?:mono|di|tri)?ethanolamine\b|"
    r"(?:페녹시|부톡시|아미노)\s*에탄올|(?:(?:모노|디|트리)\s*)?에탄올아민", re.I)


def _generic_alcohol_alias(alias, item):
    # Disambiguate generic labels only; directly registered chemical names and
    # their identities must retain their own ontology decision.
    return item.ingredient_uid == "ing.ethanol" or (
        item.ingredient_uid == "ing.ethanol_beverage" and alias == "alkohol")


def _without_non_ethanol_alcohols(key):
    """Mask only explicitly named non-ethanol chemicals; unknown modifiers remain."""
    # Every allowed chemical contains one of these labels. Skip the full
    # expression for long numeric metadata without changing any matches.
    if os.environ.get("GLHAC_EDITION") == "preassess":
        folded = key.casefold()
        if not any(label in folded for label in ("alcohol", "alkohol", "ethanol", "알코올", "알콜", "에탄올")):
            return key
    # Keep an item boundary so removing a chemical cannot extend a preceding
    # negation to a separate risk ("no Benzyl Alcohol ethanol").
    return _NON_ETHANOL_ALCOHOLS.sub(";", key)


def _name_keys(name, *, ethanol_aliases=False):
    keys = set()
    folded = _fold_unicode(name)
    # 전체 구간이 한 글자 토큰일 때만 후보를 만든다. ABC 같은 일반 목록은 위험어가 아니다.
    # 줄 경계와 일반 문장 부호는 원본 후보에 남아 부정 문맥이 다른 문장에 번지지 않는다.
    def restore(match):
        word = re.sub(r"[^a-z]", "", match.group())
        return word if len(word) >= 3 and (word in _HIGH1_LATIN or word in _HIGH2_WORDS
                                         or word in _CACHE["by_alias"]) else match.group()
    spelled = _SPELLED_WORD_RE.sub(restore, folded)
    for text in {folded, spelled}:
        # Most inputs have identical spelling/punctuation variants; mask each only once.
        for key in {_norm_key(text, one) for one in ("i", "l")}:
            if ethanol_aliases:
                # Resolve item endings before punctuation removal loses '+' or
                # '%', and before parentheses expose a standalone Alcohol part.
                key = _without_non_ethanol_alcohols(key)
            # 구두점 제거로 L.A.R.D-free가 lardfree가 된 뒤에도 부정을 먼저 해석한다.
            for variant in {key, _punctuation_key(key)}:
                variant = _NONRISK_HOMONYMS.sub(" ", _without_negated_risks(variant))
                variant = _NON_PORK_HAM.sub(lambda m: m[1] + "   ", variant)
                # 괄호 안팎을 개별 후보로 유지해야 '안전 성분(위험 성분)'도 놓치지 않는다.
                for part in [variant, *re.split(r"[()\[\]{}]", variant)]:
                    keys.add(part.strip())
    keys.discard("")
    return keys


def _contains_alias(key, alias, it):
    if alias not in key:
        return False  # 전체 원문 검사에서도 없는 별칭마다 경계 정규식을 돌리지 않는다.
    if alias in ("에탄올", "알코올", "알콜") and it.ingredient_uid == "ing.ethanol":
        # The whitelist is applied to generic aliases by the callers. All other
        # Korean compounds remain risks, regardless of prefix/suffix or digits.
        return True
    # 한국어 위험 어간은 복합어·함량 숫자에 붙어도 놓치지 않는다.
    # 오탐은 _name_keys의 명시적 동음이의어 목록으로만 제외한다.
    if alias in _KOREAN_RISK_STEMS:
        return True
    # 긴 고위험 별칭은 붙여 쓴 합성어(porkfat, lemakbabi)에서도 놓치지 않는다.
    if len(alias) >= 4 and (it.default_status == "haram" or it.severity == "high"):
        for match in re.finditer(re.escape(alias), key):
            if alias.isascii() and alias.isalpha():
                prefix = re.search(r"[a-z]+$", key[:match.start()])
                if prefix and len(prefix.group()) >= 2:
                    suffix = re.match(r"[a-z]*", key[match.end():]).group()
                    word = prefix.group() + alias + suffix
                    known = _CACHE["by_alias"].get(word)
                    # collard 안의 lard처럼, 결합 단어 자체가 halal 별칭인 발생만 제외.
                    # 문장 전체를 면제하지 않으므로 'collard with lard'는 계속 탐지한다.
                    if known is not None and known.default_status == "halal":
                        continue
            return True
        return False
    # Latin 단어 경계: ham∈hamburger, rum∈serum 같은 오탐을 피한다.
    if len(alias) < 4 and not alias.isascii():
        # 짧은 한글 별칭도 원래의 토큰 경계를 유지한다(개∈개선, 물∈식물 오탐 방지).
        return re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", key) is not None
    left = r"(?<![a-z0-9])" if alias[:1].isascii() and alias[:1].isalnum() else ""
    right = r"(?![a-z0-9])" if alias[-1:].isascii() and alias[-1:].isalnum() else ""
    return re.search(left + re.escape(alias) + right, key) is not None


def _match(name, e_number, *, kma_name_only=True):
    cands = []
    kma_name_only = kma_name_only and _kma_name_only_allowed(e_number=e_number)
    # Benzyl Alcohol 같은 공식 목록의 정확한 물질명은 ethanol의 일반 별칭
    # 'alcohol'과 다른 성분이다. 물질 자체의 위험 별칭/E 번호는 계속 우선한다.
    specific_kma_name = _kma_identity_key(name) if kma_name_only else None
    ethanol_keys = _name_keys(name, ethanol_aliases=True)
    def non_ethanol_alias(alias, it):
        # Only disambiguate the generic ethanol aliases. Exact ontology entries,
        # E numbers and additional source/note context retain their precedence.
        if not _generic_alcohol_alias(alias, it):
            return False
        masked = not any(_contains_alias(part, alias, it) for part in ethanol_keys)
        # Chemical disambiguation of the Indonesian generic beverage alias is
        # independent of KMA name-only exemptions. Extra context must still keep
        # the existing ethanol/mushbooh evidence requirement for Benzyl Alcohol.
        if alias == "alkohol" and masked:
            return True
        return (kma_name_only and (it.default_status == "mushbooh" or alias == "alkohol")
                and ((specific_kma_name and specific_kma_name != _kma_key(alias)) or masked))
    # KMA와 동일한 정규화로 원래 사전 이름/별칭을 조회한다. _norm_key의
    # 숫자 치환을 거치지 않는다. 동일 CAS를 공유하는 모든 행의 이름과 CAS를 대조하며,
    # 이름 색인에서 제외된 OCR 문자열도 사전 충돌 조회에서는 빠뜨리지 않는다.
    # 이 연결도 KMA에서 파생된 판단이다. 부가 문맥이 있으면 사전의 안전한
    # 이름으로 우회 연결해 v1 위험을 지워서는 안 된다.
    for row in _kma_related_rows(name) if kma_name_only else ():
        for candidate in (row.get("name_id"), row.get("name_en"), *row["cas"]):
            alias = _kma_key(candidate)
            it = _CACHE.get("by_kma_name", {}).get(alias)
            if it:
                cands.append((*_item_rank(it), 0, -len(alias), it))
    for number in extract_e_numbers(e_number) + extract_e_numbers(_without_negated_risks(_norm_key(name))):
        it = _CACHE["by_e"].get(number)
        if it:
            cands.append((*_item_rank(it), -1, 0, it))
    for key in _name_keys(name):
        if key in _CACHE["by_alias"]:
            it = _CACHE["by_alias"][key]
            if not non_ethanol_alias(key, it):
                cands.append((*_item_rank(it), 0, -len(key), it))
        # 토큰 매칭(어순·복수형 흡수)과 부분 문자열 매칭을 하나의 후보 풀로 합쳐
        # '안전측 우선'으로 고른다. 단계를 나눠 먼저 걸린 쪽을 반환하면,
        # 단일 토큰 별칭(flavor 등)이 경쟁에서 빠져 위험 성분이 할랄로 통과한다.
        # 정렬: (위험도, 토큰매칭 우선, 매칭 강도 큰 순)
        key_tok = _tokens(key)
        if key_tok:
            for tok, alias, it in _CACHE["alias_tok"]:
                if tok <= key_tok and not non_ethanol_alias(alias, it):
                    cands.append((*_item_rank(it), 1, -len(tok), it))
        # 짧은 이름(SAN·PP·LDPE 등 약어)은 부분문자열 매칭에서 제외한다.
        # 'san'이 인도네시아어 별칭 'pisang'(바나나)·'santan'(코코넛밀크) 안에 우연히 들어가
        # 플라스틱 SAN이 바나나로 판정됐다. 짧은 약어는 정확·토큰 매칭으로만 잡아야 한다.
        for alias, it in _CACHE["by_alias"].items():
            if non_ethanol_alias(alias, it):
                continue
            if (len(alias) >= 4 or it.default_status == "haram" or it.ingredient_uid == "ing.ethanol"
                    or alias in _KOREAN_RISK_STEMS) and _contains_alias(key, alias, it):
                cands.append((*_item_rank(it), 2, -len(alias), it))
    if cands:
        return min(cands, key=lambda p: p[:4])[4]
    return None


def screen(material, *, kma_name_only=True):
    kma_name_only = kma_name_only and _kma_name_only_allowed(
        e_number=material.e_number, source=getattr(material, "source", None),
        cert_no=getattr(material, "cert_no", None), note=getattr(material, "note", ""),
        docs=getattr(material, "docs", None), source_known=getattr(material, "source_known", True))
    it = _match(material.name, material.e_number, kma_name_only=kma_name_only)
    if not it:
        return {"result": "UNKNOWN", "status": None, "severity": "medium",
                "matched_uid": None, "carrier_check": None, "sources": [],
                "required_evidence": ["composition_breakdown"], "alternatives": []}

    status = it.default_status
    carrier = getattr(it, "carrier_check", None)
    evidence = list(it.required_evidence or [])
    if carrier == "alcohol" and "alcohol_carrier_check" not in evidence:
        evidence.append("alcohol_carrier_check")

    if status == "haram":
        result = "BLOCK"
    elif status == "halal":
        # halal 추정이라도 캐리어/용매(예: 카로틴의 젤라틴 캐리어)는 점검 필요 (24.13.8)
        result = "NEEDS_EVIDENCE" if (carrier and not material.evidence_provided) else "PASS"
    else:  # mushbooh
        result = "CLEARED" if (material.evidence_provided and material.source_known) else "NEEDS_EVIDENCE"

    severity = it.severity
    if status == "mushbooh" and not material.source_known:
        severity = "high"
    return {"result": result, "status": status, "severity": severity,
            "category": it.category,
            "matched_uid": it.ingredient_uid, "carrier_check": carrier,
            "sources": it.sources or [],
            "required_evidence": evidence, "alternatives": it.alternatives or []}


# 호출 시점에 읽는 것이 의도적이다 — 테스트·스크립트가 재임포트 없이 플래그를 바꿀 수 있게 한다.
def _from_docs_enabled():
    return os.environ.get("GLHAC_EVIDENCE_FROM_DOCS", "").strip().lower() in ("1", "true", "on", "yes")


# 3단 모드다. off 는 기존 동작(판정만 기록), format 은 형식 불량만 차단,
# strict 는 VERIFIED 만 승격. 호출 시점에 읽는 것이 의도적이다.
# 기본값은 strict — 미설정이 off 라 'asdfghjk' 같은 아무 문자열 인증번호로 의심 원재료가
# 할랄(CLEARED)로 올라갔다(감사 K7). off 는 명시적으로 끌 때만이고, 알 수 없는 값(오타)도
# 판정을 완화하지 않도록 strict 로 떨어진다(실패 시 닫힘).
def _cert_verify_mode():
    raw = os.environ.get("GLHAC_CERT_VERIFY", "").strip().lower()
    if raw in ("0", "off", "false", "no"):
        return "off"
    if raw == "format":
        return "format"
    return "strict"


def document_evidence(material, docs, content_check="strict"):
    """제출 문서로 요구 증빙 충족을 계산한다 — 판정이 문서를 실제로 보게 하는 연결부(Phase 1-B).
    요구 증빙을 알 수 없으면 None 을 돌려 호출자가 기존 플래그로 되돌아가게 한다."""
    try:
        from . import evidence_map as em
    except Exception:
        return None
    required = list(screen(material, kma_name_only=not docs).get("required_evidence") or [])
    if not required:
        return None
    try:
        return em.coverage(required, docs or [], content_check=content_check)
    except Exception:
        return None


def apply_screen(material, docs=None):
    """DB에 저장되는 판정 — 조회·보고서가 쓰는 screen_merged와 같은 경로로 계산한다.
    원시 screen()만 쓰면 미등재 성분이 저장값 UNKNOWN / 조회값 NEEDS_EVIDENCE로 갈려
    화면과 DB가 어긋난다(재스크리닝 후 실측에서 확인).
    docs 를 주고 GLHAC_EVIDENCE_FROM_DOCS 가 켜져 있으면 evidence_provided 플래그 대신
    제출 문서로 계산한 충족 결과를 쓴다. 플래그가 꺼져 있거나 요구 증빙을 알 수 없으면 기존 동작 그대로다."""
    stored = bool(getattr(material, "evidence_provided", False))
    cov = None
    derived = None
    if docs is not None and _from_docs_enabled():
        cov = document_evidence(material, docs)
        if cov is not None:
            derived = bool(cov.get("decision_ready"))
    ev = derived if derived is not None else stored
    r = screen_merged(getattr(material, "name", None), getattr(material, "e_number", None),
                      getattr(material, "source", None), getattr(material, "cert_no", None),
                      ev,
                      (getattr(material, "source_known", None)
                       if getattr(material, "source_known", None) is not None else True),
                      getattr(material, "note", "") or "", docs=docs)
    material.screen_result = r["result"]
    material.screen_status = r["status"]
    material.screen_severity = r["severity"]
    material.matched_uid = r["matched_uid"]
    r["evidence_coverage"] = cov
    r["evidence_source"] = "documents" if derived is not None else "flag"
    return r


class _Shim:
    def __init__(self, name, e_number=None, evidence_provided=False, source_known=True):
        self.name = name
        self.e_number = e_number
        self.evidence_provided = evidence_provided
        self.source_known = source_known


def screen_raw(name, e_number=None, evidence_provided=False, source_known=True):
    """이름/E-number 직접 스크리닝 (OCR 파이프라인용)."""
    return screen(_Shim(name, e_number, evidence_provided, source_known))


def scan_text(text):
    """OCR 원문에서 ontology 별칭/E-number를 직접 탐지(결정적, 하이브리드 매칭의 '주').
    다중어 별칭(citric acid)은 substring, 짧은 별칭(향료/물)은 토큰 경계로 매칭.
    반환: [(ingredient_uid, item)]."""
    keys = _name_keys(text)
    ethanol_keys = None
    hits = {}
    for alias, it in _CACHE["by_alias"].items():
        if not any(_contains_alias(key, alias, it) for key in keys):
            continue
        if _generic_alcohol_alias(alias, it):
            if ethanol_keys is None:
                ethanol_keys = _name_keys(text, ethanol_aliases=True)
            if not any(_contains_alias(key, alias, it) for key in ethanol_keys):
                continue
        hits.setdefault(it.ingredient_uid, it)
    for enum in extract_e_numbers(_without_negated_risks(_norm_key(text))):
        it = _CACHE["by_e"].get(enum)
        if it:
            hits.setdefault(it.ingredient_uid, it)
    return list(hits.items())


# ===== v1 상속: KMA1360 면제목록 + 키워드 위험 + source-rule (applyMaterialRules 이식) =====
KMA1360_EXEMPT = {
    "water", "aqua", "air", "salt", "sodium chloride", "calcium carbonate", "sodium carbonate",
    "sodium bicarbonate", "potassium chloride", "calcium sulfate", "magnesium sulfate",
    "sodium sulfate", "sodium hydroxide", "potassium hydroxide", "hydrochloric acid",
    "sulfuric acid", "nitric acid", "phosphoric acid", "citric acid", "acetic acid", "malic acid",
    "tartaric acid", "ascorbic acid", "benzoic acid", "sorbic acid", "silicon dioxide",
    "titanium dioxide", "iron oxide", "carbon black", "kaolin", "talc", "mica", "zinc oxide",
    "magnesium carbonate", "calcium phosphate",
}
_RE_HIGH1 = re.compile(
    r"\b(?:" + "|".join(re.escape(t).replace(r"\ ", r"\s*") for t in _HIGH1_LATIN)
    + r")\b|" + "|".join(re.escape(t) for t in _HIGH1_KOREAN))
_RE_HIGH2 = re.compile("|".join(re.escape(t) for t in _HIGH2_WORDS + _HIGH2_KOREAN))
# Mask only known harmless substrings for HIGH2, retaining plural/compound risks.
# The 301/1360 audit includes phosphate spellings fosfat/posfat and the OCR forms
# "Metaf osfat" / "Bulfate". Never mask a whole token or the original HIGH1 input.
_RE_HIGH2_NONRISK = re.compile(r"sulfat|sulphat|fosfat|posfat|metaf\s+osfat|bulfate|cowberry")
_RE_MED = re.compile(r"enzyme|microbial|fermentation|flavo[u]?r|glycerin|glycerol|emulsifier|mono|diglyceride|e471|ethanol|alcohol|solvent|oleic|stearic|polysorbate|lecithin|colou?r(?!less)|carmine|cochineal|코치닐|카민")


_CAS_NUMBER = re.compile(r"(?<![\w.-])([1-9][0-9]{1,6}-[0-9]{2}-[0-9])(?![\w-]|\.[0-9])")
_EXEMPT_CONTEXT = re.compile(
    r"[%‰]|\b(?:mixture|mixed|contains?|containing|solution|diluted|purity|grade|note|"
    r"unspecified|approx(?:imately)?|concentration|minimum|maximum)\b", re.I)


def _valid_cas(value):
    if not re.fullmatch(r"[1-9][0-9]{1,6}-[0-9]{2}-[0-9]", value):
        return False
    digits = value.replace("-", "")
    return sum(i * int(d) for i, d in enumerate(reversed(digits[:-1]), 1)) % 10 == int(digits[-1])


def _load_kma1360(path=None):
    """범주·원료 조건 설명(a/b)은 보관만 하고 화학물질(c)만 색인한다."""
    return _load_exempt_catalogue(path, "kma1360.json", {"c.1", "c.2"})


def _load_kepkaban301(path=None, aliases_path=None, *, ko_aliases_path=None):
    """화학표(e-g)에 별명을 추가한다. 천연수(d.1)는 수기 별명만 허용한다."""
    return _load_exempt_catalogue(path, "kepkaban301.json", {"e", "f", "g"},
                                  blank_names=True, reject_context=True,
                                  aliases_path=Path(aliases_path) if aliases_path is not None else
                                  Path(__file__).with_name("data") / "kepkaban301_aliases.json",
                                  ko_aliases_path=ko_aliases_path)


def _kepkaban301_colour_name(text):
    # C.I. is an explicit colour-index notation, not an OCR intraword dot.
    # Keep this exception out of the KMA1360 query/loader and other names.
    return re.sub(r"^C\.\s?I\.?\s+(?=\d{5}\b)", "CI ",
                  unicodedata.normalize("NFKC", text or "").strip(), flags=re.I)


_KEPKABAN301_ALIAS_CONTEXT = re.compile(
    r"\b(?:dan|atau|dari|serta|turunan\w*|garam\w*|and|or|derivatives?|salts?|"
    r"esters?\s+of|sejenis|lainnya)\b", re.I)
_KEPKABAN301_POLYMER = re.compile(r"\bpoly|(?:co|cross)?polymer", re.I)


def _kepkaban301_alias_valid(alias, *, manual=False):
    return (bool(alias.strip()) and (manual or (len(alias.strip()) >= 4
            and not re.fullmatch(r"[A-Z]{1,4}", alias.strip())
            and not _KEPKABAN301_ALIAS_CONTEXT.search(alias)))
            and not name_exclusion_reasons(alias) and not _EXEMPT_CONTEXT.search(alias))


@lru_cache(maxsize=1)
def _kepkaban301_ko_ontology_aliases():
    """Always include seed aliases, even when the JSON or DB replaces the seed."""
    from .ontology_seed import ONTOLOGY, _load_ontology
    aliases = []
    for entry in [*ONTOLOGY, *_load_ontology()]:
        item = IngredientOntology(**entry)
        values = [item.canonical_name, item.e_number]
        for lang in ("ko", "en"):
            names = (item.aliases or {}).get(lang, [])
            values.extend(names if isinstance(names, list) else [names])
        aliases.extend((_norm_key(name), item) for name in values if name)
    return tuple(aliases)


# Literal stems are deliberately conservative for alias admission, including
# compounds, negations and homonyms masked by normal screening.
_KEPKABAN301_KO_SOURCE_RISK = re.compile(
    r"돼지|돈피|돈지|돈육|젤라틴|콜라겐|알코올|알콜|에탄올|주정|우지|라드|혈액|혈장|"
    r"동물|육류|스테아|글리세|레닛|카제인|유청|시스테인|케라틴|카민|코치닐|셸락|"
    r"스쿠알|펩톤|효소|와인|맥주|술|(?:디)?스테어산")

_KEPKABAN301_SCREENING_INDEXES = ContextVar("kepkaban301_screening_indexes", default=None)


@lru_cache(maxsize=1)
def _kepkaban301_without_ko_indexes():
    return _load_kepkaban301(ko_aliases_path=False)


def _kepkaban301_screening_indexes():
    indexes = _KEPKABAN301_SCREENING_INDEXES.get()
    return indexes if indexes is not None else (_KEPKABAN301_NAMES, _KEPKABAN301_CAS)


def _kepkaban301_ko_alias_risk(alias):
    """Admit only unknown, low-risk names without the Korean alias index."""
    key = _norm_key(alias)
    if _KEPKABAN301_KO_SOURCE_RISK.search(key):
        return "source-dependent Korean name"
    # No status/severity or word-length exceptions: even halal/low matches
    # belong to the ontology, and short aliases must block compound names.
    for known, item in (*_kepkaban301_ko_ontology_aliases(), *_CACHE["by_alias"].items()):
        if known and known in key:
            return f"ontology match: {item.ingredient_uid}"
    risk = analyze_text_risk(alias, kma_name_only=False)
    if risk != "low":
        return f"text risk: {risk}"
    # A context-local override avoids recursion and never temporarily clears
    # the indexes used by other requests. Keep original/manual aliases and CAS.
    token = _KEPKABAN301_SCREENING_INDEXES.set(_kepkaban301_without_ko_indexes())
    try:
        result = screen_merged(alias)
    finally:
        _KEPKABAN301_SCREENING_INDEXES.reset(token)
    if (result.get("decision_by") != "unmatched_default"
            or result.get("matched_uid") or result.get("v1_risk") != "low"):
        return (f"screening decision: {result.get('decision_by')}; "
                f"matched_uid: {result.get('matched_uid')}; v1_risk: {result.get('v1_risk')}")
    return None


def _kepkaban301_derived_aliases(row):
    """Yield whole synonym candidates and their derivation rules; never guess a CAS."""
    single_cas = len({cas for cas in row["cas"] if _valid_cas(cas)}) == 1
    for field in ("name_id", "name_en"):
        if row.get("name_index", {}).get(field, {}).get("indexable", True) is not True:
            continue
        original = unicodedata.normalize("NFKC", row.get(field) or "").strip()
        parts = [(original, frozenset())]
        if single_cas:
            pieces = re.split(r"\s+/\s+", original)
            if len(pieces) > 1:
                # A lone CAS does not make polymer and small-molecule pieces synonyms.
                polymer = bool(_KEPKABAN301_POLYMER.search(pieces[0]))
                parts.extend((piece.strip(), frozenset({"slash"})) for piece in pieces
                             if bool(_KEPKABAN301_POLYMER.search(piece)) == polymer)
        for alias, rules in parts:
            for pattern, rule in (
                (r"^E\s?\d{3}[a-z]?\s+", "e_number"),
                (r"\s*\((?:C\.?\s?I\.?|CI)\s*[\d ,;]+\)\s*$", "colour_number"),
                (r"\s*\((?=[A-Za-z0-9 ]{1,9}\))(?:(?:[A-Z][a-z]?)[0-9]*\s*)+\)\s*\d?\s*$",
                 "formula"),
                # Only detached, single-word parentheses: keep chemical
                # substituents such as Poly(...) and (Methylthio)Methyl intact.
                (r"\s+\([A-Za-z]+\)\s*$", "parenthetical"),
            ):
                cleaned = re.sub(pattern, "", alias).strip()
                if cleaned != alias:
                    alias, rules = cleaned, rules | {rule}
            if rules and _kepkaban301_alias_valid(alias):
                yield alias, rules


def _index_kepkaban301_aliases(names, rows, aliases_path, ko_aliases_path=None):
    candidates = {}

    def add(alias, row):
        candidates.setdefault(_kma_key(alias), {})[(row["section"], row["no"])] = row

    aliases_available = True
    try:
        table = json.loads(aliases_path.read_text(encoding="utf-8"))
        if isinstance(table, list):
            manual, deny = table, []
        elif isinstance(table, dict):
            manual, deny = table.get("aliases", []), table.get("deny", [])
        else:
            raise ValueError("Expected an alias list or an aliases/deny object")
        if not isinstance(manual, list) or not isinstance(deny, list):
            raise ValueError("Expected alias and deny lists")
    except (OSError, ValueError):
        logging.getLogger(__name__).warning("Kepkaban301 aliases unavailable or invalid; keeping original indexes")
        manual, deny = [], []
        aliases_available = False
    denied = set()
    for entry in deny:
        if (not isinstance(entry, dict) or not isinstance(entry.get("alias"), str)
                or not isinstance(entry.get("section"), str) or type(entry.get("no")) is not int
                or not isinstance(entry.get("note"), str)):
            logging.getLogger(__name__).warning("Ignoring malformed Kepkaban301 deny: %r", entry)
            continue
        identity = (entry["section"], entry["no"])
        if identity not in rows:
            logging.getLogger(__name__).warning(
                "Ignoring Kepkaban301 deny %r: missing or excluded row %s No.%s", entry["alias"], *identity)
            continue
        denied.add((*identity, _kma_key(_kepkaban301_colour_name(entry["alias"]))))
    for row in rows.values():
        if row["section"] in {"e", "f", "g"}:
            for alias, rules in _kepkaban301_derived_aliases(row):
                if "slash" in rules and (row["section"], row["no"], _kma_key(alias)) in denied:
                    continue
                add(alias, row)
    for entry in manual:
        if (not isinstance(entry, dict) or not isinstance(entry.get("alias"), str)
                or not isinstance(entry.get("section"), str) or type(entry.get("no")) is not int
                or not isinstance(entry.get("note"), str)):
            logging.getLogger(__name__).warning("Ignoring malformed Kepkaban301 alias: %r", entry)
            continue
        identity = (entry["section"], entry["no"])
        row = rows.get(identity)
        if row is None:
            logging.getLogger(__name__).warning(
                "Ignoring Kepkaban301 alias %r: missing or excluded row %s No.%s", entry["alias"], *identity)
            continue
        alias = _kepkaban301_colour_name(entry["alias"])
        if _kepkaban301_alias_valid(alias, manual=True):
            # The reviewed table explicitly maps colour numbers to f.3500's
            # multi-CAS group as well as existing individual colour rows.
            # Preserve both; name+CAS queries still intersect by row identity.
            matches = names.setdefault(_kma_key(alias), [])
            if not any((r["section"], r["no"]) == identity for r in matches):
                matches.append(row)
    for key, matches in candidates.items():
        originals = names.get(key, [])
        # Missing/invalid CAS cannot establish identity across distinct rows.
        identities = {frozenset(cas for cas in row["cas"] if _valid_cas(cas))
                      or (row["section"], row["no"])
                      for row in [*originals, *matches.values()]}
        if len(identities) > 1:
            # Reject the alias contribution as a whole; original names retain
            # exactly their previous row associations, regardless of row order.
            continue
        original_ids = {(row["section"], row["no"]) for row in originals}
        names.setdefault(key, []).extend(row for identity, row in matches.items()
                                        if identity not in original_ids)

    # Validate Korean evidence against the completed original/manual index, not
    # other Korean additions. False lets the file-only builder use that index.
    if ko_aliases_path is False or not aliases_available:
        return
    ko_path = (Path(ko_aliases_path) if ko_aliases_path is not None else
               aliases_path.with_name("kepkaban301_aliases_ko.json"))
    try:
        korean = json.loads(ko_path.read_text(encoding="utf-8"))
        if not isinstance(korean, list):
            raise ValueError("Expected a Korean alias list")
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        logging.getLogger(__name__).warning("Kepkaban301 Korean aliases unavailable or invalid; keeping original indexes")
        return
    ko_candidates = {}
    for entry in korean:
        if (not isinstance(entry, dict)
                or any(not isinstance(entry.get(field), str) or not entry[field].strip()
                       for field in ("alias", "section", "source"))
                or not any(field in entry for field in ("en", "id"))
                or any(not isinstance(entry[field], str) or not entry[field].strip()
                       for field in ("en", "id") if field in entry)
                or type(entry.get("no")) is not int):
            logging.getLogger(__name__).warning("Ignoring malformed Kepkaban301 Korean alias: %r", entry)
            continue
        identity = (entry["section"], entry["no"])
        row = rows.get(identity)
        alias = _kepkaban301_colour_name(entry["alias"])
        key = _kma_key(alias)
        evidence_keys = [_kma_key(_kepkaban301_colour_name(entry[field]))
                         for field in ("en", "id") if field in entry]
        if (row is None or row["section"] not in {"e", "f", "g"}
                or len(row["cas"]) > 1 or not re.search(r"[가-힣]", alias)
                or not _kepkaban301_alias_valid(alias, manual=True)
                or any((*identity, candidate) in denied for candidate in [key, *evidence_keys])):
            continue
        risk = _kepkaban301_ko_alias_risk(alias)
        if risk:
            logging.getLogger(__name__).warning(
                "Ignoring risky Kepkaban301 Korean alias %r: %s", alias, risk)
            continue
        cas = None
        if "cas" in entry:
            cas = entry["cas"]
            if not isinstance(cas, str) or not _valid_cas(cas) or cas not in row["cas"]:
                continue
        # The optional id field anchors a reviewed translation to the original
        # Indonesian name when the source has no English name (e.31 Batu kapur).
        if "id" in entry and _kma_key(entry["id"]) != _kma_key(row["name_id"]):
            continue
        if any({(r["section"], r["no"]) for r in names.get(evidence_key, [])
                if cas is None or cas in r["cas"]} != {identity} for evidence_key in evidence_keys):
            continue
        ko_candidates.setdefault(key, {})[identity] = row
    for key, matches in ko_candidates.items():
        original_ids = {(r["section"], r["no"]) for r in names.get(key, [])}
        # Even equal CAS sets cannot collapse two source rows for a Korean name.
        if len(original_ids | matches.keys()) == 1 and not original_ids:
            names[key] = list(matches.values())


def _load_exempt_catalogue(path, filename, sections, *, blank_names=False, reject_context=False,
                           aliases_path=None, ko_aliases_path=None):
    names, cas_numbers = {}, {}
    alias_rows = {}
    try:
        rows = json.loads((Path(path) if path else Path(__file__).with_name("data") / filename)
                          .read_text(encoding="utf-8"))
        seen = set()
        for row in rows:
            if (not isinstance(row["cas"], list) or not isinstance(row["name_id"], str)
                    or (not blank_names and not row["name_id"].strip()) or (row.get("name_en") is not None
                    and not isinstance(row["name_en"], str))):
                raise ValueError("Malformed exempt ingredient")
            manual_water = aliases_path is not None and (row["section"], row["no"]) == ("d", 1)
            if ((row["section"] not in sections and not manual_water) or not isinstance(row["no"], int)
                    or row["no"] <= 0 or not isinstance(row["page"], int)):
                continue
            identity = (row["section"], row["no"])
            if identity in seen:
                raise ValueError("Duplicate exempt ingredient identity")
            seen.add(identity)
            row_names = [row.get(field) or "" for field in ("name_id", "name_en")]
            if (not any(name.strip() for name in row_names)
                    or (reject_context and any(
                        _EXEMPT_CONTEXT.search(name) or "merged_chemical_names" in name_exclusion_reasons(name)
                        for name in row_names))):
                # The 301 list rejects the entire ambiguous row, including CAS.
                # KMA1360 retains its historical CAS index; name guards still apply.
                continue
            if aliases_path is not None:
                alias_rows[identity] = row
            if manual_water:
                continue
            for field in ("name_id", "name_en"):
                metadata = row.get("name_index", {}).get(field, {})
                if (row.get(field) and not name_exclusion_reasons(row[field])
                        and metadata.get("indexable", True) is True):
                    names.setdefault(_kma_key(row[field]), []).append(row)
            for cas in row["cas"]:
                if _valid_cas(cas):
                    cas_numbers.setdefault(cas, []).append(row)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        logging.getLogger(__name__).warning("%s catalogue unavailable or invalid; keeping candidates pending", filename)
        return {}, {}
    if aliases_path is not None:
        _index_kepkaban301_aliases(names, alias_rows, aliases_path, ko_aliases_path)
    return names, cas_numbers


_KMA1360_NAMES, _KMA1360_CAS = _load_kma1360()
KEPKABAN301_EFFECTIVE = date(2026, 8, 31)


def _exempt_list_date(today=None):
    if today is not None:
        return today
    override = os.environ.get("GLHAC_EXEMPT_LIST_DATE")
    if override is None:
        return date.today()
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", override):
        raise ValueError("GLHAC_EXEMPT_LIST_DATE must be YYYY-MM-DD")
    return date.fromisoformat(override)


def _kma_query(text):
    """전체 입력을 하나의 이름과 선택적 CAS 하나로만 해석한다."""
    text = unicodedata.normalize("NFKC", text or "")
    if name_exclusion_reasons(text):
        return None
    numbers = _CAS_NUMBER.findall(text)
    if not numbers:
        return _kma_key(text), None
    # 같은 CAS를 반복한 경우도 단일 물질이라는 추측으로 합치지 않는다.
    if len(numbers) != 1 or not _valid_cas(numbers[0]):
        return None
    # CAS 표지는 번호 바로 앞에서만 제거한다. 다른 성분/설명은 남겨서 거절한다.
    identity = re.sub(r"\bCAS(?:\s+(?:No\.?|Number|RN))?\s*[:#]?\s*(?="
                      + re.escape(numbers[0]) + r")", "", text, flags=re.I)
    identity = _CAS_NUMBER.sub("", identity)
    return _kma_key(identity), numbers[0]


def _match_kma1360(text):
    """이름과 CAS가 있으면 같은 행에 속해야 한다. 혼합물/주석은 매칭하지 않는다."""
    return _match_exempt_catalogue(text, _KMA1360_NAMES, _KMA1360_CAS)


def _match_kepkaban301(text):
    if _EXEMPT_CONTEXT.search(unicodedata.normalize("NFKC", text or "")):
        return []
    names, cas_numbers = _kepkaban301_screening_indexes()
    return _match_exempt_catalogue(_kepkaban301_colour_name(text), names, cas_numbers)


def _match_exempt_catalogue(text, names, cas_numbers):
    query = _kma_query(text)
    if query is None:
        return []
    key, cas = query
    if cas:
        matches = cas_numbers.get(cas, [])
        if key:
            named = {(row["section"], row["no"]) for row in names.get(key, [])}
            matches = [row for row in matches if (row["section"], row["no"]) in named]
    else:
        matches = names.get(key, [])
    return list({(row["section"], row["no"]): row for row in matches}.values())


def exempt_matches(text, today=None):
    """날짜별 공식 면제 후보. 301을 먼저 반환하며 원본 색인은 변경하지 않는다.

    today/GLHAC_EXEMPT_LIST_DATE는 기준일 자체가 아닌 조회 날짜를 대체한다.
    목록 일치만 반환한다. 위험·사전·입력 문맥의 우선순위는 호출부에서 적용한다.
    """
    current = _exempt_list_date(today)
    matches = [dict(row, source=row.get("source", "Kepkaban 301/2026"))
               for row in _match_kepkaban301(text)]
    if current < KEPKABAN301_EFFECTIVE:
        matches.extend(dict(row, source="KMA 1360/2021") for row in _match_kma1360(text))
    return matches


def _kma_identity_key(text):
    """일반 alcohol 키워드와 구분할 수 있는 검증된 물질 전체 이름만 반환."""
    query = _kma_query(text)
    return query[0] if query and query[0] and (
        _match_kepkaban301(text) or _match_kma1360(text)) else None


def _kma_related_rows(text):
    """사전 충돌 조회용: 매칭 행과 CAS 하나 이상을 직접 공유하는 모든 행.

    여러 CAS가 있는 행을 통해 관계를 재귀적으로 확장하지 않는다. 이 확장은
    사전 조회에만 쓰며, 원래 입력의 이름/CAS 일치 조건을 완화하지 않는다.
    """
    # 폐지 목록의 물질 식별 정보도 사전 조회에는 유지한다. 면제 여부는
    # exempt_matches에서만 날짜에 따라 결정한다.
    matched = [dict(row, source=source) for source, matches in (
        ("Kepkaban 301/2026", _match_kepkaban301(text)),
        ("KMA 1360/2021", _match_kma1360(text))) for row in matches]
    related = {(row["source"], row["section"], row["no"]): row for row in matched}
    for row in matched:
        for cas in row["cas"]:
            # 이전 목록도 사전의 위험 별칭을 찾는 용도로만 유지한다. 이 경로는
            # 면제를 부여하지 않으므로 전환 후에도 위험 사전 연결을 잃지 않는다.
            for source, index in (("Kepkaban 301/2026", _kepkaban301_screening_indexes()[1]),
                                  ("KMA 1360/2021", _KMA1360_CAS)):
                for other in index.get(cas, ()):
                    related.setdefault((source, other["section"], other["no"]), other)
    return list(related.values())


def analyze_text_risk(text, *, kma_name_only=True, mask_non_ethanol=False):
    """v1 analyzeMaterialTextRisk 이식 — 키워드 기반 high/medium/low."""
    keys = _name_keys(text, ethanol_aliases=mask_non_ethanol)
    if any(_RE_HIGH1.search(t) or _RE_HIGH2.search(_RE_HIGH2_NONRISK.sub(" ", t))
           for t in keys):
        return "high"
    # Benzyl Alcohol 등의 정확한 물질명에 들어간 alcohol은 ethanol의 별칭이
    # 아니다. 부가 텍스트가 있거나 이름/CAS가 불일치하면 이 구분을 적용하지 않는다.
    # A catalogue alias for the generic risk word itself cannot disambiguate it.
    specific_name = _kma_identity_key(text) if kma_name_only else None
    if any(match.group() not in {"alcohol", "ethanol"} or not specific_name or specific_name == match.group()
           for key in keys for match in _RE_MED.finditer(key)):
        return "medium"
    return "low"


def is_kma1360(text):
    """호환용 이름. 전환 날짜를 적용하며 기존 면제어도 전체 이름만 허용한다."""
    return bool(exempt_matches(text)) or _legacy_exempt_term(text)


def _legacy_exempt_term(text):
    """기존 하드코딩 별칭이 전환 후 폐지 목록을 다시 면제하지 않도록 한다."""
    return (not name_exclusion_reasons(text)
            and _kma_key(text) in {_kma_key(term) for term in KMA1360_EXEMPT}
            and (_exempt_list_date() < KEPKABAN301_EFFECTIVE or bool(_match_kepkaban301(text))))


def v1_rule(name, source, cert_no, note="", *, kma_name_only=True):
    """v1 applyMaterialRules 이식 → (cert, risk)."""
    kma_name_only = kma_name_only and _kma_name_only_allowed(source=source, cert_no=cert_no, note=note)
    blob = " ".join([name or "", note or ""]).strip()
    if source in ("plant", "mineral"):
        return ("exempt", "low")
    if source == "animal":
        return ("certified", "low") if cert_no else ("unknown", "high")
    if source in ("synthetic", "chemical"):
        # 새 공식 목록에 의한 승격은 screen_merged의 unmatched_default에서만 한다.
        if _legacy_exempt_term(blob):
            return ("exempt", "low")
        r = analyze_text_risk(blob, kma_name_only=kma_name_only)
        return ("unknown", "high" if r == "high" else "medium")
    r = analyze_text_risk(blob, kma_name_only=kma_name_only)
    return (("certified" if (cert_no and r == "low") else "unknown"), r)


def screen_merged(name, e_number=None, source=None, cert_no=None,
                  evidence_provided=False, source_known=True, note="", docs=None):
    """병합 스크리닝: ontology와 위험 키워드 중 더 엄격한 결과를 선택한다.
    docs 를 주면 인증번호를 제출된 할랄 인증서 문서와 대조한다(REQ-CERT-001)."""
    kma_name_only = _kma_name_only_allowed(e_number=e_number, source=source, cert_no=cert_no,
                                          note=note, docs=docs, source_known=source_known)
    onto = screen(_Shim(name, e_number, evidence_provided, source_known), kma_name_only=kma_name_only)
    cert, v1risk = v1_rule(name, source, cert_no, note, kma_name_only=kma_name_only)
    blob = " ".join([name or "", note or ""])
    kma = exempt_matches(name) if kma_name_only else []
    if onto.get("matched_uid"):
        out = dict(onto)
        out["decision_by"] = "ontology"
    else:
        if v1risk == "high":
            res, sev, st = "NEEDS_EVIDENCE", "high", "mushbooh"
        elif v1risk == "medium":
            res, sev, st = "NEEDS_EVIDENCE", "medium", "mushbooh"
        else:
            # 온톨로지에 없는 성분을 할랄로 통과시키지 않는다. 모르는 것은 '모른다'로 둬야 한다.
            # (화장품 원료 실측: 프로폴리스·유산균발효물·알란토인·정체불명 코드명이 전부 PASS로
            #  빠져나갔다. 벌·발효배지·요산 유래 가능성이 있어 최소 확인 대상이다.)
            # 면제 목록(물·소금 등 KMA1360_EXEMPT)은 아래에서 따로 PASS로 돌린다.
            res, sev, st = "NEEDS_EVIDENCE", "low", "mushbooh"
        if cert == "exempt":
            res, st, sev = "PASS", "halal", "low"
        out = {"result": res, "status": st, "severity": sev, "matched_uid": None,
               "carrier_check": None, "sources": [source] if source else [],
               "required_evidence": [] if res == "PASS" else ["source_declaration"],
               "alternatives": [],
               "decision_by": "v1_rule" if v1risk in ("high", "medium") or cert == "exempt"
               else "unmatched_default"}
    # 이름/주석의 명백한 금지 성분은 안전한 E 번호·유래·일반 성분 매칭으로 덮지 못한다.
    if any(_RE_HIGH1.search(key) for key in _name_keys(blob)):
        v1risk = "high"
        out.update(result="BLOCK", status="haram", severity="high",
                   required_evidence=["reformulation"], decision_by="v1_high")
    elif analyze_text_risk(blob, kma_name_only=kma_name_only) == "high":
        v1risk = "high"
        out["severity"] = "high"
        if out["status"] == "halal":
            out.update(result="NEEDS_EVIDENCE", status="mushbooh", decision_by="v1_high")
            out["required_evidence"] = list(dict.fromkeys(
                out["required_evidence"] + ["source_declaration"]))
    # 이름 단독이라는 확실한 입력에만 적용한다. 부가 텍스트의 의미가 불분명해도
    # 추정으로 지우지 않는다. 사전·v1 판정과 기존 위험도는 절대로 덮어쓰지 않는다.
    if (kma and kma_name_only
            and out["decision_by"] == "unmatched_default" and v1risk == "low"):
        decision = "kepkaban301" if kma[0]["source"] != "KMA 1360/2021" else "kma1360"
        out.update(result="PASS", status="halal", required_evidence=[], decision_by=decision,
                   sources=[f"{row['source']} Lampiran {row['section']} No.{row['no']}" for row in kma])
        cert = "exempt"
    # 할랄 인증서 번호가 적혀 있으면 의심(mushbooh)을 할랄로 올린다.
    # 위험도(severity)는 건드리지 않는다 — 무엇을 근거로 올렸는지, 원래 얼마나 위험한
    # 성분인지는 그대로 남아야 오디터가 인증서 진위를 대조할 수 있다.
    # cert_promoted 플래그로 '증빙으로 해소된 것'과 '번호만 적힌 것'을 구분한다.
    # 번호가 적혀 있다는 사실만으로 올리지 않는다(REQ-CERT-001). 플래그가 꺼져 있으면 기존
    # 동작을 유지하되 판정은 기록해 영향 규모를 먼저 잴 수 있게 한다. severity 는 어느 경우에도
    # 건드리지 않는다 — 무엇을 근거로 올렸는지와 원래 얼마나 위험한 성분인지는 남아야
    # 오디터가 인증서 진위를 대조할 수 있다.
    out["cert_promoted"] = False
    out["cert_verification"] = None
    if cert_no and str(cert_no).strip() and out.get("status") == "mushbooh":
        from . import cert_verify as _cv
        cv = _cv.verify(cert_no, docs)
        out["cert_verification"] = {"verdict": cv["verdict"], "issuer": cv["issuer"],
                                    "reason": cv["reason"], "expiry": cv["expiry"]}
        mode = _cert_verify_mode()
        verified = _cv.promotes(cv)
        out["cert_verification"]["mode"] = mode
        # 주류/알코올은 용도·유래·잔류량 확인 대상이다. 번호 검증만으로 해소하지 않는다.
        if _cv.may_promote(cv, mode) and out.get("category") != "alcohol":
            out["status"] = "halal"
            out["result"] = "CLEARED"
            out["cert_promoted"] = True
            out["decision_by"] = "cert_no_verified" if verified else "cert_no"
    out["v1_risk"] = v1risk
    out["v1_cert"] = cert
    out["source"] = source
    if kma_name_only and not kma:
        retired = _match_kma1360(name)
        if retired:
            out["kma1360_only"] = True
            out["sources"] = out["sources"] + [
                f"KMA 1360/2021 Lampiran {row['section']} No.{row['no']} (Kepkaban 301/2026 미수록)"
                for row in retired]
    return out


# Alias admission calls screen_merged, so initialize after its definition.
_KEPKABAN301_NAMES, _KEPKABAN301_CAS = _load_kepkaban301()

_CONTEXT_PHRASES = (
    (re.compile(r"개\s*업\s*(?:[연년]\s*월\s*)?일"), "business_registration_label"),
    (re.compile(r"\broll\s+stock\b", re.I), "packaging_roll_stock"),
    (re.compile(r"\bProbability\b", re.I), "probability_label"),
)


def screen_text(text):
    """v1 AI 성분 스캐너(텍스트 붙여넣기) 상속 + ontology 매칭."""
    source_text = text = text or ""
    exclusions = []
    for pattern, reason in _CONTEXT_PHRASES:
        def mask(match):
            start = text.rfind("\n", 0, match.start()) + 1
            end = text.find("\n", match.end())
            evidence = source_text[start:end if end >= 0 else len(text)].strip()
            for _, item in scan_text(match[0]):
                if item.default_status in ("haram", "mushbooh") or item.severity == "high":
                    exclusions.append({"uid": item.ingredient_uid, "name": item.canonical_name,
                        "reason": reason, "evidence": evidence, "disposition": "context_excluded"})
            return _mask_with_boundary(match)
        text = pattern.sub(mask, text)
    # Preserve raw '1' until both i/l variants are built, then disambiguate
    # chemicals in each variant. Material/KMA decisions keep their own context.
    risk = analyze_text_risk(text, mask_non_ethanol=True)
    hits = [{"name": it.canonical_name, "status": it.default_status, "severity": it.severity,
             "uid": it.ingredient_uid} for _, it in scan_text(text)]
    haram = [h for h in hits if h["status"] == "haram"]
    return {"keyword_risk": risk, "ontology_hits": hits, "haram_hits": haram,
            "context_exclusions": exclusions,
            **({"negated_hits": negated_declarations(text)} if os.environ.get("GLHAC_EDITION") == "preassess" else {}),
            "verdict": "high" if (haram or risk == "high") else risk}

# ===================== 성분 설명 (판정 근거 + 해설) =====================
# 코드값 → 화면 표기. 표를 코드에 세 벌 두지 않고 도메인 사전 한 곳에서 꺼낸다.
#
# 왜 옮겼나(실측): 같은 개념의 번역이 _CAT_KO/_CAT_EN/_CAT_ID 처럼 세 표에 흩어져 있어
# 한쪽만 고쳐졌다. 유래(_SOURCE)는 한국어만 7개가 비어 화면에 'dairy'·'unknown' 같은
# 코드값이 그대로 나왔고, 판정 상태는 사전과 코드가 서로 다른 값을 갖고 있었다.
# 사전에는 세 언어가 한 항목에 붙어 있어 한 언어만 빠지면 눈에 띈다.
from . import domain_dict as _dd   # noqa: E402

_CAT_KO = _dd.code_labels("MATERIAL_CAT", "screen_category", "ko")
_CAT_EN = _dd.code_labels("MATERIAL_CAT", "screen_category", "en")
_CAT_ID = _dd.code_labels("MATERIAL_CAT", "screen_category", "id")
_STATUS_KO = _dd.code_labels("STATUS", "screen_status", "ko")
_STATUS_EN = _dd.code_labels("STATUS", "screen_status", "en")
_STATUS_ID = _dd.code_labels("STATUS", "screen_status", "id")
_SOURCE_KO = _dd.code_labels("SOURCE", "screen_source", "ko")
_SOURCE_EN = _dd.code_labels("SOURCE", "screen_source", "en")
_SOURCE_ID = _dd.code_labels("SOURCE", "screen_source", "id")
_EVID_KO = _dd.code_labels("EVIDENCE", "evidence_code", "ko")
_EVID_EN = _dd.code_labels("EVIDENCE", "evidence_code", "en")
_EVID_ID = _dd.code_labels("EVIDENCE", "evidence_code", "id")
# 대체재는 키가 한국어 문구다(코드값이 아니다) — 문구→표기 표로 꺼낸다.
_ALT_EN = _dd.axis_text_map("ALTERNATIVE", "en")
_ALT_ID = _dd.axis_text_map("ALTERNATIVE", "id")

# --- 다국어 서술 ---------------------------------------------------------
# 판정 근거는 366항목마다 쓰인 글이 아니라 템플릿 문장 + 아래 조회표로 조립된다.
# 따라서 항목별 번역문이 아니라 이 표와 문장만 언어별로 갖추면 된다.
# 미등록 키는 원문(영문 코드 또는 한국어)을 그대로 내보낸다 — 빈칸이 생기지 않게.
# 필요 증빙 코드 — 심사자가 실제로 요구하는 서류명이라 언어별 표기가 필요하다.
# 대체재 — 한국어로 적힌 값만 옮긴다(영문·화학명은 그대로 두는 것이 정확하다).
# 템플릿 문장 — 한국어 원문을 키로 쓴다(프런트 T()·보고서 라벨과 같은 방식).
# 판정 설명 문장 — 한국어 문장이 키다. 사전 LABEL 축에서 꺼낸다.
_EXPLAIN_L10N = {lg: _dd.axis_text_map("LABEL", lg) for lg in ("en", "id")}

_L10N_TABLES = {
    "en": (_CAT_EN, _STATUS_EN, _SOURCE_EN, _EVID_EN, _ALT_EN),
    "id": (_CAT_ID, _STATUS_ID, _SOURCE_ID, _EVID_ID, _ALT_ID),
}


# 한국어 증빙 표기 — 영어·인니어는 있는데 한국어만 비어 있어서 화면에 코드가 그대로
# 노출됐다('halal_slaughter_cert'). 오디터가 읽을 말로 적는다.
def _explain_l10n(lang):
    """(문장번역기, 카테고리, 상태, 유래, 증빙, 대체재) — 미지원 언어는 한국어 표를 돌려준다."""
    lang = (lang or "ko").lower()
    tabs = _L10N_TABLES.get(lang)
    if not tabs:
        return (lambda s: s), _CAT_KO, _STATUS_KO, _SOURCE_KO, _EVID_KO, {}
    sent = _EXPLAIN_L10N.get(lang, {})
    return ((lambda s: sent.get(s, s)),) + tabs


def term_tables(lang):
    """(증빙코드표, 대체재표) — 보고서가 목록 값을 현지화할 때 쓴다.
    explain()의 반환 dict는 원본 코드를 유지한다(프런트 로직이 코드로 분기하므로 계약 불변)."""
    _S, _C, _T, _R, evid, alt = _explain_l10n(lang)
    return evid, alt


def explain(name, e_number=None, source=None, cert_no=None, note="", lang="ko"):
    """성분 분석 결과에 대한 설명 — 판정 근거(온톨로지) + 대체재·증빙.

    lang=ko|en|id. 서술은 항목별 원고가 아니라 템플릿 문장 + 조회표로 조립되므로,
    언어를 바꿔도 판정 자체는 동일한 온톨로지 값에서 나온다(번역이 판정을 바꾸지 않는다)."""
    sc = screen_merged(name, e_number, source, cert_no, False, True, note or "")
    it = _match(name, e_number, kma_name_only=_kma_name_only_allowed(
        e_number=e_number, source=source, cert_no=cert_no, note=note))
    verdict = sc["result"]
    S, CAT, STAT, SRC, EVID, ALT = _explain_l10n(lang)
    lines = []
    if sc.get("decision_by") in {"kma1360", "kepkaban301"}:
        lines.extend(sc["sources"])
    elif it:
        cat = CAT.get(it.category, it.category)
        st = STAT.get(it.default_status, it.default_status)
        srcs = ", ".join(SRC.get(s, s) for s in (it.sources or [])) or S("미상")
        lines.append(S("‘%s’은(는) %s 계열 성분이며, 기본 할랄 상태는 %s입니다. (주요 유래: %s)")
                     % (it.canonical_name, cat, st, srcs))
        if it.najis_risk:
            lines.append(S("• 부정물(najis) 위험 성분 — 설비·공정의 할랄 전용/세척(사무 khusus) 이슈가 동반됩니다."))
        if it.carrier_check:
            lines.append(S("• 캐리어/용매 점검 대상(%s) — 향료·색소 등의 용매로 알코올/젤라틴이 쓰였는지 확인 필요.")
                         % it.carrier_check)
        if verdict == "BLOCK":
            lines.append(S("→ 판정: 금지(haram). 사용 시 인증 불가 — 대체재로 재설계가 필요합니다."))
        elif verdict == "NEEDS_EVIDENCE":
            lines.append(S("→ 판정: 증빙 필요 — 유래(동물/식물)에 따라 할랄 여부가 갈립니다. 아래 증빙 제출 시 CLEARED로 전환됩니다."))
        else:
            lines.append(S("→ 판정: 할랄 허용(추가 증빙 불요 또는 확보됨)."))
        if it.required_evidence:
            lines.append(S("• 필요 증빙: ") + ", ".join(EVID.get(x, x) for x in it.required_evidence))
        if it.alternatives:
            lines.append(S("• 할랄 대체재: ") + ", ".join(ALT.get(x, x) for x in it.alternatives))
    else:
        lines.append(S("‘%s’은(는) 온톨로지 정식 등재 성분이 아니며, v1 규칙/키워드 기반으로 ‘%s’ 판정되었습니다.")
                     % (name, verdict))
        if sc.get("decision_by") == "unmatched_default":
            lines.append(S("• 미등재 성분은 할랄로 간주하지 않습니다 — 유래·조성 확인 후 판정합니다."))
        if sc.get("v1_risk"):
            lines.append(S("• v1 위험도: ") + str(sc["v1_risk"]))
    if sc.get("kma1360_only"):
        lines.extend(reference for reference in sc["sources"] if reference.endswith("(Kepkaban 301/2026 미수록)"))
    return {"name": name, "verdict": verdict, "severity": sc.get("severity"),
            "matched_uid": sc.get("matched_uid"),
            "category": it.category if it else None,
            "status": sc["status"] if sc.get("decision_by") in {"kma1360", "kepkaban301"} or sc.get("kma1360_only") else it.default_status if it else None,
            "sources": sc["sources"] if sc.get("decision_by") in {"kma1360", "kepkaban301"} or sc.get("kma1360_only") else (it.sources if it else []) or [],
            **({"kma1360_only": True} if sc.get("kma1360_only") else {}),
            "najis": bool(it and it.najis_risk),
            "required_evidence": (it.required_evidence if it else []) or [],
            "alternatives": (it.alternatives if it else []) or [],
            "explanation": "\n".join(lines)}


# ── 오디터 심사 참고 의견 ────────────────────────────────────────────────
# 오디터는 '걸린 목록'만으로는 판단할 수 없다. 왜 걸렸는지, 어떤 조건이면 예외로 볼 수
# 있는지, 이 건이 그 조건에 해당하는지를 함께 봐야 서명할 수 있다. 판정을 바꾸지는 않는다 —
# 판단은 사람이 하고, 여기서는 근거와 확인할 것만 정리해 준다.

_BPJPH_NO = re.compile(r"^ID\d{8,}$", re.I)          # BPJPH 할랄 인증번호 형식
_MUI_NO = re.compile(r"^\d{8,}$")                    # LPPOM MUI 계열 번호

# 오디터 근거 메모 라벨 — 사전에서(코드값 키).
_NOTE_L10N = {lg: _dd.code_labels("AUDITOR_NOTE", "note_key", lg)
              for lg in ("ko", "en", "id")}

def _by_uid(uid):
    """ingredient_uid 로 온톨로지 항목을 찾는다 — 판정 시점의 매칭을 그대로 재사용."""
    if not uid:
        return None
    for it in (_CACHE.get("items") or []):
        if getattr(it, "ingredient_uid", None) == uid:
            return it
    for it in (*(_CACHE.get("by_alias") or {}).values(), *(_CACHE.get("by_e") or {}).values()):
        if getattr(it, "ingredient_uid", None) == uid:
            return it
    return None


def _issuer_of(cert_no):
    """인증번호 형식으로 발급기관 추정 — 확실하지 않으면 None(지어내지 않는다)."""
    v = (cert_no or "").strip().replace(" ", "")
    if not v or v == "-":
        return None
    if _BPJPH_NO.match(v):
        return "BPJPH"
    if _MUI_NO.match(v):
        return "LPPOM MUI"
    return None


def auditor_note(material, lang="ko"):
    """오디터용 심사 참고 의견 — 왜 걸렸는지·언제 예외인지·이 건은 어떤지·무엇을 할지.

    판정을 바꾸지 않는다. 오디터가 근거를 보고 스스로 판단하도록 정리만 한다."""
    L = _NOTE_L10N.get((lang or "ko").lower(), _NOTE_L10N["ko"])
    _S, _CAT, _STAT, _SRC, EVID, ALT = _explain_l10n(lang)
    name = getattr(material, "name", "") or ""
    result = getattr(material, "screen_result", None)
    cert_no = (getattr(material, "cert_no", None) or "").strip()
    ev_done = bool(getattr(material, "evidence_provided", False))
    # 판정 당시 매칭된 항목을 그대로 쓴다 — 이름으로 다시 맞추면 그때와 달라질 수 있고,
    # 실제로 매칭된 재료를 '사전에 없다'고 잘못 적었다.
    uid = getattr(material, "matched_uid", None)
    it = _by_uid(uid) or _match(name, getattr(material, "e_number", None))

    # 설명은 판정 당시 매칭된 성분명으로 뽑는다. 제품 표기('DAGING POTONG 1 KG BRAVOO')로
    # 다시 맞추면 사전에 없다고 나와 '미등재'라는 틀린 이유가 붙는다(실측).
    ex = explain(it.canonical_name if it else name,
                 getattr(material, "e_number", None),
                 getattr(material, "source", None), cert_no or None,
                 getattr(material, "note", "") or "", lang)
    why = [x for x in (ex.get("explanation") or "").split("\n") if x.strip()]
    if not it and not why:
        why = [L["why_unmatched"]]
    elif not it:
        why.append(L["why_unmatched"])
    exempt = []
    if it and it.required_evidence:
        exempt.append(", ".join(EVID.get(x, x) for x in it.required_evidence))
    if it and it.alternatives:
        exempt += [ALT.get(a, a) for a in it.alternatives]

    this = []
    issuer = _issuer_of(cert_no)
    if cert_no and issuer:
        this.append(L["cert_ok"] % (cert_no, issuer))
    elif cert_no:
        this.append(L["cert_unknown"] % cert_no)
    else:
        this.append(L["no_cert"])
    this.append(L["evidence_yes"] if ev_done else L["evidence_no"])

    if result == "BLOCK":
        action = L["act_block"]
    elif result in ("PASS", "CLEARED"):
        action = L["act_none"]
    elif cert_no and issuer:
        action = L["act_verify"]
    else:
        action = L["act_collect"]

    return {"draft_notice": L["draft"],
            "why": {"label": L["why"], "text": [x for x in why if x]},
            "exemption": {"label": L["exempt"], "text": exempt},
            "this_case": {"label": L["this"], "text": this},
            "action": {"label": L["action"], "text": action},
            "cert_issuer": issuer, "cert_no": cert_no or None}
