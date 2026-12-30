import json
import logging
import re
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.core.http_client import get_http_client

logger = logging.getLogger(__name__)

# Domain synonym clusters for USA Desi / South Asian job roles
SEMANTIC_CLUSTERS: List[Tuple[str, ...]] = (
    (
        "corner store",
        "convenience store",
        "c-store",
        "c store",
        "gas station",
        "fuel",
        "petrol",
        "cashier",
        "store clerk",
        "smoke shop",
        "liquor store",
        "mart",
        "grocery store",
        "indian grocery",
        "retail",
        "store associate",
        "stocking",
        "sales associate",
    ),
    (
        "hotel",
        "motel",
        "front desk",
        "night audit",
        "desk clerk",
        "receptionist",
        "medical receptionist",
        "dental receptionist",
        "front office",
        "inn",
        "hospitality",
        "lobby",
        "check in",
    ),
    (
        "back office",
        "back desk",
        "office assistant",
        "office clerk",
        "administrative assistant",
        "administrative support",
        "clerical",
        "data entry",
        "document processing",
        "filing clerk",
        "records clerk",
        "operations assistant",
        "office coordinator",
        "bookkeeping",
        "accounting assistant",
    ),
    (
        "cash",
        "cash job",
        "cash jobs",
        "cash paying",
        "cash paid",
        "daily cash",
        "same day cash",
        "immediate cash",
        "daily pay",
        "same day pay",
        "weekly pay",
        "next day pay",
        "instant pay",
        "daily wage",
        "daily payout",
        "quick payment",
        "tips",
    ),
    (
        "odd jobs",
        "odd job",
        "side job",
        "extra income",
        "extra money",
        "handyman",
        "general labor",
        "helper",
        "moving",
        "packing",
        "delivery helper",
        "temporary",
        "gig",
        "on demand",
        "short term",
    ),
    (
        "no experience",
        "entry level",
        "beginner",
        "first job",
        "training provided",
        "no degree",
        "without degree",
        "unskilled",
        "immediate hiring",
        "hiring immediately",
        "urgent hiring",
        "hiring now",
        "immediate start",
        "quick hire",
    ),
    (
        "weekend",
        "saturday",
        "sunday",
        "evening",
        "night shift",
        "overnight",
        "morning shift",
        "second shift",
        "after work",
        "flexible hours",
        "flexible schedule",
    ),
    (
        "remote",
        "work from home",
        "virtual assistant",
        "online typing",
        "customer service",
        "call center",
    ),
    (
        "hindi",
        "bengali",
        "punjabi",
        "gujarati",
        "tamil",
        "telugu",
        "urdu",
        "marathi",
        "nepali",
        "indian community",
        "south asian",
    ),
    (
        "cleaning",
        "housekeeping",
        "housekeeper",
        "room attendant",
        "janitor",
        "janitorial",
        "maid",
        "laundry",
        "sanitation",
        "cleaner",
    ),
    (
        "cook",
        "chef",
        "tandoor",
        "tandoori",
        "curry",
        "kitchen",
        "line cook",
        "prep cook",
        "dosa",
        "halwai",
        "biryani",
        "sweet maker",
        "bakery",
        "baker",
    ),
    (
        "dunkin",
        "drive-thru",
        "drive thru",
        "tropical",
        "smoothie",
        "coffee",
        "barista",
        "donut",
        "cafe",
        "baskin",
    ),
    (
        "subway",
        "restaurant",
        "server",
        "waiter",
        "waitress",
        "busser",
        "food runner",
        "sandwich",
        "hostess",
        "dining",
    ),
    (
        "warehouse",
        "packaging",
        "packer",
        "picker",
        "forklift",
        "inventory",
        "fulfillment",
        "logistics",
        "stock",
    ),
    (
        "driver",
        "truck",
        "cdl",
        "delivery",
        "courier",
        "box truck",
        "van",
        "dispatch",
    ),
    (
        "handyman",
        "maintenance",
        "repair",
        "technician",
        "mechanic",
        "automotive",
        "electrician",
        "plumber",
        "plumbing",
        "hvac",
        "construction",
        "painter",
    ),
    (
        "babysitter",
        "baby sitter",
        "nanny",
        "childcare",
        "daycare",
        "caregiver",
        "elderly",
    ),
    (
        "couple",
        "husband",
        "wife",
        "accommodation",
        "housing",
        "room provided",
        "stay",
        "live in",
    ),
    (
        "part time",
        "part-time",
        "evening",
        "weekend",
        "student",
        "flexible",
        "daily wage",
    ),
)

STOPWORDS = {
    "a", "an", "the", "in", "at", "on", "for", "of", "to", "with", "and", "or",
    "i", "want", "need", "looking", "find", "search", "job", "jobs", "work",
    "usa", "america", "us", "desi", "indian", "near", "me", "please", "openings",
}

US_STATE_NAME_TO_CODE = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY", "district of columbia": "DC",
}

# Bounded LRU cache of AI semantic query expansions: normalized_query -> list of terms
_AI_QUERY_CACHE: "OrderedDict[str, List[str]]" = OrderedDict()
_AI_QUERY_CACHE_MAX = 500


def _extract_tokens(text: str) -> List[str]:
    clean = re.sub(r"[^a-z0-9\-\s]", " ", text.lower())
    return [t for t in clean.split() if len(t) >= 2 and t not in STOPWORDS]


def _local_semantic_expand(query: str) -> Tuple[List[str], List[str], List[Tuple[str, str]]]:
    """
    Returns (direct_role_tokens, expanded_synonym_terms, detected_states) from domain clusters + state hints.
    """
    q_lower = query.lower().strip()
    detected_states: List[Tuple[str, str]] = []
    q_for_roles = q_lower

    # Extract US state names first so words like 'new' in 'new york' don't match unrelated descriptions
    for st_name, st_code in sorted(US_STATE_NAME_TO_CODE.items(), key=lambda x: -len(x[0])):
        pat = rf"\b{re.escape(st_name)}\b"
        if re.search(pat, q_for_roles):
            detected_states.append((st_name, st_code.lower()))
            q_for_roles = re.sub(pat, " ", q_for_roles)

    direct_tokens = _extract_tokens(q_for_roles)
    expanded: List[str] = []
    seen = set(direct_tokens)

    # Check multi-word cluster phrases and individual tokens
    for cluster in SEMANTIC_CLUSTERS:
        hit = False
        for term in cluster:
            if term in q_for_roles:
                hit = True
                break
            term_words = term.split()
            if len(term_words) == 1 and term in direct_tokens:
                hit = True
                break
        if hit:
            for alt in cluster:
                if alt not in seen:
                    seen.add(alt)
                    expanded.append(alt)

    return direct_tokens, expanded, detected_states


async def _ai_semantic_expand(query: str) -> List[str]:
    """Optional fast Groq AI semantic expansion, cached per normalized query."""
    norm = re.sub(r"\s+", " ", query.lower().strip())
    if not norm or len(norm) < 3:
        return []
    if norm in _AI_QUERY_CACHE:
        _AI_QUERY_CACHE.move_to_end(norm)
        return _AI_QUERY_CACHE[norm]

    api_key = getattr(settings, "GROQ_API_KEY", "")
    if not api_key:
        return []

    prompt = (
        f'User job search query on a US Desi job portal: "{query}". '
        "Return a JSON object with key `terms`: an array of 4 to 8 short lowercase search keywords or synonyms "
        "relevant to US hospitality, hotel/motel front desk, gas station, convenience store, cleaning/housekeeping, "
        "restaurant, Indian cook, warehouse, driver, or handyman jobs (e.g., if user asks 'corner store', return "
        '["convenience store", "gas station", "cashier", "clerk", "c-store"]). Output JSON only.'
    )
    try:
        client = get_http_client()
        resp = await client.post(
            settings.GROQ_API_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": settings.GROQ_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.1,
                "max_tokens": 120,
                "response_format": {"type": "json_object"},
            },
            timeout=2.5,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "{}")
        parsed = json.loads(content)
        terms = [
            str(t).strip().lower()
            for t in (parsed.get("terms") or [])
            if isinstance(t, str) and len(t.strip()) >= 2
        ][:8]
        _AI_QUERY_CACHE[norm] = terms
        while len(_AI_QUERY_CACHE) > _AI_QUERY_CACHE_MAX:
            _AI_QUERY_CACHE.popitem(last=False)
        return terms
    except Exception as e:
        logger.debug(f"Semantic expansion fallback for '{norm}': {e}")
        return []


async def expand_query(query: str) -> Dict[str, Any]:
    """Expand a user query into direct tokens + semantic synonyms (local + cached AI)."""
    direct_tokens, local_synonyms, detected_states = _local_semantic_expand(query)

    # Trigger AI expansion when query is multi-word/natural-language OR has few local synonyms
    ai_terms: List[str] = []
    if direct_tokens and (len(query.split()) >= 2 or len(local_synonyms) == 0):
        ai_terms = await _ai_semantic_expand(query)

    seen = set(direct_tokens)
    combined_synonyms: List[str] = []
    for t in [*local_synonyms, *ai_terms]:
        tl = t.lower().strip()
        if tl and tl not in seen:
            seen.add(tl)
            combined_synonyms.append(tl)

    return {
        "raw": query.strip().lower(),
        "direct_tokens": direct_tokens,
        "synonyms": combined_synonyms[:14],
        "detected_states": detected_states,
    }


def score_job_semantic(job: Dict[str, Any], expanded: Dict[str, Any]) -> float:
    """Compute weighted semantic match score for a job posting. 0 means no match."""
    raw = expanded["raw"]
    direct_tokens = expanded["direct_tokens"]
    synonyms = expanded["synonyms"]
    detected_states: List[Tuple[str, str]] = expanded.get("detected_states") or []

    title = str(job.get("title", "")).lower()
    category = str(job.get("category", "")).lower()
    company = str(job.get("company", "")).lower()
    skills = " ".join(str(s) for s in (job.get("skills") or [])).lower()
    location = f"{job.get('location', '')} {job.get('city', '')} {job.get('state', '')}".lower()
    description = str(job.get("description", "")).lower()
    emp_type = str(job.get("employment_type", "")).lower()
    sal_period = str(job.get("salary_period", "")).lower()
    exp_level = str(job.get("experience_level", "")).lower()
    work_mode = str(job.get("work_mode", "")).lower()
    try:
        min_exp = float(job.get("min_experience_years") or 0)
    except (TypeError, ValueError):
        min_exp = 0.0

    full_corpus = f"{title} {category} {company} {skills} {location} {description} {emp_type} {sal_period} {exp_level} {work_mode}"
    score = 0.0

    # Intent-attribute bonus matching for high-intent USA searches
    if any(k in raw for k in ("cash", "daily pay", "same day pay", "daily wage", "instant pay")):
        if emp_type == "daily wage" or sal_period in ("day", "hour"):
            score += 22.0
    if any(k in raw for k in ("part time", "part-time", "weekend", "evening", "student")):
        if emp_type == "part-time":
            score += 26.0
    if any(k in raw for k in ("no experience", "entry level", "beginner", "without experience")):
        if min_exp == 0 or "entry" in exp_level or "fresher" in exp_level or "no exp" in exp_level:
            score += 22.0
    if "remote" in raw or "work from home" in raw:
        if work_mode == "remote":
            score += 28.0

    # 1. Exact phrase boost
    if raw and raw in title:
        score += 120.0
    elif raw and raw in category:
        score += 85.0
    elif raw and raw in full_corpus:
        score += 55.0

    # 2. Explicit US state matching inside free-text query
    state_hit = False
    for st_name, st_code in detected_states:
        if st_name in location or re.search(rf"\b{re.escape(st_code)}\b", location):
            score += 90.0
            state_hit = True

    # 3. Direct role token scoring
    direct_hits = 0
    for tok in direct_tokens:
        matched_tok = False
        if tok in title:
            score += 40.0
            matched_tok = True
        if tok in category:
            score += 28.0
            matched_tok = True
        if tok in skills or tok in location:
            score += 22.0
            matched_tok = True
        if tok in description or tok in company or tok in emp_type:
            score += 12.0
            matched_tok = True
        if matched_tok:
            direct_hits += 1

    # 4. Semantic synonym scoring
    synonym_hits = 0
    for syn in synonyms:
        if len(syn) <= 2:
            if re.search(rf"\b{re.escape(syn)}\b", location):
                score += 25.0
                synonym_hits += 1
            continue
        if syn in title:
            score += 24.0
            synonym_hits += 1
        elif syn in category:
            score += 20.0
            synonym_hits += 1
        elif syn in skills:
            score += 14.0
            synonym_hits += 1
        elif syn in description:
            score += 8.0
            synonym_hits += 1

    if not direct_tokens and not synonyms and not detected_states:
        return 10.0 if raw in full_corpus else 0.0

    # If user specified state + role (e.g. "hotel job in new york"), require role OR strong state match
    if direct_tokens or synonyms:
        if direct_hits == 0 and synonym_hits == 0:
            return 0.0
        # If explicit state was requested in query and doesn't match location, require state match if strict
        if detected_states and not state_hit:
            return 0.0
    elif detected_states and not state_hit:
        return 0.0

    return score


def normalize_skills_list(raw_skills: Any, limit: int = 25) -> List[str]:
    """Deduplicate and clean a list or delimited string of skills without hardcoding."""
    if raw_skills is None:
        return []
    if isinstance(raw_skills, str):
        parts = re.split(r"[,;\n]+", raw_skills)
    elif isinstance(raw_skills, (list, tuple, set)):
        parts = [str(item) for item in raw_skills]
    else:
        return []

    cleaned: List[str] = []
    seen: set[str] = set()
    for part in parts:
        val = re.sub(r"\s+", " ", str(part or "")).strip()
        if len(val) < 2 or len(val) > 60:
            continue
        low = val.lower()
        if low in seen:
            continue
        seen.add(low)
        cleaned.append(val)
        if len(cleaned) >= max(1, limit):
            break
    return cleaned


def get_user_effective_skills(user_id: Optional[str]) -> List[str]:
    """Collect normalized skills from user's profile and their resumes (default/latest first)."""
    if not user_id:
        return []
    from app.services.seed_service import store

    user = store.users.get(user_id)
    if not user:
        return []

    combined: List[Any] = list(user.get("skills") or [])
    user_resumes = [r for r in store.resumes.values() if r.get("user_id") == user_id]
    user_resumes.sort(
        key=lambda r: (
            1 if r.get("is_default") else 0,
            str(r.get("updated_at") or r.get("created_at") or ""),
        ),
        reverse=True,
    )
    for res in user_resumes:
        data = res.get("data") or {}
        if isinstance(data, dict) and data.get("skills"):
            combined.extend(data.get("skills") or [])

    return normalize_skills_list(combined, limit=25)


def score_job_for_user_skills(job: Dict[str, Any], user_skills: List[str]) -> Tuple[float, List[str]]:
    """Fast in-RAM skill relevance scorer ($0 external API cost) using job fields + semantic clusters."""
    if not user_skills:
        return 0.0, []

    title = str(job.get("title") or "").lower()
    category = str(job.get("category") or "").lower()
    company = str(job.get("company") or "").lower()
    skills_list = [str(s or "").lower().strip() for s in (job.get("skills") or []) if str(s or "").strip()]
    skills_text = " ".join(skills_list)
    desc = str(job.get("description") or "").lower()
    reqs = " ".join(str(x or "").lower() for x in (job.get("requirements") or []))
    resps = " ".join(str(x or "").lower() for x in (job.get("responsibilities") or []))
    body_text = f"{desc} {reqs} {resps} {company}"

    total_score = 0.0
    matched_skills: List[str] = []

    for raw_skill in user_skills:
        skill = str(raw_skill or "").strip()
        if not skill:
            continue
        skill_lower = skill.lower()
        tokens = _extract_tokens(skill_lower)
        expanded_terms, _, _ = _local_semantic_expand(skill_lower)

        skill_score = 0.0
        # 1. Direct match inside job's structured skills tag list
        if any(skill_lower == js or skill_lower in js or js in skill_lower for js in skills_list):
            skill_score += 40.0
        elif tokens and all(re.search(rf"\b{re.escape(t)}\b", skills_text) for t in tokens):
            skill_score += 32.0

        # 2. Direct match inside Job Title or Category
        if skill_lower in title or skill_lower in category:
            skill_score += 34.0
        elif tokens and all(t in title or t in category for t in tokens):
            skill_score += 24.0

        # 3. Direct match inside Description / Requirements / Responsibilities
        if skill_lower in body_text:
            skill_score += 16.0
        elif tokens and all(t in body_text for t in tokens):
            skill_score += 12.0

        # 4. Semantic cluster synonyms (handles Indian Cook <-> Tandoori Chef, Cashier <-> Convenience Store, etc.)
        if skill_score == 0.0 and expanded_terms:
            for syn in expanded_terms:
                if syn == skill_lower:
                    continue
                if syn in title or syn in category or syn in skills_text:
                    skill_score += 18.0
                    break
                if syn in body_text:
                    skill_score += 9.0
                    break
        elif expanded_terms:
            # Small affinity boost if related terms also align
            for syn in expanded_terms:
                if syn != skill_lower and (syn in title or syn in skills_text):
                    skill_score += 4.0
                    break

        if skill_score > 0.0:
            total_score += skill_score
            if skill not in matched_skills:
                matched_skills.append(skill)

    if len(matched_skills) > 1:
        total_score += (len(matched_skills) - 1) * 10.0

    return round(total_score, 2), matched_skills[:5]
