"""Validate cloud titles using the same width rule as app.title_ai."""
import unicodedata


MAX_TITLE_LENGTH = 60


def title_length(text):
    return sum(2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1 for ch in text)


def processed_title(original, response):
    title = response.get('title') if isinstance(response, dict) else None
    if not isinstance(title, str) or not title.strip():
        raise ValueError('标题处理失败：采集服务返回了空标题')
    title = title.strip()
    length = title_length(title)
    if length > MAX_TITLE_LENGTH or '\n' in title or '\r' in title:
        raise ValueError('标题处理失败：返回标题超长或包含换行，请重试')
    return {'title':title, 'originalTitle':original, 'length':length,
            'original_length':title_length(original), 'max_len':MAX_TITLE_LENGTH,
            'truncated':response.get('truncated') is True,
            'model_used':response.get('model_used') is True,
            'inputTruncated':len(original.strip()) > 500, 'ruleVersion':'cloud-title-60-v1'}
