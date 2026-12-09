"""The extraction JS, run against the DOM Teams actually ships.

Every other test in this area feeds Python dicts to Python functions, which
proves the plumbing and nothing about the one part that talks to Teams. That gap
is not theoretical: the first version of `_MESSAGE_JS` looked for `<time
datetime=...>` and `[data-tid="message-timestamp"]`, both of which are perfectly
reasonable and neither of which exists in this Teams build. Every message came
back with no time, and the code around it worked flawlessly on the nothing it
was given.

What Teams really does — read off the live DOM, not guessed — is put the send
time in the id of the message content div:

    <div id="content-1786525691522">Bro, assigned this defect to you…</div>

Thirteen digits of epoch milliseconds. So the fixture below is a reduction of a
real captured message row, and these tests run the real script in a real browser
against it. If Teams changes that shape the tests fail here, loudly, instead of
in six months when he asks what someone said last night.
"""

from __future__ import annotations

import datetime as dt

import pytest
import pytest_asyncio

from app import teams_bridge

pytestmark = pytest.mark.asyncio


def _row(content_id: str, author: str, text: str, extra: str = "") -> str:
    """One message row, shaped like the real thing."""
    return f"""
    <div data-tid="chat-pane-item" data-person-mri="8:orgid:abc" {extra}>
      <span data-tid="message-author-name">{author}</span>
      <div data-tid="messageBodyContent" id="{content_id}">{text}</div>
    </div>
    """


PAGE = "<html><body>" + _row(
    "content-1786525691522", "Alex Kumar",
    "Bro, assigned this defect to you") + "</body></html>"


@pytest_asyncio.fixture
async def browser():
    """A real Chromium. Skips rather than fails where browsers aren't installed."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:                                  # pragma: no cover
        pytest.skip("playwright not installed")
    pw = await async_playwright().start()
    try:
        b = await pw.chromium.launch(headless=True)
    except Exception as exc:                             # pragma: no cover
        await pw.stop()
        pytest.skip(f"no chromium available: {exc}")
    page = await b.new_page()
    yield page
    await b.close()
    await pw.stop()


async def _extract(page, html):
    await page.set_content(html)
    return await page.evaluate(teams_bridge._MESSAGE_JS, 0)


async def test_the_send_time_is_read_out_of_the_content_id(browser):
    """The whole point. 1786525691522ms is a real captured message time."""
    got = await _extract(browser, PAGE)
    assert len(got) == 1
    assert got[0]["sender"] == "Alex Kumar"
    assert got[0]["iso"], "no timestamp extracted — the reported bug, exactly"

    when = dt.datetime.fromtimestamp(teams_bridge._to_epoch(got[0]["iso"]))
    assert (when.year, when.month, when.day) == (2026, 8, 12)


async def test_a_time_element_still_wins_where_teams_ships_one(browser):
    """Other Teams builds do have <time>; supporting both is the point of the chain."""
    html = """<html><body>
      <div data-tid="chat-pane-item">
        <span data-tid="message-author-name">Casey</span>
        <time datetime="2026-08-11T21:14:00.000Z">9:14 PM</time>
        <div data-tid="messageBodyContent" id="content-1786525691522">hi</div>
      </div></body></html>"""
    got = await _extract(browser, html)
    assert got[0]["iso"].startswith("2026-08-11T21:14")


async def test_a_message_with_no_usable_time_reports_none_rather_than_guessing(browser):
    """A wrong time silently reassigns a message to the wrong evening."""
    html = """<html><body>
      <div data-tid="chat-pane-item">
        <span data-tid="message-author-name">Casey</span>
        <div data-tid="messageBodyContent">no id at all</div>
      </div></body></html>"""
    got = await _extract(browser, html)
    assert got[0]["iso"] == ""
    assert teams_bridge._to_epoch(got[0]["iso"]) is None


async def test_a_thirteen_digit_id_that_is_not_a_time_is_rejected(browser):
    """Plenty of ids are thirteen digits long without being milliseconds."""
    html = """<html><body>
      <div data-tid="chat-pane-item">
        <span data-tid="message-author-name">Casey</span>
        <div data-tid="messageBodyContent" id="content-1000000000000">x</div>
      </div></body></html>"""
    got = await _extract(browser, html)
    # 1e12 ms is 2001 — long before Teams existed, so it is not a send time.
    assert got[0]["iso"] == ""


async def test_messages_come_back_in_thread_order(browser):
    html = "<html><body>" + _row("content-1786525691522", "V", "first") \
         + _row("content-1786525891522", "A", "second") + "</body></html>"
    got = await _extract(browser, html)
    assert [m["text"] for m in got] == ["first", "second"]


async def test_one_row_yields_one_message_not_two(browser):
    """The selector matches two nodes per message; without dedupe every line doubles."""
    got = await _extract(browser, PAGE)
    assert len(got) == 1


async def test_the_limit_takes_the_most_recent(browser):
    html = "<html><body>" + "".join(
        _row(f"content-17865256915{i:02d}", "V", f"m{i}") for i in range(5)) + "</body></html>"
    await browser.set_content(html)
    got = await browser.evaluate(teams_bridge._MESSAGE_JS, 2)
    assert [m["text"] for m in got] == ["m3", "m4"]


async def test_an_empty_message_is_skipped(browser):
    """Reactions and system rows render as empty bodies."""
    html = "<html><body>" + _row("content-1786525691522", "V", "") \
         + _row("content-1786525891522", "A", "real") + "</body></html>"
    got = await _extract(browser, html)
    assert [m["text"] for m in got] == ["real"]


async def test_a_message_from_arun_has_no_author_element(browser):
    """Teams omits the author on your own messages; 'me' is the honest label."""
    html = """<html><body>
      <div data-tid="chat-pane-item">
        <div data-tid="messageBodyContent" id="content-1786525691522">mine</div>
      </div></body></html>"""
    got = await _extract(browser, html)
    assert got[0]["sender"] == "me"


async def test_the_scroll_script_finds_a_scrollable_pane(browser):
    """Scrollback is what reaches last night; it needs the right container."""
    html = """<html><body>
      <div data-tid="message-pane-list-viewport"
           style="height:100px;overflow:auto">
        <div style="height:5000px">tall</div>
      </div></body></html>"""
    await browser.set_content(html)
    assert await browser.evaluate(teams_bridge._SCROLL_JS) is True


async def test_the_scroll_script_reports_when_there_is_nothing_to_scroll(browser):
    """So read_history stops instead of spinning against an unmoving pane."""
    await browser.set_content("<html><body><div>short</div></body></html>")
    assert await browser.evaluate(teams_bridge._SCROLL_JS) is False


# --- the attach menu (9 Dec) ------------------------------------------------------

_ATTACH_MENU = """
<div role="menu">
  <div role="menuitem">upload-notes.xlsx</div>
  <div role="menuitem">Example tracker.xlsx</div>
  <div role="menuitem">Browse Teams and channels</div>
  <div role="menuitem" id="up">Upload from device</div>
</div>
<button data-tid="newMessageCommands-more-options" aria-label="More options">+</button>
"""


async def test_the_upload_option_is_found_whatever_teams_calls_it(browser):
    """The attach menu lists recent files first; the upload item's wording
    changed and nothing matched, so the chooser never opened. A recent file
    with 'upload' in its name must never be the one clicked."""
    await browser.set_content(_ATTACH_MENU)
    hit = None
    for sel in teams_bridge._UPLOAD_FROM_DEVICE:
        el = await browser.query_selector(sel)
        if el:
            hit = el
            break
    assert hit is not None
    assert await hit.get_attribute("id") == "up"


async def test_a_failed_attach_reports_the_menu_first(browser):
    await browser.set_content(_ATTACH_MENU)
    seen = await browser.evaluate(teams_bridge._ATTACH_SEEN_JS)
    assert seen.startswith("menu: ")
    assert "Upload from device" in seen and "More options" in seen


_COMPOSER = """
<div data-tid="ckeditor"><div contenteditable="true" role="textbox" id="box"></div></div>
<div id="tray"></div>
<button id="pick">Upload from this device</button>
<script>
  document.getElementById('box').addEventListener('drop', e => {
    e.preventDefault();
    for (const f of e.dataTransfer.files) {
      const d = document.createElement('div'); d.textContent = f.name + ' ' + f.size;
      document.getElementById('tray').appendChild(d);
    }
  });
  document.getElementById('pick').addEventListener('click', async () => {
    const [h] = await window.showOpenFilePicker();
    const f = await h.getFile();
    const d = document.createElement('div'); d.textContent = 'picked ' + f.name;
    document.getElementById('tray').appendChild(d);
  });
</script>
"""


async def test_a_file_dropped_on_the_composer_arrives_whole(browser, tmp_path):
    pdf = tmp_path / "plan-1.pdf"
    pdf.write_bytes(b"%PDF-1.4 example")
    await browser.set_content(_COMPOSER)
    before = await teams_bridge._counts(browser, ["plan-1.pdf"])
    assert await teams_bridge._drop(browser, [str(pdf)], before)
    assert await teams_bridge._uploaded(browser, ["plan-1.pdf"], 3, before)
    assert "plan-1.pdf 16" in await browser.inner_text("#tray")


async def test_the_new_picker_is_answered_through_a_chooser_playwright_sees(browser, tmp_path):
    pdf = tmp_path / "plan-2.pdf"
    pdf.write_bytes(b"%PDF-1.4 example")
    await browser.set_content(_COMPOSER)
    await browser.evaluate(teams_bridge._PICKER_SHIM_JS)
    async with browser.expect_file_chooser(timeout=3000) as fc:
        await browser.click("#pick")
    await (await fc.value).set_files([str(pdf)])
    await browser.wait_for_function("document.getElementById('tray').innerText.includes('picked plan-2.pdf')",
                                    timeout=3000)


async def test_a_name_already_in_the_chat_is_not_proof_of_an_upload(browser, tmp_path):
    """9 Dec: the same file sent earlier passed the old check at once and the
    message went with no file."""
    await browser.set_content('<div>earlier: report-9.pdf</div>' + _COMPOSER.replace(
        "e.preventDefault();", "e.preventDefault(); return;"))
    before = await teams_bridge._counts(browser, ["report-9.pdf"])
    assert before == [1]
    assert not await teams_bridge._uploaded(browser, ["report-9.pdf"], 1.5, before)


async def test_a_drop_lands_where_teams_listens_even_above_the_editor(browser, tmp_path):
    pdf = tmp_path / "plan-3.pdf"
    pdf.write_bytes(b"%PDF-1.4 example")
    await browser.set_content("""
<div id="pane"><div><div data-tid="ckeditor"><div contenteditable="true" role="textbox"></div></div></div></div>
<div id="tray"></div>
<script>
  document.getElementById('pane').addEventListener('drop', e => {
    if (e.target.id !== 'pane') return;        // only a drop ON the pane counts
    e.preventDefault();
    for (const f of e.dataTransfer.files) {
      const d = document.createElement('div'); d.textContent = f.name;
      document.getElementById('tray').appendChild(d);
    }
  });
</script>""")
    before = await teams_bridge._counts(browser, ["plan-3.pdf"])
    where = await teams_bridge._drop(browser, [str(pdf)], before)
    assert where.startswith("div") and "plan-3.pdf" in await browser.inner_text("#tray")
    assert (await browser.inner_text("#tray")).count("plan-3.pdf") == 1, "dropped once, not at every level"


async def test_a_trusted_drop_carries_the_real_file(browser, tmp_path):
    """Teams ignores drops made by page script; Chrome's own input is trusted."""
    pdf = tmp_path / "plan-4.pdf"
    pdf.write_bytes(b"%PDF-1.4 example")
    await browser.set_content("""
<div data-tid="ckeditor"><div contenteditable="true" role="textbox" style="width:400px;height:80px"></div></div>
<div id="tray"></div>
<script>
  const box = document.querySelector('[contenteditable]');
  box.addEventListener('dragover', e => e.preventDefault());
  box.addEventListener('drop', e => {
    e.preventDefault();
    if (!e.isTrusted) return;                   // what this Teams does
    for (const f of e.dataTransfer.files) {
      const d = document.createElement('div'); d.textContent = f.name + ' ' + f.size;
      document.getElementById('tray').appendChild(d);
    }
  });
</script>""")
    before = await teams_bridge._counts(browser, ["plan-4.pdf"])
    where = await teams_bridge._drop(browser, [str(pdf)], before)
    assert where.startswith("trusted")
    assert (await browser.inner_text("#tray")) == "plan-4.pdf 16"
