import os

from core import letter_cv


def test_cache_keeps_only_latest_version_per_path(tmp_path):
    letter_cv._CACHE.clear()
    f = tmp_path / "cv.txt"
    for i, text in enumerate(("первая версия резюме " * 5, "вторая версия резюме " * 5, "третья версия резюме " * 5)):
        f.write_text(text, encoding="utf-8")
        os.utime(f, ns=(1_000_000_000 * (i + 1), 1_000_000_000 * (i + 1)))
        assert letter_cv._read_cached(f) == text.strip()
    assert len(letter_cv._CACHE) == 1


def test_generate_requires_mask_and_leaks():
    import inspect

    from core import letter_gen
    params = inspect.signature(letter_gen.generate).parameters
    assert params["mask"].default is inspect.Parameter.empty and params["leaks"].default is inspect.Parameter.empty
