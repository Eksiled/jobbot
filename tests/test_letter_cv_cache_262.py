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


def test_unchanged_file_is_read_once(tmp_path, monkeypatch):
    letter_cv._CACHE.clear()
    f = tmp_path / "cv.txt"
    f.write_text("резюме про рекрутинг " * 10, encoding="utf-8")
    reads = []
    real = letter_cv.read_cv
    monkeypatch.setattr(letter_cv, "read_cv", lambda p: reads.append(p) or real(p))
    for _ in range(3):
        letter_cv._read_cached(f)
    assert len(reads) == 1


def test_cache_has_a_lock():
    import threading
    assert isinstance(letter_cv._CACHE_LOCK, type(threading.Lock()))
