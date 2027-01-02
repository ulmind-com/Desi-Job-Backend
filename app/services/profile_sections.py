"""Profile section definitions and migration from existing resume data."""
from uuid import uuid4, uuid5, NAMESPACE_URL
from urllib.parse import urlparse


def field(key, label, kind="text", required=False):
    return {"key": key, "label": label, "kind": kind, "required": required}


CATALOG = [
    {"key": "experience", "label": "Experience", "fields": [
        field("title", "Title", required=True), field("company", "Company", required=True),
        field("employment_type", "Employment type"), field("location", "Location"),
        field("location_type", "Location type"),
        field("start_date", "Start date"), field("end_date", "End date"),
        field("description", "Description", "textarea")]},
    {"key": "education", "label": "Education", "fields": [
        field("institution", "School or institution", required=True), field("degree", "Degree"),
        field("field", "Field of study"), field("start_date", "Start date"),
        field("end_date", "End date"), field("grade", "Grade"), field("description", "Description", "textarea")]},
    {"key": "certifications", "label": "Licenses & certifications", "fields": [
        field("name", "Name", required=True), field("issuer", "Issuing organization"),
        field("issued", "Issue date"), field("expires", "Expiration date"),
        field("credential_id", "Credential ID"), field("url", "Credential URL", "url")]},
    {"key": "projects", "label": "Projects", "fields": [
        field("title", "Project name", required=True), field("start_date", "Start date"),
        field("end_date", "End date"), field("description", "Description", "textarea"),
        field("url", "Project URL", "url")]},
    {"key": "volunteering", "label": "Volunteer experience", "fields": [
        field("title", "Role", required=True), field("company", "Organization", required=True),
        field("cause", "Cause"), field("start_date", "Start date"), field("end_date", "End date"),
        field("description", "Description", "textarea")]},
    {"key": "honors", "label": "Honors & awards", "fields": [
        field("title", "Award name", required=True), field("issuer", "Issuer"),
        field("date", "Date"), field("description", "Description", "textarea")]},
    {"key": "courses", "label": "Courses", "fields": [
        field("title", "Course name", required=True), field("organization", "Associated organization"),
        field("description", "Description", "textarea")]},
    {"key": "publications", "label": "Publications", "fields": [
        field("title", "Title", required=True), field("publisher", "Publisher"),
        field("date", "Publication date"), field("url", "Publication URL", "url"),
        field("description", "Description", "textarea")]},
    {"key": "patents", "label": "Patents", "fields": [
        field("title", "Title", required=True), field("number", "Patent number"),
        field("date", "Issue date"), field("url", "Patent URL", "url"),
        field("description", "Description", "textarea")]},
    {"key": "organizations", "label": "Organizations", "fields": [
        field("title", "Organization", required=True), field("role", "Role"),
        field("start_date", "Start date"), field("end_date", "End date"),
        field("description", "Description", "textarea")]},
    {"key": "test_scores", "label": "Test scores", "fields": [
        field("title", "Test name", required=True), field("score", "Score"),
        field("date", "Date"), field("description", "Description", "textarea")]},
    {"key": "featured", "label": "Featured", "fields": [
        field("title", "Title", required=True), field("url", "Link", "url"),
        field("description", "Description", "textarea")]},
    {"key": "career_breaks", "label": "Career break", "fields": [
        field("title", "Type of break", required=True), field("start_date", "Start date"),
        field("end_date", "End date"), field("description", "Description", "textarea")]},
    {"key": "connected_apps", "label": "Connected apps", "fields": [
        field("title", "App name", required=True), field("url", "App link", "url"),
        field("description", "Description", "textarea")]},
    {"key": "services", "label": "Services", "fields": [
        field("title", "Service", required=True), field("description", "Description", "textarea")]},
    {"key": "interests", "label": "Interests", "fields": [
        field("title", "Interest", required=True), field("description", "Description", "textarea")]},
    {"key": "custom", "label": "Additional information", "fields": [
        field("title", "Title", required=True), field("description", "Description", "textarea"),
        field("url", "Link", "url")]},
]


def _string(value):
    if isinstance(value, list):
        return "\n".join(str(v) for v in value if v)
    return str(value or "")


def profile_sections(user, resumes, owner=True):
    """An explicitly saved empty section stays empty when a resume changes."""
    resume = next((r for r in resumes if r.get("is_default")), resumes[0] if resumes else {})
    data = resume.get("data") or {}
    legacy = {
        "experience": data.get("work_experience") or data.get("experience") or [],
        "education": data.get("education") or [],
        "certifications": data.get("certifications") or [],
        "projects": data.get("projects") or [],
        "courses": data.get("courses") or [],
        "interests": data.get("hobbies") or [],
        "custom": data.get("custom_sections") or [],
    }
    saved = user.get("editable_sections") or {}
    result = {}
    for section in CATALOG:
        key = section["key"]
        if key in saved:
            result[key] = saved[key]
            continue
        entries = []
        # Only the previously visible resume sections are public until explicitly saved.
        legacy_items = legacy.get(key, []) if owner or key in ("experience", "education", "certifications") else []
        for index, item in enumerate(legacy_items):
            obj = item if isinstance(item, dict) else {}
            if key == "experience":
                values = {"title": obj.get("title") or obj.get("role"), "company": obj.get("company"),
                          "location": obj.get("location"), "start_date": obj.get("start_date"),
                          "end_date": obj.get("end_date") or ("Present" if obj.get("is_current") else ""),
                          "description": obj.get("description") or obj.get("responsibilities")}
            elif key == "education":
                values = {"institution": obj.get("institution") or obj.get("school"), "degree": obj.get("degree"),
                          "field": obj.get("department") or obj.get("field"), "end_date": obj.get("graduation_year") or obj.get("year"),
                          "grade": obj.get("grade_or_cgpa")}
            elif key == "certifications":
                values = {"name": item if isinstance(item, str) else obj.get("name"),
                          "issuer": obj.get("issuer"), "issued": obj.get("year") or obj.get("issued")}
            elif key == "projects":
                values = {"title": obj.get("title"), "description": obj.get("description"), "url": obj.get("link")}
                if obj.get("technologies"):
                    values["description"] = "\n".join(filter(None, [_string(values["description"]), _string(obj["technologies"])]))
            elif key == "custom":
                values = {"title": obj.get("title"), "description": obj.get("content")}
            else:
                values = {"title": item if isinstance(item, str) else obj.get("title")}
            fields = {k: _string(v) for k, v in values.items() if v}
            if fields:
                entry_id = str(uuid5(NAMESPACE_URL, f"profile:{user.get('id')}:{key}:{index}"))
                entries.append({"id": entry_id, "fields": fields})
        result[key] = entries
    return result


def validate_entries(section_key, entries, existing):
    section = next((s for s in CATALOG if s["key"] == section_key), None)
    if not section:
        raise ValueError("Unknown profile section")
    if len(entries) > 100:
        raise ValueError("A section can contain up to 100 entries")
    allowed = {f["key"]: f for f in section["fields"]}
    existing_ids = {e["id"] for e in existing}
    used = set()
    result = []
    for entry in entries:
        entry_id = entry.get("id")
        if entry_id and (entry_id not in existing_ids or entry_id in used):
            raise ValueError("Invalid or duplicate entry ID")
        entry_id = entry_id or str(uuid4())
        used.add(entry_id)
        raw = entry.get("fields") or {}
        if set(raw) - set(allowed):
            raise ValueError("Unknown field")
        cleaned = {}
        for key, definition in allowed.items():
            value = str(raw.get(key) or "").strip()
            if definition["required"] and not value:
                raise ValueError(f"{definition['label']} is required")
            if len(value) > (12000 if definition["kind"] == "textarea" else 500):
                raise ValueError(f"{definition['label']} is too long")
            if value and definition["kind"] == "url":
                parsed = urlparse(value)
                if parsed.scheme not in ("http", "https") or not parsed.netloc:
                    raise ValueError(f"{definition['label']} must be an HTTP or HTTPS URL")
            if value:
                cleaned[key] = value
        result.append({"id": entry_id, "fields": cleaned})
    return result
