import re


def norm_key(company, title):
    def clean(value):
        value = str(value or '').casefold().replace('ё', 'е')
        return ' '.join(re.sub(r'[^\w\s]', ' ', value).split())
    company, title = clean(company), clean(title)
    return f'{company}\x1f{title}' if company and title else ''
