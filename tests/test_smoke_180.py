from core.config import LinkedInCfg
from scripts import smoke_180


def row(i, loc, posted, delivered=None, title='Recruiter'):
    return {'id': i, 'linkedin_id': str(i), 'company': 'Acme', 'company_slug': 'acme', 'title': title, 'location': loc,
            'posted_at': posted, 'created_at': posted, 'norm_key': f'acme\x1f{title.lower()}', 'status': 'pending',
            'delivered_at': delivered}


def test_analyze_collapses_inside_window_only():
    rows = [row(1, 'Tbilisi', '2026-11-01', 'x'), row(2, 'Yerevan', '2026-11-03', 'x'), row(3, 'Riga', '2026-11-20')]
    res = smoke_180.analyze(rows, LinkedInCfg())
    assert res['collapsed'] == 1 and res['collapsed_delivered'] == 1
    assert [r['id'] for r in res['groups'][0]['dropped']] == [2]
