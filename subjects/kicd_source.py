"""Resolve and extract official KICD curriculum documents for a grade/subject."""

from dataclasses import dataclass
from io import BytesIO
import json
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlparse

from django.utils import timezone
import requests

from core.ai.client import OpenAIClient
from core.ai.exceptions import AIServiceError
from .curriculum_import import CurriculumImportError

KICD_INDEX_URLS = {
    'pre-primary': 'https://kicd.ac.ke/cbc-materials/pre-primary/',
    'lower-primary': 'https://kicd.ac.ke/cbc-materials/lower-primary/',
    'upper-primary': 'https://kicd.ac.ke/cbc-materials/curriculum-designs/upper-primary-designs/',
    'junior-school': 'https://kicd.ac.ke/cbc-materials/curriculum-designs/junior-school-designs/',
    'senior-school': 'https://kicd.ac.ke/cbc-materials/curriculum-designs/senior-school-designs/',
}
MAX_INDEX_BYTES = 5 * 1024 * 1024
MAX_PDF_BYTES = 35 * 1024 * 1024
MAX_SOURCE_TEXT_CHARS = 180_000
REQUEST_HEADERS = {
    'User-Agent': 'SomaSmartCurriculumSync/1.0 (+https://somasmartassments.com)',
    'Accept': 'text/html,application/pdf,application/octet-stream;q=0.9,*/*;q=0.5',
}


class KICDSourceError(CurriculumImportError):
    """Raised when an official matching KICD source cannot be retrieved safely."""


@dataclass(frozen=True)
class KICDCurriculumSource:
    title: str
    index_url: str
    document_url: str
    text: str
    retrieved_at: str

    def metadata(self):
        return {
            'title': self.title,
            'index_url': self.index_url,
            'document_url': self.document_url,
            'retrieved_at': self.retrieved_at,
            'publisher': 'Kenya Institute of Curriculum Development (KICD)',
        }


class _HrefParser(HTMLParser):
    """Collect links from the official KICD library page, regardless of link text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == 'a':
            href = dict(attrs).get('href')
            if href:
                self.hrefs.append(href)


def _normalized(value):
    return re.sub(r'[^a-z0-9]+', '', (value or '').casefold())


def _grade_source_category(grade_name):
    normalized = _normalized(grade_name)
    if normalized in {'playgroup', 'pp1', 'pp2', 'preprimary1', 'preprimary2'}:
        return 'pre-primary'
    match = re.search(r'grade\s*(\d+)', (grade_name or '').casefold())
    if not match:
        raise KICDSourceError(f'No KICD curriculum library mapping is available for {grade_name}.')
    grade = int(match.group(1))
    if grade <= 3:
        return 'lower-primary'
    if grade <= 6:
        return 'upper-primary'
    if grade <= 9:
        return 'junior-school'
    if grade <= 12:
        return 'senior-school'
    raise KICDSourceError(f'No KICD curriculum library mapping is available for {grade_name}.')


def _subject_aliases(subject):
    name = subject.name.strip()
    aliases = [name]
    normalized = _normalized(name)
    known = {
        'cre': ['Christian Religious Education'],
        'christianreligiouseducation': ['Christian Religious Education', 'CRE'],
        'hre': ['Hindu Religious Education'],
        'ire': ['Islamic Religious Education'],
        'islamicreligiouseducation': ['Islamic Religious Education', 'IRE'],
        'englishlanguage': ['English', 'English Language'],
        'fasihiyakiswahili': ['Fasihi ya Kiswahili'],
        'ict': ['ICT', 'Information Communication Technology'],
    }
    aliases.extend(known.get(normalized, []))
    if normalized in {'religiouseducation', 'religiousstudies'}:
        aliases.extend([
            'Christian Religious Education',
            'Hindu Religious Education',
            'Islamic Religious Education',
        ])
    return list(dict.fromkeys(alias for alias in aliases if alias))


def _get_limited_response(url, *, max_bytes, allowed_hosts):
    try:
        response = requests.get(
            url,
            headers=REQUEST_HEADERS,
            timeout=(5, 20),
            stream=True,
            allow_redirects=True,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise KICDSourceError('Could not reach the official KICD curriculum source. Please try again later.') from exc
    final_host = urlparse(response.url).hostname
    if final_host not in allowed_hosts:
        response.close()
        raise KICDSourceError('The curriculum document redirected outside the approved KICD source hosts.')
    length = response.headers.get('Content-Length')
    if length and int(length) > max_bytes:
        response.close()
        raise KICDSourceError('The official curriculum document is too large to process safely.')
    content = bytearray()
    try:
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            content.extend(chunk)
            if len(content) > max_bytes:
                raise KICDSourceError('The official curriculum document is too large to process safely.')
    finally:
        response.close()
    return bytes(content), response.url


def _drive_file_id(url):
    parsed = urlparse(url)
    if parsed.hostname not in {'drive.google.com', 'docs.google.com'}:
        return None
    match = re.search(r'/file/d/([A-Za-z0-9_-]+)', parsed.path)
    if match:
        return match.group(1)
    return parse_qs(parsed.query).get('id', [None])[0]


def _download_pdf(url):
    file_id = _drive_file_id(url)
    if not file_id:
        content, final_url = _get_limited_response(
            url,
            max_bytes=MAX_PDF_BYTES,
            allowed_hosts={'kicd.ac.ke', 'www.kicd.ac.ke'},
        )
    else:
        download_url = f'https://drive.google.com/uc?export=download&id={file_id}'
        content, final_url = _get_limited_response(
            download_url,
            max_bytes=MAX_PDF_BYTES,
            allowed_hosts={
                'drive.google.com', 'drive.usercontent.google.com',
                'googleusercontent.com', 'www.google.com',
            },
        )
        if not content.startswith(b'%PDF'):
            confirmation = re.search(rb'name="confirm" value="([^"]+)"', content)
            if confirmation:
                confirmed_url = (
                    f'https://drive.google.com/uc?export=download&id={file_id}'
                    f'&confirm={confirmation.group(1).decode("ascii", "ignore")} '
                ).strip()
                content, final_url = _get_limited_response(
                    confirmed_url,
                    max_bytes=MAX_PDF_BYTES,
                    allowed_hosts={
                        'drive.google.com', 'drive.usercontent.google.com',
                        'googleusercontent.com', 'www.google.com',
                    },
                )
    if not content.startswith(b'%PDF'):
        raise KICDSourceError('The KICD curriculum link did not return a readable PDF document.')
    return content, final_url


def _extract_curriculum_text(pdf_content):
    try:
        from pypdf import PdfReader
        reader = PdfReader(BytesIO(pdf_content), strict=False)
        pages = []
        for page_number, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or '').strip()
            if not text:
                continue
            if re.search(
                r'\b(?:strand|sub[ -]?strand|learning outcomes?|by the end of the sub)\b',
                text,
                re.IGNORECASE,
            ):
                pages.append(f'\n[PDF page {page_number}]\n{text}')
    except ImportError as exc:
        raise KICDSourceError('The PDF text reader is not installed. Install the pypdf dependency.') from exc
    except Exception as exc:
        raise KICDSourceError('Could not extract text from the official KICD curriculum PDF.') from exc
    extracted = '\n'.join(pages).strip()
    if len(extracted) < 400:
        raise KICDSourceError(
            'The official KICD PDF did not yield enough searchable curriculum text. No AI draft was created.'
        )
    if len(extracted) > MAX_SOURCE_TEXT_CHARS:
        raise KICDSourceError(
            'The official KICD design is too large to process in one review draft. '
            'No AI-only substitute was used.'
        )
    return extracted


def _find_official_document(subject, index_url):
    """Use OpenAI web search on every sync to locate the exact official KICD PDF."""
    grade_name = subject.grade_level.name
    aliases = ', '.join(_subject_aliases(subject))
    prompt = (
        'Find the official KICD curriculum design PDF for this exact Kenyan CBC learning area. '
        'Search the official KICD curriculum library page, open the matching grade section, and follow its own PDF link. '
        'Do not use teachers blogs, exam sites, publishers, or other third-party copies. '
        'Return only JSON with keys title, document_url, and evidence_url. '
        'document_url must be the exact official PDF/Drive URL linked by KICD. '
        'evidence_url must be the official KICD library page that lists or links to that PDF. '
        'If you cannot verify both URLs from search results, return empty strings for both URLs.\n'
        f'Grade: {grade_name}\nSubject: {subject.name}\nSubject name aliases: {aliases}\n'
        f'Expected official KICD library page: {index_url}'
    )
    try:
        response_text, cited_sources = OpenAIClient(max_tokens=1200).web_search(
            system_prompt=(
                'You are a source locator. You must use web search for every request. '
                'Search the web, but use only the Kenya Institute of Curriculum Development (KICD) official library as evidence. '
                'A file hosted on Google Drive is acceptable only when the official KICD page links to it. '
                'Never guess a URL. Return only the requested JSON object.'
            ),
            user_prompt=prompt,
            max_output_tokens=1200,
        )
    except AIServiceError as exc:
        raise KICDSourceError(
            f'OpenAI web search could not find the official KICD source for {grade_name} {subject.name}: {exc}'
        ) from exc

    try:
        json_text = response_text.strip()
        if json_text.startswith('```'):
            json_text = re.sub(r'^```(?:json)?\s*|\s*```$', '', json_text, flags=re.IGNORECASE)
        result = json.loads(json_text)
    except json.JSONDecodeError as exc:
        raise KICDSourceError('OpenAI web search returned an invalid KICD source result.') from exc
    if not isinstance(result, dict):
        raise KICDSourceError('OpenAI web search returned an invalid KICD source result.')

    title = str(result.get('title') or '').strip()
    document_url = str(result.get('document_url') or '').strip()
    evidence_url = str(result.get('evidence_url') or '').strip()
    doc = urlparse(document_url)
    evidence = urlparse(evidence_url)
    valid_doc_host = doc.scheme == 'https' and doc.hostname in {
        'kicd.ac.ke', 'www.kicd.ac.ke', 'drive.google.com', 'docs.google.com',
    }
    cited_urls = {item['url'] for item in cited_sources}
    canonical_cited_urls = {_canonical_url(url) for url in cited_urls}
    cited_doc_ids = {
        _drive_file_id(url) for url in cited_urls if _drive_file_id(url)
    }
    doc_is_cited = document_url in cited_urls or bool(
        _drive_file_id(document_url) and _drive_file_id(document_url) in cited_doc_ids
    )
    doc_is_officially_linked = _official_page_links_document(index_url, document_url)
    evidence_is_cited = _canonical_url(evidence_url) in canonical_cited_urls
    official_evidence = (
        evidence.scheme == 'https'
        and evidence.hostname in {'kicd.ac.ke', 'www.kicd.ac.ke'}
    )
    verification_failures = []
    if not title:
        verification_failures.append('document title missing')
    if not valid_doc_host:
        verification_failures.append('PDF is not hosted on an approved KICD/Drive domain')
    if not doc_is_cited and not doc_is_officially_linked:
        verification_failures.append('PDF URL is neither cited nor linked from the official KICD page')
    if not official_evidence:
        verification_failures.append('KICD evidence URL is not on the official domain')
    elif not evidence_is_cited:
        verification_failures.append('KICD evidence page is not present in OpenAI search citations')
    if verification_failures:
        raise KICDSourceError(
            f'OpenAI web search could not verify an official KICD PDF for {grade_name} {subject.name} '
            f'({"; ".join(verification_failures)}).'
        )
    return title, document_url


def _canonical_url(value):
    parsed = urlparse(value)
    return (parsed.scheme.casefold(), (parsed.hostname or '').casefold(), parsed.path.rstrip('/') or '/')


def _official_page_links_document(index_url, document_url):
    """Confirm the official KICD page itself links to the search-selected PDF."""
    index_bytes, _ = _get_limited_response(
        index_url,
        max_bytes=MAX_INDEX_BYTES,
        allowed_hosts={'kicd.ac.ke', 'www.kicd.ac.ke'},
    )
    parser = _HrefParser()
    parser.feed(index_bytes.decode('utf-8', errors='replace'))
    document_id = _drive_file_id(document_url)
    for href in parser.hrefs:
        link = urljoin(index_url, href)
        if _canonical_url(link) == _canonical_url(document_url):
            return True
        if document_id and _drive_file_id(link) == document_id:
            return True
    return False


def _validate_pdf_identity(pdf_content, subject):
    """Reject a linked PDF unless its text identifies the requested grade and subject."""
    try:
        from pypdf import PdfReader
        reader = PdfReader(BytesIO(pdf_content), strict=False)
        text = ' '.join((page.extract_text() or '') for page in reader.pages[:6])
    except Exception as exc:
        raise KICDSourceError('Could not verify the grade and subject in the KICD PDF.') from exc

    grade_match = re.search(r'grade\s*(\d+)', subject.grade_level.name, re.IGNORECASE)
    if not grade_match:
        # Early-years designs may not use numeric grade labels on their cover.
        return
    normalized_text = _normalized(text)
    grade_key = f'grade{grade_match.group(1)}'
    subject_keys = [_normalized(alias) for alias in _subject_aliases(subject)]
    if grade_key not in normalized_text or not any(key and key in normalized_text for key in subject_keys):
        raise KICDSourceError(
            f'The linked PDF does not identify the requested {subject.grade_level.name} {subject.name} curriculum.'
        )


def get_kicd_curriculum_source(subject, document_url=None):
    """Download the supplied KICD PDF, or use web search for callers without a URL."""
    grade_name = subject.grade_level.name
    category = _grade_source_category(grade_name)
    index_url = KICD_INDEX_URLS[category]
    if document_url:
        document_url = document_url.strip()
        parsed = urlparse(document_url)
        if parsed.scheme != 'https' or parsed.hostname not in {
            'kicd.ac.ke', 'www.kicd.ac.ke', 'drive.google.com', 'docs.google.com',
        }:
            raise KICDSourceError(
                'Paste a direct HTTPS PDF URL from kicd.ac.ke or a Google Drive link published by KICD.'
            )
        title = f'{grade_name} {subject.name} KICD curriculum design (provided URL)'
    else:
        title, document_url = _find_official_document(subject, index_url)
    pdf_content, _final_document_url = _download_pdf(document_url)
    _validate_pdf_identity(pdf_content, subject)
    source = KICDCurriculumSource(
        title=title,
        index_url=index_url,
        document_url=document_url,
        text=_extract_curriculum_text(pdf_content),
        retrieved_at=timezone.now().isoformat(),
    )
    return source
