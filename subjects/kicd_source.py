"""Resolve and extract official KICD curriculum documents for a grade/subject."""

from dataclasses import dataclass
from html.parser import HTMLParser
from io import BytesIO
import re
from urllib.parse import parse_qs, urljoin, urlparse

from django.core.cache import cache
from django.utils import timezone
import requests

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
SOURCE_CACHE_SECONDS = 60 * 60 * 24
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


class _AnchorParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.anchors = []
        self._current = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() != 'a':
            return
        attrs = dict(attrs)
        href = attrs.get('href')
        if href:
            self._current = {'href': href, 'text': []}

    def handle_data(self, data):
        if self._current is not None:
            self._current['text'].append(data)

    def handle_endtag(self, tag):
        if tag.lower() == 'a' and self._current is not None:
            self._current['text'] = ' '.join(' '.join(self._current['text']).split())
            self.anchors.append(self._current)
            self._current = None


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


def _grade_matches_label(grade_name, label):
    normalized_grade = (grade_name or '').casefold()
    normalized_label = (label or '').casefold()
    grade_match = re.search(r'grade\s*(\d+)', normalized_grade)
    if grade_match:
        grade_number = int(grade_match.group(1))
        if grade_number <= 3:
            return bool(re.search(r'grade\s*1\s*(?:-|–|to)\s*3', normalized_label))
        return bool(re.search(rf'grade\s*{grade_number}\b', normalized_label))
    if normalized_grade in {'pp1', 'pre-primary 1', 'pre primary 1'}:
        return bool(re.search(r'(?:pp\s*1|pre[ -]?primary\s*1)', normalized_label))
    if normalized_grade in {'pp2', 'pre-primary 2', 'pre primary 2'}:
        return bool(re.search(r'(?:pp\s*2|pre[ -]?primary\s*2)', normalized_label))
    if normalized_grade == 'play group':
        return 'pre-primary' in normalized_label or 'pp1' in normalized_label
    return False


def _resolve_document_link(subject, index_html, index_url):
    parser = _AnchorParser()
    parser.feed(index_html)
    grade_name = subject.grade_level.name
    aliases = [_normalized(alias) for alias in _subject_aliases(subject)]
    matches = []
    for anchor in parser.anchors:
        title = anchor['text']
        normalized_title = _normalized(title)
        if not title or not _grade_matches_label(grade_name, title):
            continue
        if not any(alias and alias in normalized_title for alias in aliases):
            # Pre-primary libraries can publish one combined design per level.
            if _grade_source_category(grade_name) != 'pre-primary' or not re.search(
                r'curriculum\s+designs?', title, re.IGNORECASE,
            ):
                continue
        link = urljoin(index_url, anchor['href'])
        parsed = urlparse(link)
        if parsed.scheme != 'https' or parsed.hostname not in {
            'kicd.ac.ke', 'www.kicd.ac.ke', 'drive.google.com', 'docs.google.com',
        }:
            continue
        score = max((len(alias) for alias in aliases if alias and alias in normalized_title), default=0)
        matches.append((score, title, link))

    unique = {}
    for score, title, link in matches:
        unique[link] = max(unique.get(link, (0, title)), (score, title), key=lambda item: item[0])
    if not unique:
        raise KICDSourceError(
            f'KICD has no clearly matching curriculum document for {grade_name} {subject.name}. '
            'No AI draft was created.'
        )
    highest = max(value[0] for value in unique.values())
    best = [(title, link) for score, title, link in unique.values() if score == highest]
    if len(best) != 1:
        raise KICDSourceError(
            f'More than one KICD document matches {grade_name} {subject.name}. '
            'The source is ambiguous, so no AI draft was created.'
        )
    return best[0]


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


def get_kicd_curriculum_source(subject):
    """Fetch text only from the grade/subject document linked by the official KICD library."""
    grade_name = subject.grade_level.name
    category = _grade_source_category(grade_name)
    index_url = KICD_INDEX_URLS[category]
    cache_key = f'kicd-curriculum-v1:{subject.grade_level.slug}:{subject.slug}'
    cached = cache.get(cache_key)
    if cached:
        return cached

    index_content, _ = _get_limited_response(
        index_url,
        max_bytes=MAX_INDEX_BYTES,
        allowed_hosts={'kicd.ac.ke', 'www.kicd.ac.ke'},
    )
    index_html = index_content.decode('utf-8', errors='replace')
    title, document_url = _resolve_document_link(subject, index_html, index_url)
    pdf_content, _final_document_url = _download_pdf(document_url)
    source = KICDCurriculumSource(
        title=title,
        index_url=index_url,
        document_url=document_url,
        text=_extract_curriculum_text(pdf_content),
        retrieved_at=timezone.now().isoformat(),
    )
    cache.set(cache_key, source, timeout=SOURCE_CACHE_SECONDS)
    return source
