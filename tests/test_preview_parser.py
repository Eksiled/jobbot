from datetime import datetime
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.fetch_channel_preview import _views, fetch_preview, main, parse_preview_html


def test_preview_fixture():
    html = (Path(__file__).parent / "fixtures" / "tme_preview_sample.html").read_text(encoding="utf-8")
    posts = parse_preview_html(html)
    assert [post["id"] for post in posts] == [f"runello_rus_hr/{n}" for n in (4242, 4243, 4244)]
    assert [post["link"] for post in posts] == [f"t.me/runello_rus_hr/{n}" for n in (4242, 4243, 4244)]
    assert [post["views"] for post in posts] == [82, 73, 58]
    assert posts[0]["date"] == int(datetime.fromisoformat("2026-11-04T20:00:35+00:00").timestamp())
    assert "FinTech" in posts[0]["text"] and "Recruitment" in posts[0]["text"]


def test_preview_views_and_message_boundaries():
    html = '''<div data-post="channel/1" class="message">
      <div class="extra tgme_widget_message_text">A &amp; B<br><b>next</b></div>
      <span class="extra tgme_widget_message_views">1.2K</span></div>
      <div class="message" data-post="channel/2">
      <span class="tgme_widget_message_views extra">3M</span></div>'''
    posts = parse_preview_html(html)
    assert [post["views"] for post in posts] == [1200, 3000000]
    assert [post["text"] for post in posts] == ["A & B\nnext", ""]
    assert [post["date"] for post in posts] == [None, None]


def test_views_rounding_and_invalid_values():
    assert _views("1.001K") == 1001
    assert _views("garbage") is None
    assert _views("9" * 400) is None


def test_fetch_preview_handles_incomplete_read(caplog):
    with patch("scripts.fetch_channel_preview.urlopen") as urlopen:
        response = urlopen.return_value.__enter__.return_value
        response.status = 200  # иначе fetch_preview выходит на проверке статуса до read()
        response.read.side_effect = IncompleteRead(b"partial")
        assert fetch_preview("channel") is None
    assert "@channel" in caplog.text


def test_main_continues_after_channel_error(tmp_path, caplog):
    output = tmp_path / "preview.jsonl"
    args = ["preview", "--usernames", "broken,working", "--delay-seconds", "0,0", "--out", str(output)]
    html = '<div data-post="working/1"><div class="tgme_widget_message_text">OK</div></div>'
    with patch("sys.argv", args), patch(
        "scripts.fetch_channel_preview.fetch_preview", side_effect=[RuntimeError("broken"), html]
    ):
        main()
    assert "working/1" in output.read_text(encoding="utf-8")
    assert "@broken" in caplog.text


@pytest.mark.parametrize("existing", [False, True])
def test_main_zero_posts_preserves_output(tmp_path, caplog, existing):
    output = tmp_path / "preview.jsonl"
    if existing:
        output.write_text("previous\n", encoding="utf-8")
    args = ["preview", "--usernames", "empty", "--out", str(output)]
    with patch("sys.argv", args), patch("scripts.fetch_channel_preview.fetch_preview", return_value=None):
        main()
    assert output.exists() == existing
    if existing:
        assert output.read_text(encoding="utf-8") == "previous\n"
    assert list(tmp_path.glob(".preview_*.tmp")) == []
    assert "Посты не найдены" in caplog.text
