"""Split numbered Telegram collections without importing Telegram clients."""
import re
from collections.abc import Sequence
from dataclasses import dataclass

from part_tg_monitor.filtering import extract_contact, extract_emails, extract_urls


@dataclass(frozen=True)
class DigestPart:
    index: int
    text: str
    urls: tuple[str, ...]


_MARKER = re.compile(r"^(?:(\d+)(?:\ufe0f?\u20e3|[.)](?=\s|$)|\s+-(?=\s|$))|🔟)(?=\s|$)")


def split_digest(text: str, links: Sequence[tuple[int, int, str]] = ()) -> list[DigestPart]:
    """Split at markers and remove targetless trailing paragraphs from the last block."""
    lines = text.splitlines(keepends=True)
    markers = []
    offset = 0
    for line in lines:
        match = _MARKER.match(line)
        if match:
            markers.append((offset, int(match.group(1) or 10)))
        offset += len(line)
    if len(markers) < 2 or [number for _, number in markers] != list(range(1, len(markers) + 1)):
        return []
    # Telegram offsets count UTF-16 code units, including surrogate pairs.
    boundaries = {0: 0}
    units = 0
    for i, char in enumerate(text):
        units += len(char.encode('utf-16-le')) // 2
        boundaries[units] = i + 1
    parts = []
    targets = []

    def links_in(start, end):
        return tuple(dict.fromkeys(url for off, length, url in sorted(links, key=lambda link: link[0])
                                   if url and off in boundaries and off + length in boundaries
                                   and start <= boundaries[off] < boundaries[off + length] <= end))

    def apply_targets(block, urls):
        contact = extract_contact(block) or ''
        # Phone numbers alone are not digest apply targets.
        contacts = [item.strip().lower() for item in contact.split(',') if item.strip().startswith('@')]
        return {value.lower() for value in (*extract_urls(block), *extract_emails(block), *urls, *contacts)}

    for i, (start, number) in enumerate(markers):
        end = markers[i + 1][0] if i + 1 < len(markers) else len(text)
        if i == len(markers) - 1:
            separators = list(re.finditer(r'\r?\n[ \t]*\r?\n', text[start:end]))
            for separator in reversed(separators):
                paragraph_start = start + separator.end()
                if apply_targets(text[paragraph_start:end], links_in(paragraph_start, end)):
                    break
                end = start + separator.start()
        urls = links_in(start, end)
        block = _MARKER.sub('', text[start:end], count=1).strip()
        found = apply_targets(block, urls)
        if not found:
            return []
        parts.append(DigestPart(number, block, urls))
        targets.append(found)
    return parts if len(set.union(*targets)) > 1 else []
