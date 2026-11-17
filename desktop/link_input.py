"""Extract share URLs without splitting URL query arguments."""
import re
from urllib.parse import urlsplit, urlunsplit


URL = re.compile(r"https?://[^\s<>\"'，；、|]+", re.I)
HOSTS = ("douyin.com", "iesdouyin.com")
TMALL_HOSTS = ("tmall.com", "tmall.hk", "taobao.com", "tb.cn")


def platform_of(url):
    host = (urlsplit(url).hostname or '').lower()
    return 'tmall' if any(host == h or host.endswith('.' + h) for h in TMALL_HOSTS) else 'douyin'


def parse_links(text):
    # A comma/semicolon inside an URL may be part of its query. Split only
    # when followed by another URL (or outside the URL as trailing punctuation).
    text = re.sub(r"[,;](?=https?://)", "\n", str(text), flags=re.I)
    links, unsupported, seen = [], [], set()
    spans = []
    duplicates = 0
    for match in URL.finditer(text):
        raw = match.group().rstrip(".,;!。！）)]}】")
        spans.append(match.span())
        try:
            parsed = urlsplit(raw)
            host = (parsed.hostname or "").lower()
        except ValueError:
            unsupported.append(raw)
            continue
        if parsed.username or parsed.password or not any(host == h or host.endswith("." + h) for h in HOSTS + TMALL_HOSTS):
            unsupported.append(raw)
            continue
        url = urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, parsed.query, parsed.fragment))
        if url in seen:
            duplicates += 1
        else:
            seen.add(url)
            links.append(url)
    remainder = text
    for start, end in reversed(spans):
        remainder = remainder[:start] + " " + remainder[end:]
    ignored = remainder.strip(" \r\n\t,;，；、|")
    return {"links": links, "unsupported": unsupported, "duplicates": duplicates,
            "ignoredText": ignored[:2000], "count": len(links)}
