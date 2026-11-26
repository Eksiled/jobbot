"""Himalayas search feed."""
import random
import time
from datetime import UTC, datetime
from urllib.parse import urlencode

from part_ats.logic import is_fresh, parse_himalayas
from part_ats.sources import get_json


class HimalayasSource:
    name = 'himalayas'

    def __init__(self, cfg, pause=time.sleep, request=get_json):
        self.cfg, self.pause, self.request = cfg, pause, request
        self.budget = lambda: True

    def fetch(self, queries):
        result = []
        requested = False
        for query in queries[:self.cfg.himalayas_max_queries]:
            for page in range(1, self.cfg.himalayas_max_pages + 1):
                if requested:
                    self.pause(random.uniform(*self.cfg.request_pause))
                params = urlencode({'q': query, 'sort': 'recent', 'page': page})
                if not self.budget():
                    return result
                requested = True
                payload = self.request('https://himalayas.app/jobs/api/search?' + params)
                jobs = parse_himalayas(payload)
                result.extend(jobs)
                if not payload['jobs'] or jobs and all(not is_fresh(v, self.cfg.max_age_days, datetime.now(UTC)) for v in jobs):
                    break
        return result
