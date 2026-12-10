"""Evidence-based company business-model classification.

The classifier stays usable on the Gemini free tier: it fetches a small amount
of public content from the supplied company website, then calls Gemini without
Google Search grounding (which is not available to Gemini 3 free-tier calls).
If the API key/quota is unavailable, a conservative local evidence classifier
still returns a result when the official site contains clear buyer/offering
signals; otherwise it marks the row for review instead of guessing.
"""

import asyncio
import json
import re
import time
from typing import Any, Literal
from urllib.parse import quote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from google import genai
from google.genai import types as genai_types
from pydantic import BaseModel, Field

from config import BROWSER_HEADERS, GEMINI_API_KEY, GEMINI_MODEL


Category = Literal["B2B", "B2C", "Services", "Unknown"]
Confidence = Literal["high", "medium", "low"]
_GEMINI_UNAVAILABLE_REASON = ""
_WIKIPEDIA_CACHE: dict[tuple[str, str], tuple[float, str, list[str]]] = {}
_WIKIPEDIA_LOCK = asyncio.Lock()
_WIKIPEDIA_LAST_REQUEST = 0.0


class CompanyClassification(BaseModel):
    category: Category
    confidence: Confidence
    reason: str = Field(description="Short explanation grounded in the supplied company research excerpts")


async def _fetch_site_evidence(website: str) -> tuple[str, list[str]]:
    """Fetch the homepage and up to three relevant same-site pages."""
    raw = (website or "").strip()
    if not raw:
        return "", []
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return "", []

    timeout = httpx.Timeout(8.0, connect=4.0)
    async with httpx.AsyncClient(
        headers=BROWSER_HEADERS,
        follow_redirects=True,
        timeout=timeout,
        verify=True,
    ) as client:
        try:
            response = await client.get(raw)
            if response.status_code >= 400 or "html" not in response.headers.get("content-type", "text/html").lower():
                return "", []
        except httpx.HTTPError:
            return "", []

        homepage_url = str(response.url)
        homepage = BeautifulSoup(response.text[:1_500_000], "html.parser")
        candidates: list[str] = []
        for link in homepage.select("a[href]"):
            label = " ".join(link.stripped_strings).lower()
            href = urljoin(homepage_url, link.get("href", ""))
            candidate = urlparse(href)
            if candidate.netloc.lower() != urlparse(homepage_url).netloc.lower():
                continue
            if re.search(r"/((log.?in)|(sign.?in)|(auth)|(oauth)|(account))(/|$)", candidate.path.lower()):
                continue
            if any(word in label or word in candidate.path.lower() for word in (
                "about", "product", "solution", "service", "business", "customer", "who-we-serve", "industries"
            )):
                clean_url = candidate._replace(query="", fragment="").geturl()
                if clean_url not in candidates and clean_url != homepage_url:
                    candidates.append(clean_url)
            if len(candidates) >= 3:
                break

        async def fetch(url: str) -> tuple[str, str] | None:
            try:
                page = await client.get(url)
                if page.status_code == 200 and "html" in page.headers.get("content-type", "text/html").lower():
                    return str(page.url), page.text[:1_000_000]
            except httpx.HTTPError:
                pass
            return None

        subpages = await asyncio.gather(*(fetch(url) for url in candidates))

    docs = [(homepage_url, response.text)] + [p for p in subpages if p]
    blocks: list[str] = []
    sources: list[str] = []
    for page_url, html in docs:
        soup = BeautifulSoup(html, "html.parser")
        for node in soup.select("script, style, noscript, svg, nav, footer, header"):
            node.decompose()
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        description = ""
        meta = soup.find("meta", attrs={"name": re.compile("description", re.I)})
        if meta:
            description = str(meta.get("content", "")).strip()
        headings = " ".join(h.get_text(" ", strip=True) for h in soup.select("h1, h2, h3")[:12])
        body = " ".join(soup.stripped_strings)
        text = re.sub(r"\s+", " ", " ".join((title, description, headings, body))).strip()
        if text:
            safe_source = urlparse(page_url)._replace(query="", fragment="").geturl()
            blocks.append(f"SOURCE {safe_source}\n{text[:4500]}")
            if safe_source not in sources:
                sources.append(safe_source)
    return "\n\n".join(blocks)[:14000], sources[:4]


def _rule_based_classification(evidence: str, sources: list[str]) -> CompanyClassification:
    """Conservative free fallback based on company-site and encyclopedia evidence."""
    text = re.sub(r"\s+", " ", evidence.lower())
    patterns: dict[str, tuple[tuple[str, int], ...]] = {
        # Require an actual services-firm signal. Generic mentions of "services"
        # or business customers are not enough to override a product company.
        "Services": (
            (r"professional services (?:firm|network|company|organization)", 7),
            (r"(?:information technology|it) services (?:provider|company|firm)", 7),
            (r"(?:technology|digital) services (?:provider|company|firm)", 6),
            (r"(?:information technology|it) consulting (?:and outsourcing|services|company)?", 7),
            (r"business consulting (?:and|&) (?:technology|digital)", 6),
            (r"audit(?:,| and) consulting|consulting(?:,| and) (?:financial advisory|tax services)|risk management.{0,80}tax services", 7),
            (r"audit (?:and|&) assurance|tax (?:advisory )?services|financial advisory services", 5),
            (r"technology company (?:that )?(?:offers|provides).{0,100}(?:consulting|outsourcing)", 6),
            (r"(?:multinational|global|international) (?:technology|it) company.{0,120}(?:consulting|outsourcing) services", 6),
            (r"(?:management|business|technology|strategy) consulting (?:firm|company|services)", 7),
            (r"consulting and technology services", 7),
            (r"(?:information technology|it) services and consulting", 8),
            (r"(?:multinational|global|international) (?:information technology|it) services", 6),
            (r"business process outsourcing|bpo provider", 6),
            (r"staffing (?:agency|firm|company)|recruitment (?:agency|firm|company)", 6),
            (r"law firm|accounting firm|advertising agency|marketing agency|design agency", 6),
            (r"professional services", 4), (r"management consulting", 5),
            (r"consulting services", 4), (r"outsourcing services", 4),
            (r"implementation services|managed services", 4),
        ),
        "B2B": (
            (r"business-to-business|business to business|\bb2b\b", 6),
            (r"enterprise (?:software|platform|cloud|customers|clients)", 5),
            (r"software as a service|\bsaas\b", 4),
            (r"cloud-based software (?:company|platform)|enterprise software (?:company|platform)", 6),
            (r"(?:software|technology) platform for businesses|software for (?:enterprise|business) customers", 5),
            (r"customer relationship management|\bcrm\b", 4),
            (r"cloud computing company|cloud software company", 5),
            (r"business management software|software for businesses", 5),
            (r"sells (?:its )?products? to businesses|serves (?:businesses|enterprises|organizations)", 4),
            (r"(?:enterprise|business) (?:ai|data|cloud|software) (?:platform|solutions?)", 5),
            (r"(?:helping|empowering|enabling) (?:companies|businesses|organizations) (?:to|with|run|connect)", 4),
            (r"(?:business|enterprise) customers|for (?:businesses|enterprises|organizations)", 3),
            (r"wholesale supplier|wholesale distributor|reseller program", 4),
            (r"cybersecurity (?:company|platform|software)|data analytics platform", 3),
            (r"for businesses|business customers|corporate clients", 2),
        ),
        "B2C": (
            (r"business-to-consumer|business to consumer|direct-to-consumer|direct to consumer|\bb2c\b", 6),
            (r"(?:online|e-)pharmacy (?:platform|service|company|retailer)|digital pharmacy", 6),
            (r"pharmacy chain|online medicine (?:retailer|marketplace)|sells? medicines? (?:online|directly to consumers)", 5),
            (r"(?:fashion|apparel|clothing) (?:retailer|brand|company|label)|fashion and lifestyle retailer", 5),
            (r"(?:skincare|skin care|beauty|cosmetics) (?:brand|company|products)|direct-to-consumer skincare", 5),
            (r"(?:clothing|fashion|footwear|beauty|cosmetics|furniture|grocery) retailer", 5),
            (r"makeup,? skincare,? fragrance|makeup.{0,80}skincare.{0,80}fragrance", 5),
            (r"beauty (?:and skincare )?products|beauty products.{0,80}(?:makeup|skincare|fragrance)", 5),
            (r"furniture,? home accessories|furniture and home (?:accessories|furnishings)", 5),
            (r"home (?:furnishing|furniture|accessories) (?:store|retailer|products)", 5),
            (r"(?:athletic )?(?:footwear|apparel|sportswear|clothing) (?:and [\w-]+ )?(?:brand|company|corporation)", 5),
            (r"(?:fashion|beauty|cosmetics|furniture|grocery) (?:brand|company|chain|store)", 5),
            (r"consumer electronics|consumer products brand|retail chain", 5),
            (r"(?:music|video|audio) streaming (?:service|platform)|streaming service for consumers", 5),
            (r"video game (?:company|publisher|developer)|consumer video games", 5),
            (r"online retailer|e-commerce retailer|ecommerce retailer", 5),
            (r"sells (?:clothing|shoes|furniture|cosmetics|groceries) directly to consumers", 5),
            (r"retail customers|consumer products|for individual consumers", 3),
            (r"shop now|buy online|for your home|for personal use", 2),
        ),
    }
    hits: dict[str, list[tuple[str, int, str]]] = {}
    for category, rules in patterns.items():
        hits[category] = [
            (pattern, weight, match.group(0))
            for pattern, weight in rules
            if (match := re.search(pattern, text))
        ]
    scores = {category: sum(weight for _, weight, _ in matches) for category, matches in hits.items()}
    strong_signal = {
        category: any(weight >= 4 for _, weight, _ in matches)
        for category, matches in hits.items()
    }
    ranked = sorted(((score, category) for category, score in scores.items()), reverse=True)
    best, category = ranked[0]
    second = ranked[1][0]
    if not sources or best < 3 or best == second or not strong_signal[category]:
        return CompanyClassification(
            category="Unknown", confidence="low",
            reason="Public company evidence did not clearly establish its primary offering or buyers; review manually.",
        )
    confidence: Confidence = "high" if best >= 7 and best - second >= 4 else "medium" if best >= 4 and best > second else "low"
    matched = [phrase for _, _, phrase in hits[category]]
    reason = f"Research evidence says: {', '.join(matched[:3])}."
    return CompanyClassification(category=category, confidence=confidence, reason=reason[:600])


async def _fetch_wikipedia_evidence(company_name: str, website: str = "") -> tuple[str, list[str]]:
    """Use Wikipedia's free public API when official sites omit or block useful text."""
    global _WIKIPEDIA_LAST_REQUEST
    domain = (urlparse(website if "://" in (website or "") else f"https://{website}").hostname or "")
    brand = domain.removeprefix("www.").split(".")[0]
    search_name = re.sub(r"\s*\([^)]*\)", "", company_name).strip()
    search_name = re.sub(
        r"\b(?:private limited|pvt\.?\s*ltd\.?|limited|ltd\.?|incorporated|inc\.?|corporation|corp\.?)\b",
        "", search_name, flags=re.I,
    ).strip()
    query = f'"{search_name or company_name}" company'
    if brand and brand.lower() not in company_name.lower():
        query += f' {brand}'
    cache_key = (company_name.casefold().strip(), brand.casefold())
    cached = _WIKIPEDIA_CACHE.get(cache_key)
    if cached and time.monotonic() - cached[0] < 86400:
        return cached[1], cached[2]
    base = "https://en.wikipedia.org/w/api.php"
    headers = {"User-Agent": "CompanyClassifier/1.0 (public company research; local app)"}
    timeout = httpx.Timeout(7.0, connect=4.0)
    async with _WIKIPEDIA_LOCK:
        # Wikimedia asks automated clients to identify themselves and avoid
        # excessive request rates. Serialize and space requests per process.
        delay = 1.0 - (time.monotonic() - _WIKIPEDIA_LAST_REQUEST)
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            async with httpx.AsyncClient(headers=headers, timeout=timeout, follow_redirects=True) as client:
                response = await client.get(base, params={
                    "action": "query", "format": "json", "generator": "search",
                    "gsrsearch": query, "gsrnamespace": 0, "gsrlimit": 6,
                    "prop": "extracts|pageprops", "explaintext": 1, "exintro": 1,
                    "redirects": 1, "ppprop": "disambiguation",
                })
                _WIKIPEDIA_LAST_REQUEST = time.monotonic()
                if response.status_code == 429:
                    return "", []
                response.raise_for_status()
                page_map = response.json().get("query", {}).get("pages", {})
        except (httpx.HTTPError, ValueError):
            _WIKIPEDIA_LAST_REQUEST = time.monotonic()
            return "", []

    def entity_key(value: str) -> str:
        value = re.sub(r"\s*\([^)]*\)", "", value)
        value = re.sub(
            r"\b(?:private limited|pvt\.?\s*ltd\.?|limited|ltd\.?|incorporated|inc\.?|corporation|corp\.?)\b",
            "", value, flags=re.I,
        )
        return re.sub(r"[^a-z0-9]+", "", value.casefold())

    company_key = entity_key(search_name or company_name)
    domain_key = entity_key(brand)
    candidates: list[tuple[int, str, str]] = []
    for page in page_map.values():
        title = str(page.get("title") or "")
        extract = str(page.get("extract") or "")
        if not extract or "disambiguation" in page.get("pageprops", {}):
            continue
        title_key = entity_key(title)
        rank = int(page.get("index") or 99)
        # Do not accept a result only because it ranked first. That caused
        # unrelated pages to be attributed to 82°E and Van Heusen.
        exact = bool(company_key and title_key == company_key)
        anchored = bool(company_key and (title_key.startswith(company_key) or title_key.endswith(company_key)))
        domain_match = bool(domain_key and (title_key == domain_key or title_key.startswith(domain_key)))
        acronym = search_name.strip()
        acronym_match = bool(
            2 <= len(acronym) <= 5
            and acronym.isalpha()
            and acronym.isupper()
            and re.search(rf"\b{re.escape(acronym)}\b", extract)
        )
        if exact or anchored or domain_match or acronym_match:
            score = (100 if exact else 80 if domain_match else 70 if anchored else 60) - rank
            candidates.append((score, title, extract))
    if not candidates:
        return "", []

    candidates.sort(reverse=True)
    blocks: list[str] = []
    sources: list[str] = []
    for _, title, extract in candidates[:2]:
        source = "https://en.wikipedia.org/wiki/" + quote(title.replace(" ", "_"), safe="()_")
        blocks.append(f"SOURCE {source}\n{re.sub(r'\\s+', ' ', extract)[:4000]}")
        sources.append(source)
    result = ("\n\n".join(blocks), sources)
    _WIKIPEDIA_CACHE[cache_key] = (time.monotonic(), result[0], result[1])
    return result


def _parse_classification(raw: str) -> CompanyClassification:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip(), flags=re.I)
    try:
        payload = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        match = re.search(r"\{.*\}", cleaned, flags=re.S)
        payload = json.loads(match.group(0)) if match else {}
    category = str(payload.get("category", "Unknown")).strip().lower()
    categories = {"b2b": "B2B", "b2c": "B2C", "services": "Services", "unknown": "Unknown"}
    confidence = str(payload.get("confidence", "low")).strip().lower()
    if confidence not in ("high", "medium", "low"):
        confidence = "low"
    return CompanyClassification(
        category=categories.get(category, "Unknown"),
        confidence=confidence,
        reason=str(payload.get("reason") or "Insufficient reliable evidence to classify.").strip()[:600],
    )


async def research_company(company_name: str, website: str = "") -> dict[str, Any]:
    """Research from the supplied official website; Gemini is optional and free-tier only."""
    name = (company_name or "").strip()
    if not name:
        return {"category": "Unknown", "confidence": "low", "reason": "Company name is missing.", "sources": [], "status": "needs_review"}

    evidence, sources = await _fetch_site_evidence(website)
    wiki_evidence, wiki_sources = await _fetch_wikipedia_evidence(name, website)
    evidence = "\n\n".join(part for part in (evidence, wiki_evidence) if part)[:18000]
    sources = list(dict.fromkeys(sources + wiki_sources))[:6]
    if not evidence:
        return {
            "category": "Unknown", "confidence": "low",
            "reason": "Could not retrieve reliable public information for this company; add a working website URL or review manually.",
            "sources": [], "status": "needs_review",
        }

    prompt = (
        f"Classify {name}'s primary business model from the supplied researched page excerpts.\n"
        "Use the company website as the strongest source. Encyclopedia summaries are secondary context;"
        " do not treat them as official company claims. Services means the primary offering is delivered"
        " labor or expertise such as consulting, staffing, outsourcing, agencies, or implementation."
        " B2B means the primary buyers are organizations and the main offer is a product or platform;"
        " B2C means the primary buyers are individual consumers. A company can serve both; choose the"
        " dominant model supported by evidence. Do not classify from company name, industry mentions,"
        " or customer examples alone. If evidence does not establish the primary offer and buyer, return"
        " Unknown with low confidence. Return JSON with category, confidence, and a short reason.\n\n"
        f"Research excerpts (each starts with its source URL):\n{evidence}"
    )

    global _GEMINI_UNAVAILABLE_REASON
    if GEMINI_API_KEY and not _GEMINI_UNAVAILABLE_REASON:
        client = genai.Client(api_key=GEMINI_API_KEY)
        try:
            response = await client.aio.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
                config=genai_types.GenerateContentConfig(
                    system_instruction="Be conservative and cite only facts present in the supplied text.",
                    response_mime_type="application/json",
                    response_schema=CompanyClassification,
                    temperature=0.0,
                    max_output_tokens=180,
                ),
            )
            classification = _parse_classification(response.text or "")
            needs_review = classification.category == "Unknown" or classification.confidence == "low"
            return {
                "category": classification.category,
                "confidence": classification.confidence,
                "reason": classification.reason,
                "sources": sources,
                "status": "needs_review" if needs_review else "done",
            }
        except Exception as exc:
            # A missing/invalid free-tier key or exhausted quota must not stop the job.
            error = str(exc)
            if "401" in error or "UNAUTHENTICATED" in error:
                _GEMINI_UNAVAILABLE_REASON = "Gemini API key is invalid; local evidence rules were used."
            elif "429" in error or "RESOURCE_EXHAUSTED" in error:
                _GEMINI_UNAVAILABLE_REASON = "Gemini free-tier quota is unavailable; local evidence rules were used."
        finally:
            await client.aio.aclose()

    classification = _rule_based_classification(evidence, sources)
    needs_review = classification.category == "Unknown" or classification.confidence == "low"
    reason = classification.reason
    if _GEMINI_UNAVAILABLE_REASON:
        reason += f" {_GEMINI_UNAVAILABLE_REASON}"
    return {
        "category": classification.category,
        "confidence": classification.confidence,
        "reason": reason[:600],
        "sources": sources,
        "status": "needs_review" if needs_review else "done",
    }
