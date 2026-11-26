"""Jobicy remote jobs feed."""
import random
import time
from datetime import UTC, datetime
from urllib.parse import urlencode

from part_ats.logic import is_fresh, parse_jobicy
from part_ats.sources import get_json


class JobicySource:
    name = 'jobicy'

    def __init__(self, cfg, pause=time.sleep, request=get_json, known=None):
        self.cfg, self.pause, self.request, self.known = cfg, pause, request, known
        self.budget = lambda: True

    def fetch(self, queries):
        result, cursor = [], None
        for page in range(self.cfg.jobicy_max_pages):
            if page:
                self.pause(max(1, random.uniform(*self.cfg.request_pause)))
            params = {'count': self.cfg.jobicy_count}
            if cursor:
                params['cursor'] = cursor
            if not self.budget():
                return result
            payload = self.request('https://jobicy.com/api/v2/remote-jobs?' + urlencode(params))
            jobs = parse_jobicy(payload)
            result.extend(jobs)
            if not payload['jobs']:
                break
            if jobs and all(v.posted_at for v in jobs) and any(not is_fresh(v, self.cfg.max_age_days, datetime.now(UTC)) for v in jobs):
                break
            if jobs and self.known and {v.ext_id for v in jobs} <= self.known([v.ext_id for v in jobs]):
                break
            cursor = payload.get('nextCursor')
            if payload.get('hasMore') is not True or not isinstance(cursor, str) or not cursor:
                break
        return result
