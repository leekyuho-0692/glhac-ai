"""Production facility evidence fulfillment for the pre-assessment edition."""


def status(company, document_rows):
    recognized = {row["doc_type"] for row in document_rows if row.get("status") == "recognized"}
    if "factory_registration" in recognized:
        return "submitted"
    if "nib_business_license" in recognized and any(
            str(getattr(company, key, "") or "").strip() for key in ("address", "factory_address")):
        return "alternative"
    return "missing"


def satisfied_types(uploaded, facility_status):
    """Alternative evidence removes only the facility item from missing requirements."""
    result = set(uploaded) - {"factory_registration"}
    if facility_status in ("submitted", "alternative"):
        result.add("factory_registration")
    return result
