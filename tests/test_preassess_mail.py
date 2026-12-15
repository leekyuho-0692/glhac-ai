"""Receipt mail rendering: public fields, all languages, bounded lists and MIME."""
import copy
from html import escape
from html.parser import HTMLParser

import pytest

from app import main as _m, mail_delivery
from app.routers import preassess_edition as pe


def receipt(lang="ko"):
    def material(name, group="product", **extra):
        return {"name": name, "group": group, "certificate_linked": False, "certificate_numbers": [],
                "reason_codes": ["origin_missing" if group == "packaging" else "certificate_missing"], **extra}
    return {"lang": lang, "ok": False,
            "company": {"filled": [{"field": "company_name", "value": 'Company <script> & "Co"'}]},
            "documents": [{"document_id": str(i), "filename": filename, "doc_type": kind, "status": status}
                          for i, (filename, kind, status) in enumerate([
                              ('form <script> & "file".pdf', "material_list", "recognized"),
                              ("registration.pdf", "nib_business_license", "unrecognized"),
                              ("duplicate.pdf", "material_list", "duplicate"),
                              ("pending.pdf", "process_flow", "pending"),
                              ("failed.pdf", "other", "failed")])],
            "materials": {
                "registered": [material("Water", certificate_linked=True, certificate_numbers=['CERT<&"1>'], reason_codes=[])],
                "needs_confirmation": [material('Collagen <script> & "raw"', manufacturer='Maker <b> & "Ltd"', supplier="Supplier & Co"),
                                       material("Coated paper", "packaging", supplier="Pack Supplier"),
                                       material("Cleaner", "processing_aid", reason_codes=["staff_review"])],
                "reviewer_confirmation_count": 3},
            "actions": [{"code": "missing_document", "doc_type": "factory_registration"},
                        {"code": "identity_check", "document_id": "1"},
                        {"code": "material_evidence"},
                        {"code": "material_evidence", "evidence_type": "origin_declaration"},
                        {"code": "certificate_renewal", "reason": "expired", "documents": [
                            {"filename": 'expired <script> & cert.pdf', "cert_no": 'EXPIRED<&"123>'}]},
                        {"code": "document_failed", "document_id": "4"}]}


class MailHTML(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.tags, self.text = [], []
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.text.append(data)


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_localized_structure_and_escaped_public_values(monkeypatch, lang):
    check = receipt(lang)
    before = copy.deepcopy(check)
    monkeypatch.setenv("GLHAC_PE_ORG_NAME", 'Agency <script> & "Name"')
    monkeypatch.setenv("GLHAC_PE_PUBLIC_URL", 'https://example.test/pre/?a=1&b="two"')
    monkeypatch.setenv("GLHAC_PE_TZ", "Asia/Seoul")
    subject, text, markup = pe._intake_mail('CASE<&"01>', check, checked_at="2026-12-12T01:02:00Z")
    tr = pe._dictionary()[lang]
    assert subject == tr["intake_mail_subject"].format(agency='Agency <script> & "Name"', case_id='CASE<&"01>')
    assert check == before
    assert '2026-12-12 10:02 (UTC+9)' in text and '2026-12-12 10:02 (UTC+9)' in markup
    for value in (check["company"]["filled"][0]["value"], check["documents"][0]["filename"],
                  check["materials"]["registered"][0]["certificate_numbers"][0],
                  *[check["materials"]["needs_confirmation"][0][k] for k in ("name", "manufacturer", "supplier")],
                  'Agency <script> & "Name"', 'CASE<&"01>'):
        assert value in text
        assert escape(value, quote=True) in markup
    for value in check["actions"][4]["documents"][0].values():
        assert value not in text and escape(value, quote=True) not in markup
    assert "<script>" not in markup and "<b>" not in markup
    for key in ("title", "summary", "actions", "documents", "materials", "next", "disclaimer", "automated"):
        assert tr["intake_mail_" + key] in text
        assert escape(tr["intake_mail_" + key], quote=True) in markup
    parsed = MailHTML(markup)
    assert parsed.tags[0] == ("html", {"lang": lang})
    assert not {"script", "style", "link", "img", "iframe", "form"}.intersection(t for t, _ in parsed.tags)
    assert all(not k.lower().startswith("on") for _, attrs in parsed.tags for k in attrs)
    assert "max-width:640px" in markup and "<!--[if mso]>" in markup
    assert "Malgun Gothic" in markup
    links = [attrs["href"] for tag, attrs in parsed.tags if tag == "a"]
    assert links == ['https://example.test/pre/?a=1&b="two"']
    assert "\n1. " in text and "\n   - " in text
    assert pe._intake_mail_html('CASE<&"01>', check, checked_at="2026-12-12T01:02:00Z") == markup
    assert pe._intake_mail_text('CASE<&"01>', check, checked_at="2026-12-12T01:02:00Z") == text


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_internal_fields_and_prelocalized_labels_cannot_leak(lang):
    check = receipt(lang)
    internal = "PRIVATE_HARAM_SUSPECT_CONTEXT_OTHER_COMPANY_OTHER_CASE_AI_EVIDENCE"
    check.update(grounds=[internal], recommendation=internal, context_exclusions=[internal])
    check["company"]["filled"].append({"field": "supplier_candidate", "value": internal})
    for row in check["documents"] + check["materials"]["registered"] + check["materials"]["needs_confirmation"] + check["actions"]:
        row.update(screen_result=internal, screen_status=internal, reasons=[internal], grounds=[internal],
                   label=internal, status_label=internal, text=internal, conflicts=[{"used_by": internal}])
    check["actions"].append({"code": "INTERNAL_VERDICT", "text": internal, "reason": internal})
    _, text, markup = pe._intake_mail("CASE-1", check)
    assert internal not in text + markup
    assert "INTERNAL_VERDICT" not in text + markup
    assert "Collagen" in text and "Collagen" in markup
    assert "Supplier & Co" in text and "Supplier &amp; Co" in markup


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_long_lists_have_exact_limit_and_overflow_count(lang):
    check = receipt(lang)
    check["documents"] = [{"document_id": str(i), "filename": f"unique-{i:02}.pdf", "doc_type": "material_list", "status": "recognized"}
                          for i in range(19)] + [{"filename": f"duplicate-{i:02}.pdf", "status": "duplicate"} for i in range(18)]
    template = check["materials"]["needs_confirmation"][0]
    check["materials"]["needs_confirmation"] = [{**template, "name": f"Ingredient-{i:02}"} for i in range(22)]
    check["actions"] = [{"code": "material_evidence"}, {"code": "certificate_renewal", "reason": "invalid_status", "documents": [
        {"filename": f"renewal-{i:02}.pdf", "cert_no": f"EXPIRED-{i:02}"} for i in range(17)]}]
    _, text, markup = pe._intake_mail("CASE-1", check)
    tr = pe._dictionary()[lang]
    for body in (text, markup):
        for prefix in ("unique", "duplicate", "Ingredient", "renewal", "EXPIRED"):
            assert f"{prefix}-14" in body and f"{prefix}-15" not in body
        for count in (4, 3, 7, 2):
            assert tr["intake_mail_more"].format(count=count) in body
        assert tr["files_count_duplicate"].format(count=18) in body
    # Action limits are independent of the nested row limits.
    check["actions"] = [{"code": "missing_document", "doc_type": "factory_registration"}] * 21
    _, text, markup = pe._intake_mail("CASE-1", check)
    assert "\n15. " in text and "\n16. " not in text
    assert tr["intake_mail_more"].format(count=6) in text + markup


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_no_actions_is_complete_and_portal_stays_available(monkeypatch, lang):
    check = receipt(lang)
    check.update(actions=[], ok=True)
    monkeypatch.setenv("GLHAC_PE_PUBLIC_URL", "https://example.test/pre/")
    _, text, markup = pe._intake_mail("CASE-1", check)
    tr = pe._dictionary()[lang]
    for body in (text, markup):
        assert tr["intake_mail_complete"] in body
        assert tr["intake_mail_actions"] not in body
        assert tr["intake_mail_action_count"].format(count=0) in body
        assert tr["intake_mail_next_complete"] in body
        assert "https://example.test/pre/" in body
    assert "#e7f5ed" in markup
    # Empty receipts still render both material subgroups and a useful next step.
    check.update(documents=[], materials={})
    assert tr["intake_none"] in pe._intake_mail_text("CASE-1", check)


@pytest.mark.parametrize("url", ["", "javascript:alert(1)", "data:text/html,test", "//evil.test", "https://", "https://user:pass@example.test/", "https://example.test/\nx"])
def test_invalid_portal_url_is_not_rendered(monkeypatch, url):
    monkeypatch.setenv("GLHAC_PE_PUBLIC_URL", url)
    _, text, markup = pe._intake_mail("CASE-1", receipt())
    assert not [attrs for tag, attrs in MailHTML(markup).tags if tag == "a"]
    if url:
        assert url not in text


@pytest.mark.parametrize("zone, expected", [("Asia/Seoul", "10:02 (UTC+9)"), ("Asia/Kathmandu", "06:47 (UTC+5:45)"), ("bad-zone", "10:02 (UTC+9)")])
def test_configured_timezone_and_header_newlines(monkeypatch, zone, expected):
    monkeypatch.setenv("GLHAC_PE_TZ", zone)
    monkeypatch.setenv("GLHAC_PE_ORG_NAME", "Agency\r\nInjected")
    subject, text, markup = pe._intake_mail("CASE\n1", receipt(), checked_at="2026-12-12T01:02:00Z")
    assert "\n" not in subject and "\r" not in subject
    assert expected in text and expected in markup


def test_direct_render_defaults_to_current_inspection_time(monkeypatch):
    from datetime import datetime, timezone
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 12, 1, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(pe, "datetime", Clock)
    monkeypatch.setenv("GLHAC_PE_TZ", "Asia/Seoul")
    _, text, markup = pe._intake_mail("CASE-1", receipt())
    assert "2026-12-12 10:02 (UTC+9)" in text and "2026-12-12 10:02 (UTC+9)" in markup


def test_material_rows_distinguish_certificate_origin_and_staff_review():
    check = receipt()
    tr = pe._dictionary()["ko"]
    view = pe._intake_mail_view("CASE-1", check)
    evidence, packaging = view["actions"][2:4]
    assert evidence["rows"] == [('Collagen <script> & "raw"', 'Maker <b> & "Ltd" / Supplier & Co', tr["intake_mail_halal_document"])]
    assert packaging["rows"] == [("Coated paper", "Pack Supplier", tr["intake_mail_origin_document"])]
    assert view["materials"][1]["rows"][-1] == ("Cleaner", tr["intake_mail_group_processing_aid"], tr["intake_mail_staff"])
    assert view["duplicate_title"] == "중복 파일 1건"
    assert len(view["documents"]) == 4 and view["duplicates"] == ["duplicate.pdf"]
    assert dict(view["metrics"]) == {"올린 서류": 5, "인식됨": 1, "담당자 확인": 2, "중복 파일": 1}
    check["documents"][0]["identity_check"] = True
    view = pe._intake_mail_view("CASE-1", check)
    assert view["documents"][0][2] == "담당자 확인"
    assert dict(view["metrics"]) == {"올린 서류": 5, "인식됨": 0, "담당자 확인": 3, "중복 파일": 1}


@pytest.mark.parametrize("lang", ["ko", "en", "id"])
def test_smtp_wire_contains_both_alternatives_and_preserves_default_prefix(monkeypatch, lang):
    captured = []
    class SMTP:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def starttls(self, **kwargs): pass
        def login(self, *args): pass
        def send_message(self, message): captured.append(message); return {}
    monkeypatch.setenv("GLHAC_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("GLHAC_SMTP_FROM", "sender@example.test")
    monkeypatch.setenv("GLHAC_SMTP_PORT", "587")
    monkeypatch.setattr(mail_delivery.smtplib, "SMTP", SMTP)
    subject, text, markup = pe._intake_mail("CASE-1", receipt(lang))
    mail_delivery.send("customer@example.test", subject, text, markup, subject_prefix="")
    message = captured[0]
    assert message["Subject"] == subject
    assert message.get_content_type() == "multipart/alternative"
    assert [part.get_content_type() for part in message.iter_parts()] == ["text/plain", "text/html"]
    assert message.get_body(preferencelist=("plain",)).get_content().rstrip() == text
    assert message.get_body(preferencelist=("html",)).get_content().rstrip() == markup
    mail_delivery.send("customer@example.test", "Existing", "Plain only")
    assert captured[1]["Subject"] == "[GL-HAC] Existing"
    assert captured[1].get_content_type() == "text/plain"


def test_hash_includes_both_rendered_alternatives():
    args = ["customer@example.test", "ko", "subject", "text", "<p>html</p>"]
    digest = pe._intake_mail_hash(*args)
    for index in (3, 4):
        changed = args.copy()
        changed[index] += "changed"
        assert pe._intake_mail_hash(*changed) != digest


def test_email_translation_keys_have_language_parity():
    keys = [{key for key in pe._dictionary()[lang] if key.startswith("intake_mail_")} for lang in ("ko", "en", "id")]
    assert keys[0] == keys[1] == keys[2]
