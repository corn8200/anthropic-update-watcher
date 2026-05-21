import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import render_email


def test_committed_ten_release_fixture_renders_under_gateway_target():
    fixture = Path(__file__).parent / "fixtures" / "ten-release-digest.json"
    digest = json.loads(fixture.read_text())

    html = render_email.render(digest)

    assert len(html) <= 190_000
    assert "Field notes from the watcher" in html


def test_oversized_digest_is_capped_and_keeps_valid_shell():
    digest = []
    long_desc = " ".join(["Prompt caching, Claude Code, and MCP update details."] * 180)
    for release_index in range(10):
        changes = []
        for change_index in range(90):
            changes.append(
                {
                    "type": "new_feature" if change_index % 9 == 0 else "enhancement",
                    "title": f"Change {release_index}-{change_index}",
                    "description": long_desc,
                    "usage_for_john": long_desc if change_index % 11 == 0 else "",
                }
            )
        digest.append(
            {
                "update": {
                    "source": f"https://docs.anthropic.com/source-{release_index}",
                    "version": f"release-{release_index}",
                    "url": f"https://docs.anthropic.com/release-{release_index}",
                },
                "plan": {
                    "summary": "Large release note payload.",
                    "new_features": changes[:30],
                    "enhancements": changes[30:75],
                    "bug_fixes": changes[75:],
                },
            }
        )

    html = render_email.render_html(digest)

    assert len(html) <= render_email.EMAIL_HTML_TARGET_CHARS
    assert "Digest detail was trimmed" in html
    assert html.endswith("</body></html>")


if __name__ == "__main__":
    test_committed_ten_release_fixture_renders_under_gateway_target()
    test_oversized_digest_is_capped_and_keeps_valid_shell()
    print("render_email tests ok")
