"""Neutral, direction-specific profiles for discovery screening."""
import logging

from core.config import Profile
from core.direction import DIRECTION_LABELS, MARKERS, profile_direction

_LOG = logging.getLogger(__name__)
_WARNED: set[tuple[str, ...]] = set()
_WARNED_PROFILES: set[str] = set()
_ROLES = {
    'hr': ['Recruiter', 'Talent Acquisition', 'Sourcer', 'HRBP', 'HR generalist', 'HR manager', 'HRD', 'Compensation and Benefits', 'Learning and Development', 'HR Operations', 'People Operations', 'HRIS'],
    'engineering': ['Software Engineer', 'Backend Developer', 'Frontend Developer', 'DevOps Engineer', 'QA Engineer', 'Mobile Developer'],
    'data': ['Data Scientist', 'Data Analyst', 'Data Engineer', 'Machine Learning Engineer', 'BI Analyst', 'Research Scientist'],
    'product': ['Product Manager', 'Product Owner', 'Project Manager', 'Delivery Manager', 'Program Manager', 'Product Lead'],
    'design': ['Product Designer', 'UX Designer', 'UI Designer', 'Graphic Designer', 'Motion Designer', 'Design Lead'],
    'marketing': ['Marketing Manager', 'Marketer', 'SEO Specialist', 'Media Buyer', 'SMM Manager', 'Growth Manager'],
    'sales': ['Sales Manager', 'Sales Representative', 'Business Development Manager', 'Account Executive', 'Sales Director', 'Sales Consultant'],
    'finance': ['Accountant', 'Financial Analyst', 'Finance Manager', 'Controller', 'Trader', 'Auditor'],
    'support_ops': ['Customer Support Specialist', 'Support Agent', 'Technical Support Specialist', 'Help Desk Analyst', 'Support Manager', 'Support Engineer'],
    'legal': ['Lawyer', 'Legal Counsel', 'Attorney', 'Paralegal', 'Corporate Lawyer', 'Legal Assistant'],
    'content': ['Copywriter', 'Content Writer', 'Content Editor', 'Video Editor', 'Illustrator', 'Scriptwriter'],
    'customer_success': ['Customer Success Manager', 'Client Success Manager', 'Customer Success Specialist', 'Client Success Lead', 'Customer Success Director', 'Customer Success Associate'],
    'security': ['Security Engineer', 'Pentester', 'SOC Analyst', 'AppSec Engineer', 'Security Analyst', 'Security Architect'],
    'ops': ['Operations Manager', 'Office Manager', 'Executive Assistant', 'Personal Assistant', 'Office Administrator', 'Operations Coordinator'],
    'education': ['Teacher', 'Tutor', 'Instructor', 'Instructional Designer', 'Curriculum Developer', 'Education Manager'],
}
_NON_VACANCY = 'Non-vacancy content such as salary surveys or industry news'
NEUTRAL_HR_PROFILE = Profile(
    target_sphere='Any HR or recruiting vacancy, any grade and work format, including mass hiring',
    relevant_examples=_ROLES['hr'],
    reject_examples=['Sales', 'Developer', 'Marketer', 'Designer', 'Accountant', _NON_VACANCY],
    seniority='Any seniority, from entry level to executive',
)


def discovery_directions(app) -> list[str]:
    """Select the distinct directions of all configured profiles."""
    profiles = getattr(app, 'profiles', None) or {'default': app.profile}
    directions = []
    for key, profile in profiles.items():
        direction = profile_direction(profile)
        if direction is None:
            if key not in _WARNED_PROFILES:
                _WARNED_PROFILES.add(key)
                _LOG.warning('No discovery direction for profile %s', key)
        elif direction not in directions:
            directions.append(direction)
    return directions


def neutral_screen_profile(directions: list[str]) -> Profile | None:
    """Build a neutral screening profile for known directions."""
    key = tuple(directions)
    selected = list(dict.fromkeys(direction for direction in key if direction in MARKERS and direction in _ROLES))
    if not selected or len(selected) != len(set(key)):
        if key not in _WARNED:
            _WARNED.add(key)
            if selected:
                _LOG.warning('Unknown discovery screening directions %r; ignoring unknown codes', directions)
            else:
                _LOG.warning('No valid discovery screening directions %r', directions)
    if not selected:
        return None
    if selected == ['hr']:
        return NEUTRAL_HR_PROFILE
    return Profile(
        target_sphere='Any vacancy in ' + ', '.join(DIRECTION_LABELS[d] for d in selected) + ', any grade and work format',
        relevant_examples=[role for direction in selected for role in _ROLES[direction]],
        reject_examples=[role for direction, roles in _ROLES.items()
                         if direction not in selected for role in roles[:2]] + [_NON_VACANCY],
        seniority=NEUTRAL_HR_PROFILE.seniority,
    )
