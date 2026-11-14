from part_onboard import style_state as state

COUNTS = {'work_formal': 1, 'work_informal': 1, 'english': 1}


def test_plan_and_progression():
    draft = state.new_draft(COUNTS, [['английский B2']], 'B1')
    assert draft['plan'] == ['work_formal', 'work_informal', 'english']
    draft = state.accept(draft, 'masked one')
    assert draft['step'] == 'sample'
    draft = state.accept(state.accept(draft, 'masked two'), 'masked three')
    assert draft['step'] == 'generate'
    assert state.trial_languages(draft, 3) == ['ru', 'ru', 'en']
    assert state.check_draft(draft) == draft


def test_english_only_when_level_sufficient():
    draft = state.new_draft(COUNTS, [['английский A2']], 'B1')
    assert 'english' not in draft['plan']
    assert state.trial_languages(draft, 2) == ['ru', 'ru']


def test_attempt_limit_discards_samples():
    draft = state.new_draft(COUNTS, [[]], 'B1')
    draft = state.accept(state.accept(draft, 'one'), 'two')
    draft = state.retry(draft, 2)
    assert draft['attempts'] == 1 and draft['step'] == 'generate'
    draft = state.retry(draft, 2)
    assert draft['attempts'] == 2 and draft['step'] == 'generate'
    draft = state.retry(draft, 2)
    assert draft['samples'] == [] and draft['step'] == 'sample' and draft['attempts'] == 0


def test_corrupt_draft_is_rejected():
    draft = state.new_draft(COUNTS, [[]], 'B1')
    draft['samples'] = [{'slot': 'english', 'text': 'bad'}]
    assert state.check_draft(draft) is None


def test_run_id_is_required_and_unique():
    first = state.new_draft(COUNTS, [[]], 'B1')
    second = state.new_draft(COUNTS, [[]], 'B1')
    assert first['run'] != second['run']
    assert state.check_draft({**first, 'run': 'bad'}) is None


def test_generation_is_validated_and_increments_across_retries():
    draft = state.new_draft(COUNTS, [[]], 'B1')
    assert draft['gen'] == 0
    for invalid in (-1, True, '1', None):
        assert state.check_draft({**draft, 'gen': invalid}) is None
    assert state.check_draft({**draft, 'version': state.VERSION - 1}) is None
    draft = state.accept(state.accept(draft, 'one'), 'two')
    draft = state.review(draft, {})
    assert draft['gen'] == 1
    draft = state.retry(draft, 0)
    draft = state.accept(state.accept(draft, 'one'), 'two')
    draft = state.review(draft, {})
    assert draft['gen'] == 2
    assert state.check_draft(draft) == draft
