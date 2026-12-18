"""Pre-assessment restrictions shared with the main edition (0dd750e)."""
from . import screening


def build_ontology_index(db):
    """Read identities and E numbers once for all materials in a case draft."""
    from .models import IngredientOntology

    index = {"by_uid": {}, "by_e_number": {}, "order": {}}
    for position, item in enumerate(db.query(IngredientOntology).all()):
        index["by_uid"][item.ingredient_uid] = item
        index["order"][item.ingredient_uid] = position
        for number in screening.extract_e_numbers(item.e_number or ""):
            index["by_e_number"].setdefault(number, []).append(item)
    return index


def material_ontology(db, material, *, ontology=None, ontology_index=None):
    """Resolve both stored identities against this DB, independently of the screen cache."""
    from .models import IngredientOntology

    uid = (material.matched_uid or "").strip()
    numbers = set(screening.extract_e_numbers(material.e_number or ""))
    if ontology_index is not None:
        matches = {}
        item = ontology_index["by_uid"].get(uid) if uid or numbers else None
        if item is not None:
            matches[item.ingredient_uid] = item
        for number in numbers:
            for item in ontology_index["by_e_number"].get(number, ()):
                matches[item.ingredient_uid] = item
        return sorted(matches.values(), key=lambda item: ontology_index["order"][item.ingredient_uid])
    if ontology is None:
        if not numbers:
            item = db.get(IngredientOntology, uid) if uid else None
            return [item] if item else []
        ontology = db.query(IngredientOntology).filter(
            (IngredientOntology.ingredient_uid == uid) | IngredientOntology.e_number.isnot(None))
    return [item for item in ontology if item.ingredient_uid == uid
            or numbers.intersection(screening.extract_e_numbers(item.e_number or ""))]


def _is_preassessment_alcohol(uid, category, status):
    return category == "alcohol" and (status == "haram" or uid == "ing.ethanol")


def is_preassessment_restricted(uid, category, status):
    """Shared ontology criterion for pork/alcohol pre-assessment restrictions."""
    return (_is_preassessment_alcohol(uid, category, status)
            or (status == "haram" and (uid in ("ing.pork", "ing.lard") or uid.startswith("ing.pork_"))))


def is_pork(uid):
    return uid in ("ing.pork", "ing.lard") or str(uid or "").startswith("ing.pork_")


def split_processing_aid_alcohol(restrictions, processing_aid: bool, *, ontology_index=None):
    """Only verified alcohol identities may use the separately proven SDS exception."""
    restrictions = list(restrictions)
    if not processing_aid or any(is_pork(r.get("uid")) for r in restrictions):
        return restrictions, []
    blocking, review = [], []
    by_uid = (ontology_index or {}).get("by_uid", {})
    for restriction in restrictions:
        uid = restriction.get("uid") or ""
        item = by_uid.get(uid)
        alcohol = bool(uid and (uid == "ing.ethanol" or item and item.category == "alcohol"))
        target = review if alcohol else blocking
        target.append(restriction)
    return blocking, review


def preassessment_restrictions(db, material, *, ontology_index=None):
    """사전심사만 돼지·알코올로 제한한다. 별칭/부정문 처리는 기존 스크리너가 맡는다."""
    identities = {item.ingredient_uid: item for item in
                  material_ontology(db, material, ontology_index=ontology_index)}
    text = f"{material.name or ''}; {material.note or ''}"
    identities.update(screening.scan_text(text))
    restrictions = {uid: {"uid": uid, "category": item.category} for uid, item in identities.items()
                    if is_preassessment_restricted(uid, item.category, item.default_status)}
    # Reuse the merged decision and its masked HIGH1 matches, including aliases
    # resolved by token matching. A separate pre-assessment vocabulary would drift.
    candidates = {text}
    candidates.update(match.group() for key in screening._name_keys(text)
                      for match in screening._RE_HIGH1.finditer(key))
    for candidate in sorted(candidates):
        result = screening.screen_merged(candidate)
        uid = result.get("matched_uid") or ""
        if ((result.get("result") == "BLOCK" or result.get("status") == "haram")
                and (result.get("category") == "alcohol" or uid in ("ing.pork", "ing.lard")
                     or uid.startswith("ing.pork_"))) or uid == "ing.ethanol":
            restrictions[uid] = {"uid": uid, "category": result.get("category")}
    return list(restrictions.values())
