"""Regression coverage for ChatGPT's labelled fallback message renderer."""

import pytest
from playwright.async_api import async_playwright

from audiagentic.components.providers.adapters.gpt_auto.gpt_auto_cdp import (
    _EXPAND_USER_PROMPT_FN,
    _RETRY_CONVERSATION_LOAD_FN,
    _RETRY_DELIVERY_TIMEOUT_FN,
    _SNAPSHOT_FN,
)
from audiagentic.components.providers.adapters.gpt_auto.prompt_fingerprint import PromptFingerprint


@pytest.mark.asyncio
@pytest.mark.parametrize("editor", ["editable", "textarea"])
@pytest.mark.parametrize("real_banner", [False, True])
@pytest.mark.parametrize("name,phrase", [
    ("conversation-load-failed", "Could not load this ChatGPT conversation"),
    ("network-error-alert", "A network error occurred. Please check your connection and try again."),
    ("stream-cache-expired", "Stream cache expired"),
])
async def test_error_words_in_unsent_input_are_not_provider_failure(editor, real_banner, name, phrase):
    input_html = (
        f'<div contenteditable="true" role="textbox"><pre><code>{phrase}</code></pre></div>'
        if editor == "editable" else f'<textarea>{phrase}</textarea>'
    )
    signal = {"name": name, "scope": "document", "selectors": ["body"],
              "visible": True, "textContainsAny": [phrase]}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            banner = f'<aside role="alert">{phrase}</aside>' if real_banner else ""
            await page.set_content(f'<main>{input_html}</main>{banner}')
            snapshot = await page.evaluate(_SNAPSHOT_FN, [signal])
            assert bool(snapshot["domSignals"].get(name)) is real_banner
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("branches", [1, 2])
async def test_intermediate_unit_identity_requires_one_active_assistant_unit(branches):
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<section data-content-search-turn-key="turn-1">'
                '<div class="block-BQZwFn"><h4 class="sr-only">You said:</h4>'
                '<div data-chatgpt-search-message-ids="user">Prompt</div></div>'
                '<div class="block-BQZwFn"><h4 class="sr-only">ChatGPT said:</h4>'
                '<div data-chatgpt-search-message-ids="thinking">Thinking</div></div>'
                + ''.join(f'<div class="block-BQZwFn"><h4 class="sr-only">ChatGPT said:</h4>'
                    f'<div data-chatgpt-search-message-ids="answer-{i}" '
                    f'data-content-search-unit-key="turn-1:{i}:assistant">Answer</div></div>'
                    for i in range(branches)) + '</section>')
            snapshot = await page.evaluate(_SNAPSHOT_FN, [])
            thinking = next(ref for ref in snapshot["messageRefs"] if ref["messageId"] == "thinking")
            assert thinking["rendererTurnId"] == "turn-1"
            assert thinking["rendererUnitId"] == ("turn-1:0:assistant" if branches == 1 else None)
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_user_fenced_language_attribute_restores_exact_prompt_correlation():
    expected = "Reference\n```python\ndef run():\n    return 1\n```\nReply token"
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<div class="block-BQZwFn"><h4 class="sr-only">You said:</h4>'
                '<div data-chatgpt-search-message-ids="user-code">'
                '<div data-user-message-bubble="true">Reference\n'
                '<pre data-markdown-copy="code-block"><code data-language="python" '
                'data-markdown-copy-content="true">def run():\n    return 1</code></pre>'
                '\nReply token<button>Show less</button></div></div></div>'
            )
            snapshot = await page.evaluate(_SNAPSHOT_FN, [])
            observed = snapshot["messageRefs"][0]["correlationText"]
            assert PromptFingerprint.from_text(expected).matches_text(observed)
            assert not PromptFingerprint.from_text(expected.replace("return 1", "return 2")).matches_text(observed)
            assert not PromptFingerprint.from_text(expected.replace("python", "javascript")).matches_text(observed)
            await page.evaluate("document.querySelector('code').removeAttribute('data-language')")
            missing = await page.evaluate(_SNAPSHOT_FN, [])
            assert not PromptFingerprint.from_text(expected).matches_text(
                missing["messageRefs"][0]["correlationText"]
            )
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_collapsed_exact_user_prompt_expands_and_preserves_fingerprint():
    expected = "Review source\n    def run():\n        return 1\nLast line"
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<div class="block-BQZwFn"><h4 class="sr-only">You said:</h4>'
                '<div data-chatgpt-search-message-ids="exact-user exact-user">'
                '<div data-user-message-bubble="true"><div data-testid="collapsible-user-message-content">'
                'Review source…</div></div></div>'
                '<button aria-expanded="false">Show more</button></div>'
            )
            await page.evaluate("""text => {
              const button = document.querySelector('button');
              button.onclick = () => {
                document.querySelector('[data-testid="collapsible-user-message-content"]').textContent = text;
                button.setAttribute('aria-expanded', 'true'); button.textContent = 'Show less';
              };
              window.focus = () => {throw new Error('prompt expansion must not focus')};
            }""", expected)
            assert await page.evaluate(_EXPAND_USER_PROMPT_FN, {"messageId": "foreign-user"}) is False
            assert await page.evaluate(_EXPAND_USER_PROMPT_FN, {"messageId": "exact-user"}) is True
            assert await page.evaluate(_EXPAND_USER_PROMPT_FN, {"messageId": "exact-user"}) is False
            snapshot = await page.evaluate(_SNAPSHOT_FN, [])
            assert PromptFingerprint.from_text(expected).matches_text(snapshot["messageRefs"][0]["correlationText"])
        finally:
            await browser.close()

# The exact markup captured live 2026-09-27 from a stuck ChatGPT conversation:
# a role="alert" aside with a plain <button>Retry</button> that carries
# neither aria-label nor data-testid.
_LIVE_STREAM_RECOVERY_TIMEOUT_ALERT_HTML = """
<aside role="alert" class="text-danger">
  <div>ChatGPT stream recovery polling timed out</div>
  <button type="button" class="rounded-full border-default">Retry</button>
</aside>
"""

_DELIVERY_TIMEOUT_RETRY_SIGNAL = dict(
    name="delivery-timeout-retry",
    scope="document",
    selectors=[
        'button[data-testid="regenerate-thread-error-button"]',
        'button[aria-label="Retry"]',
        'button[data-testid*="regenerate"][data-testid*="error"]',
    ],
    visible=True,
    textContainsAny=["retry"],
)

# The current renderer's plain-text Retry control has neither aria-label nor
# data-testid, so it is identified by its alert's own known message text
# instead of by button attributes -- see gpt-auto-defaults.yaml. Matching by
# an exact known phrase (rather than the generic `[role="alert"] button` +
# substring "retry" first attempted) avoids firing on an unrelated alert
# whose own Retry-ish button would otherwise permanently consume the
# turn's one-shot retry attempt before the real control is ever found.
_DELIVERY_TIMEOUT_ALERT_SIGNAL = dict(
    name="delivery-timeout-alert",
    scope="document",
    selectors=['[role="alert"]'],
    visible=True,
    textContainsAny=["stream recovery polling timed out"],
)

_CONVERSATION_LOAD_FAILED_SIGNAL = dict(
    name="conversation-load-failed",
    scope="document",
    selectors=["body"],
    visible=True,
    textContainsAny=[
        "Could not load this ChatGPT conversation",
        "Could not load this ChatGPT conversation.",
    ],
)

_STREAM_CACHE_EXPIRED_SIGNAL = dict(
    name="stream-cache-expired",
    scope="document",
    selectors=["body"],
    visible=True,
    textContainsAny=["Stream cache expired"],
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "Could not load this ChatGPT conversation",
        "Could not load this ChatGPT conversation.",
    ],
)
async def test_conversation_load_failure_matches_current_and_legacy_renderer_text(message):
    """The live error page currently drops the trailing period."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(f"<body>{message}<button>Retry</button></body>")
            snapshot = await page.evaluate(_SNAPSHOT_FN, [_CONVERSATION_LOAD_FAILED_SIGNAL])
            assert snapshot["domSignals"]["conversation-load-failed"]
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_document_stream_cache_error_ignores_text_inside_conversation_messages():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<div class="block-BQZwFn"><h4 class="sr-only">You said:</h4>'
                '<div class="group/user-message">Stream cache expired</div></div>'
            )
            quoted = await page.evaluate(_SNAPSHOT_FN, [_STREAM_CACHE_EXPIRED_SIGNAL])
            assert not quoted["domSignals"]["stream-cache-expired"]

            await page.set_content('<div class="provider-error">Stream cache expired</div>')
            provider_error = await page.evaluate(_SNAPSHOT_FN, [_STREAM_CACHE_EXPIRED_SIGNAL])
            assert provider_error["domSignals"]["stream-cache-expired"]
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_sibling_action_bar_is_bound_to_latest_response():
    signals = [
        dict(name='completion-control', scope='latest-assistant-turn', selectors=['button[aria-label="Copy"]'], visible=True),
        dict(name='more-actions-menu', scope='latest-assistant-turn', selectors=['button[aria-label="More actions"]'], visible=True),
    ]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('''<div id="turn"><div>
              <div class="block-BQZwFn"><h4 class="sr-only">You said:</h4><div data-user-message-bubble="true">prompt</div></div>
              <div class="block-BQZwFn"><h4 class="sr-only">ChatGPT said:</h4><p>answer</p></div>
              </div><div class="turn-action-controls"><button aria-label="Copy">Copy</button>
              <button aria-label="More actions">More</button></div></div>''')
            complete = await page.evaluate(_SNAPSHOT_FN, signals)
            assert complete['terminalWitnessAssistantId'] == complete['latestAssistantId']
            assert complete['domSignals']['more-actions-menu']
            await page.evaluate('''document.body.insertAdjacentHTML('beforeend',
              '<div class="block-BQZwFn"><h4 class="sr-only">You said:</h4><div data-user-message-bubble="true">next</div></div><div class="block-BQZwFn">Thinking</div>')''')
            waiting = await page.evaluate(_SNAPSHOT_FN, signals)
            assert waiting['terminalWitnessAssistantId'] is None
            assert not waiting['domSignals']['more-actions-menu']
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_outer_turn_action_bar_is_bound_to_latest_response():
    """The live renderer may put the assistant bar above the message block.

    The user prompt has its own Copy message bar, so completion controls must
    be selected from the assistant's ancestor turn wrapper rather than with a
    document-wide selector.
    """
    signals = [
        dict(name='completion-control', scope='latest-assistant-turn', selectors=['button[aria-label="Copy"]', 'button[aria-label="Copy message"]'], visible=True),
        dict(name='more-actions-menu', scope='latest-assistant-turn', selectors=['button[aria-label="More actions"]'], visible=True),
    ]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('''
              <div class="turn-shell">
                <div class="message-list">
                  <div class="block-BQZwFn"><h4 class="sr-only">You said:</h4>
                    <div class="group/user-message">prompt</div>
                    <div class="turn-action-controls"><button aria-label="Copy message">Copy</button></div>
                  </div>
                  <div class="block-BQZwFn"><h4 class="sr-only">ChatGPT said:</h4>
                    <div>answer</div>
                  </div>
                </div>
                <div class="group flex flex-col">
                  <div class="turn-action-controls"><button aria-label="Copy">Copy</button>
                    <button aria-label="More actions">More</button></div>
                </div>
              </div>''')
            complete = await page.evaluate(_SNAPSHOT_FN, signals)
            assert complete['domSignals']['completion-control']
            assert complete['domSignals']['more-actions-menu']
            assert complete['terminalWitnessAssistantId'] == complete['latestAssistantId']
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_current_renderer_turn_root_includes_sibling_completion_bar():
    """The current renderer puts controls outside the labelled block."""
    signals = [
        dict(name='completion-control', scope='latest-assistant-turn', selectors=['button[aria-label="Copy message"]'], visible=True),
        dict(name='more-actions-menu', scope='latest-assistant-turn', selectors=['button[aria-label="More actions"]'], visible=True),
    ]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('''
              <div data-turn-key="prompt-id">
                <div data-content-search-turn-key="fallback-turn-0">
                  <div class="block-BQZwFn"><h4 class="sr-only">You said:</h4>
                    <div data-user-message-bubble="true">prompt</div>
                    <button aria-label="Copy message">Copy</button>
                  </div>
                  <div class="block-BQZwFn"><h4 class="sr-only">ChatGPT said:</h4>
                    <p>answer</p>
                  </div>
                </div>
                <div class="assistant-actions">
                  <button aria-label="Copy message">Copy</button>
                  <button aria-label="More actions">More</button>
                </div>
              </div>''')
            snapshot = await page.evaluate(_SNAPSHOT_FN, signals)
            assert snapshot['domSignals']['completion-control']
            assert snapshot['domSignals']['more-actions-menu']
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_response_complete_status_is_bound_to_latest_assistant():
    """Current ChatGPT can expose only the aria-live completion status."""
    signals = [
        dict(
            name="response-complete-status",
            scope="document",
            selectors=['span[role="status"]'],
            visible=True,
            textContainsAny=["Response complete"],
        ),
    ]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('''
              <div data-message-author-role="user" data-message-id="u1">prompt</div>
              <div data-message-author-role="assistant" data-message-id="a1">answer</div>
              <span class="sr-only" role="status" aria-live="polite">Response complete</span>
            ''')
            snapshot = await page.evaluate(_SNAPSHOT_FN, signals)
            assert snapshot["domSignals"]["response-complete-status"]
            assert snapshot["terminalWitnessAssistantId"] == "a1"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_activity_observer_captures_interior_changes_but_not_shimmer():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<div data-message-author-role="user" data-message-id="u1">prompt</div>'
                '<div class="agent-turn">'
                + ''.join(f'<div id="n{i}">AAA</div>' for i in range(600))
                + '</div>'
            )
            before = await page.evaluate(_SNAPSHOT_FN, [])
            await page.evaluate("document.querySelector('#n300').textContent = 'BBB'")
            after = await page.evaluate(_SNAPSHOT_FN, [])
            assert after['domActivityOwnerPromptMessageId'] == 'u1'
            assert after['domActivityDigest'] != before['domActivityDigest']
            await page.evaluate("document.querySelector('#n300').className = 'shimmer-active'")
            animation = await page.evaluate(_SNAPSHOT_FN, [])
            assert animation['domActivityDigest'] == after['domActivityDigest']
            await page.evaluate("document.querySelector('#n300').className = 'progress-active'")
            meaningful_class = await page.evaluate(_SNAPSHOT_FN, [])
            assert meaningful_class['domActivityDigest'] != animation['domActivityDigest']
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_activity_revision_tracks_reverted_changes_and_rebinds_only_current_root():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<div data-message-author-role="user" data-message-id="u1">one</div>'
                '<div id="old" class="agent-turn"><span id="text">AAA</span></div>')
            before = await page.evaluate(_SNAPSHOT_FN, [])
            await page.evaluate("const n=document.querySelector('#text').firstChild; n.nodeValue='BBB'; n.nodeValue='AAA'")
            reverted = await page.evaluate(_SNAPSHOT_FN, [])
            assert reverted['domActivityDigest'] != before['domActivityDigest']
            await page.evaluate("document.querySelector('#old').insertAdjacentHTML('beforeend','<span hidden id=hidden>noise</span>')")
            hidden = await page.evaluate(_SNAPSHOT_FN, [])
            assert hidden['domActivityDigest'] == reverted['domActivityDigest']
            await page.evaluate("document.querySelector('#hidden').remove()")
            assert (await page.evaluate(_SNAPSHOT_FN, []))['domActivityDigest'] == hidden['domActivityDigest']
            await page.evaluate('''document.body.insertAdjacentHTML('beforeend',
              '<div data-message-author-role="user" data-message-id="u2">two</div><div id="current" class="agent-turn">working</div>')''')
            current = await page.evaluate(_SNAPSHOT_FN, [])
            assert current['domActivityOwnerPromptMessageId'] == 'u2'
            await page.evaluate("document.querySelector('#old').textContent='old changed'")
            old_changed = await page.evaluate(_SNAPSHOT_FN, [])
            assert old_changed['domActivityDigest'] == current['domActivityDigest']
            await page.evaluate("document.querySelector('#current').setAttribute('aria-busy','true')")
            assert (await page.evaluate(_SNAPSHOT_FN, []))['domActivityDigest'] != current['domActivityDigest']
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_unlabelled_fallback_activity_block_still_renews_dom_activity():
    """Visible work can precede both role nodes and fallback labels."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<div class="block-BQZwFn">'
                '<div role="status" style="display:block;width:40px;height:20px">'
                'Inspecting commit metadata</div></div>'
            )
            before = await page.evaluate(_SNAPSHOT_FN, [])
            assert before["userCount"] == 0
            assert before["assistantCount"] == 0
            assert before["domActivityDigest"]
            assert before["domActivityOwnerPromptMessageId"] is None

            await page.locator('[role="status"]').evaluate(
                "node => node.textContent = 'Reviewed lifecycle paths'"
            )
            after = await page.evaluate(_SNAPSHOT_FN, [])
            assert after["domActivityDigest"] != before["domActivityDigest"]
            assert after["domActivityOwnerPromptMessageId"] is None
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous", [False, True])
async def test_current_turn_wrapper_activity_is_owned_by_its_contained_prompt(ambiguous) -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('''
                <div data-turn-key="old-user"><div data-content-search-turn-key="old-turn">
                  <div class="block-BQZwFn"><h4 class="sr-only">You said:</h4>
                    <div data-chatgpt-search-message-ids="old-user" data-user-message-bubble="true">old prompt</div></div>
                  <div class="block-BQZwFn"><h4 class="sr-only">ChatGPT said:</h4>old answer</div>
                </div></div>
                <div data-turn-key="current-user"><div data-content-search-turn-key="current-turn">
                  <div class="block-BQZwFn"><h4 class="sr-only">You said:</h4>
                    <div data-chatgpt-search-message-ids="current-user" data-user-message-bubble="true">current prompt</div></div>
                  <div class="block-BQZwFn"><div id="work" role="status">Checking identity matching</div></div>
                </div></div>''')
            if ambiguous:
                await page.locator('[data-content-search-turn-key="current-turn"]').evaluate('''node => node.insertAdjacentHTML('afterbegin',
                    '<div class="block-BQZwFn"><h4 class="sr-only">You said:</h4><div data-chatgpt-search-message-ids="other-user" data-user-message-bubble="true">other prompt</div></div>')''')
            before = await page.evaluate(_SNAPSHOT_FN, [])
            assert before["latestUserId"] == "current-user"
            expected_owner = None if ambiguous else "current-user"
            assert before["domActivityOwnerPromptMessageId"] == expected_owner
            await page.locator("#work").evaluate("node => node.textContent = 'Reviewed more code'")
            after = await page.evaluate(_SNAPSHOT_FN, [])
            assert after["domActivityOwnerPromptMessageId"] == expected_owner
            assert after["domActivityDigest"] != before["domActivityDigest"]
            await page.locator('[data-turn-key="old-user"] .block-BQZwFn').last.evaluate("node => node.textContent = 'historical update'")
            historical = await page.evaluate(_SNAPSHOT_FN, [])
            assert historical["domActivityDigest"] == after["domActivityDigest"]
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_structural_activity_owner_accepts_character_data_target() -> None:
    # Exercise the actual private helper with a Text node, not a rewritten
    # attribution implementation, so future MutationObserver callers stay safe.
    helper = _SNAPSHOT_FN.split("  const structuralActivityOwnerFor = node => {", 1)[1].split("  const ownerPromptFor = node => {", 1)[0]
    probe = """() => {
      const progressUserEntries = [{el: document.querySelector('#user'), messageId: 'current-user'}];
      const structuralActivityOwnerFor = node => {""" + helper + """
      return structuralActivityOwnerFor(document.querySelector('#work').firstChild);
    }"""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<div data-turn-key="current-user"><div id="user">prompt</div><div id="work">thinking</div></div>')
            assert await page.evaluate(probe) == "current-user"
            await page.locator("#work").evaluate("node => node.firstChild.nodeValue = 'streamed text'")
            assert await page.evaluate(probe) == "current-user"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_snapshot_preserves_paragraphs_and_ignores_collapsed_marker() -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-user-message-bubble="true">
                    <div class="MarkdownRoot-rZKhxa">
                      <p>first paragraph</p>
                      <p>second paragraph</p>
                      <span aria-hidden="true" class="block">…</span>
                      <button>Show more</button>
                    </div>
                  </div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div>finished answer</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["userCount"] == 1
            assert snapshot["assistantCount"] == 1
            assert snapshot["latestUserId"] == "fallback-user-0"
            assert snapshot["latestAssistantId"] == "fallback-assistant-0"
            assert snapshot["messageRefs"][0]["correlationText"] == (
                "first paragraph\nsecond paragraph"
            )
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_live_thinking_block_owns_activity_after_latest_prompt() -> None:
    """A pre-assistant fallback block must not reuse the previous turn."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-user-message-bubble="true">old prompt</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div>old answer</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-user-message-bubble="true">new prompt</div>
                </div>
                <div class="block-BQZwFn">
                  <div role="status" style="display:block;width:40px;height:20px">Thinking</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["latestUserId"] == "fallback-user-1"
            assert snapshot["domActivityOwnerPromptMessageId"] == "fallback-user-1"
            assert snapshot["latestAssistantText"] == "old answer"
            assert snapshot["terminalWitnessAssistantId"] is None
            assert snapshot["progressBlocks"][0]["ownerPromptMessageId"] == "fallback-user-1"
            assert snapshot["progressBlocks"][0]["kind"] == "dom-status"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_pre_prompt_activity_block_owns_live_activity_with_stop_control() -> None:
    """The live renderer may place its unlabelled activity block before the prompt."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <div class="summary-lK7Lpm" style="display:block;width:40px;height:20px">
                    Inspected GPT Auto adapter files, diffs, and configuration logic
                  </div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-user-message-bubble="true">current prompt</div>
                </div>
                <button aria-label="Stop" style="display:block;width:40px;height:20px">Stop</button>
                """
            )

            before = await page.evaluate(_SNAPSHOT_FN, [])
            assert before["latestUserId"] == "fallback-user-0"
            # Stop proves only conversation-level liveness.  The first
            # pre-prompt observation cannot prove that this block belongs to
            # the current prompt.
            assert before["domActivityOwnerPromptMessageId"] is None
            assert not before["progressBlocks"]

            await page.locator(".summary-lK7Lpm").evaluate(
                "node => node.textContent = 'Evaluated recovery evidence'"
            )
            after = await page.evaluate(_SNAPSHOT_FN, [])
            assert after["domActivityDigest"] != before["domActivityDigest"]
            assert after["domActivityOwnerPromptMessageId"] == "fallback-user-0"
            assert after["progressBlocks"]
            assert after["progressBlocks"][0]["ownerPromptMessageId"] == "fallback-user-0"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_real_message_id_read_from_descendant_carrier() -> None:
    """The real ChatGPT UUID lives on a descendant, not the block or the
    dead `[data-user-message-bubble="true"]` selector; it must be used."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div class="group/user-message" data-chatgpt-search-message-ids="real-user-uuid">prompt</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div data-chatgpt-search-message-ids="real-assistant-uuid">answer</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["latestUserId"] == "real-user-uuid"
            assert snapshot["latestAssistantId"] == "real-assistant-uuid"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_ordinal_stays_stable_across_mixed_real_and_synthetic_ids() -> None:
    """The synthetic ordinal must advance for every block of a role, even
    when some blocks resolve a real id -- otherwise a later missing-id
    block can collide with an earlier synthetic id (id reuse across
    distinct messages, not merely a fail-closed miss).

    A no-id -> real-id -> no-id sequence per role is required to actually
    pin this: the prior buggy `realMessageId(block) || fallback-${i++}`
    implementation only advanced the ordinal on the synthetic branch, so it
    would produce fallback-user-1 (not -2) for the third user block here --
    a two-block no-id/real-id sequence cannot distinguish the two
    implementations because there is no third block for the stale ordinal
    to collide into."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div>first prompt, no real id</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div>first answer, no real id</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-chatgpt-search-message-ids="real-user-uuid">second prompt, real id</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div data-chatgpt-search-message-ids="real-assistant-uuid">second answer, real id</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div>third prompt, no real id</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div>third answer, no real id</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            user_ids = [m["messageId"] for m in snapshot["messageRefs"] if m["role"] == "user"]
            assistant_ids = [m["messageId"] for m in snapshot["messageRefs"] if m["role"] == "assistant"]
            assert user_ids == ["fallback-user-0", "real-user-uuid", "fallback-user-2"]
            assert assistant_ids == ["fallback-assistant-0", "real-assistant-uuid", "fallback-assistant-2"]
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_multi_id_carrier_is_ambiguous_and_falls_back_to_synthetic() -> None:
    """A carrier with more than one space-separated id has no proven
    canonical token; scalarizing to the first would let the apparent id
    change across polls, so it must fail closed to the synthetic id."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-chatgpt-search-message-ids="id-a id-b">prompt</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div>answer</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["latestUserId"] == "fallback-user-0"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_delivery_timeout_alert_signal_detects_known_alert_text() -> None:
    """The current renderer's Retry control has no aria-label or
    data-testid, so it cannot be found by delivery-timeout-retry's
    button-attribute selectors; delivery-timeout-alert must detect the
    known alert message text instead."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(_LIVE_STREAM_RECOVERY_TIMEOUT_ALERT_HTML)

            snapshot = await page.evaluate(
                _SNAPSHOT_FN, [_DELIVERY_TIMEOUT_RETRY_SIGNAL, _DELIVERY_TIMEOUT_ALERT_SIGNAL]
            )

            assert snapshot["domSignals"]["delivery-timeout-retry"] is False
            assert snapshot["domSignals"]["delivery-timeout-alert"] is True
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_delivery_timeout_alert_signal_ignores_unrelated_alert_with_retry_button() -> None:
    """An unrelated role="alert" that happens to contain a differently
    meant Retry-labelled button (e.g. "Retry upload") must NOT satisfy
    delivery-timeout-alert: it does not carry the known stream-recovery
    message text, so it must not consume the turn's one-shot retry
    attempt before the real control is ever found. This is the exact
    signal/click divergence an earlier, broader `[role="alert"] button` +
    substring "retry" attempt introduced."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<aside role="alert"><div>Upload failed</div>'
                '<button type="button">Retry upload</button></aside>'
            )

            snapshot = await page.evaluate(
                _SNAPSHOT_FN, [_DELIVERY_TIMEOUT_RETRY_SIGNAL, _DELIVERY_TIMEOUT_ALERT_SIGNAL]
            )

            assert snapshot["domSignals"]["delivery-timeout-retry"] is False
            assert snapshot["domSignals"]["delivery-timeout-alert"] is False
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_retry_conversation_load_clicks_only_exact_provider_retry() -> None:
    """Conversation-load recovery clicks the same-chat Retry control only."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<div class="error-page">Could not load this ChatGPT conversation'
                '<button type="button">Retry</button>'
                '<button type="button">Retry upload</button>'
                '</div>'
            )
            await page.evaluate(
                """for (const button of document.querySelectorAll('button')) {
                    button.addEventListener('click', () => { button.dataset.clicked = 'true'; });
                }"""
            )

            clicked = await page.evaluate(_RETRY_CONVERSATION_LOAD_FN)

            assert clicked is True
            assert await page.evaluate("document.querySelectorAll('button')[0].dataset.clicked") == "true"
            assert await page.evaluate("document.querySelectorAll('button')[1].dataset.clicked") is None
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_retry_conversation_load_finds_nested_generic_renderer_button() -> None:
    """The current renderer nests the conversation Retry in generic divs."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<div role="status">Unable to load history'
                '<button type="button">Retry</button></div>'
                '<div class="flex w-full max-w-xl">'
                '<div>Could not load this ChatGPT conversation'
                '<div><button type="button">Retry</button></div>'
                '</div></div>'
            )
            await page.evaluate(
                """for (const button of document.querySelectorAll('button')) {
                    button.addEventListener('click', () => { button.dataset.clicked = 'true'; });
                }"""
            )

            clicked = await page.evaluate(_RETRY_CONVERSATION_LOAD_FN)

            assert clicked is True
            assert await page.evaluate("document.querySelectorAll('button')[0].dataset.clicked") is None
            assert await page.evaluate("document.querySelectorAll('button')[1].dataset.clicked") == "true"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_retry_conversation_load_ignores_retry_without_load_error() -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<main>Ready</main><button type="button">Retry</button>')
            clicked = await page.evaluate(_RETRY_CONVERSATION_LOAD_FN)
            assert clicked is False
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_retry_conversation_load_rejects_transcript_text_and_ambiguous_buttons() -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<main>Could not load this ChatGPT conversation'
                '<button type="button">Retry</button></main>'
            )
            assert await page.evaluate(_RETRY_CONVERSATION_LOAD_FN) is False
            await page.set_content(
                '<div class="error-page">Could not load this ChatGPT conversation'
                '<button type="button">Retry</button><button type="button">Retry</button></div>'
            )
            assert await page.evaluate(_RETRY_CONVERSATION_LOAD_FN) is False
        finally:
            await browser.close()

@pytest.mark.asyncio
async def test_retry_conversation_load_rejects_renderer_transcript_retry() -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<div class="block-BQZwFn">Could not load this ChatGPT conversation</div>'
                '<div role="alert"><button type="button">Retry</button></div>'
            )
            assert await page.evaluate(_RETRY_CONVERSATION_LOAD_FN) is False
        finally:
            await browser.close()

@pytest.mark.asyncio
async def test_retry_conversation_load_rejects_body_error_with_foreign_alert_retry() -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                'Could not load this ChatGPT conversation'
                '<div role="alert"><button type="button">Retry</button></div>'
            )
            assert await page.evaluate(_RETRY_CONVERSATION_LOAD_FN) is False
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_retry_conversation_load_rejects_bound_path_mismatch() -> None:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<div class="error-page">Could not load this ChatGPT conversation'
                '<button type="button">Retry</button></div>'
            )
            assert await page.evaluate(
                _RETRY_CONVERSATION_LOAD_FN,
                {"expectedPath": "/g/g-p-foreign/c/foreign-conversation"},
            ) is False
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_retry_delivery_timeout_clicks_plain_text_alert_button() -> None:
    """The actual click function (module-level _RETRY_DELIVERY_TIMEOUT_FN,
    the same code retry_delivery_timeout() evaluates) must find and click
    the live-captured plain-text Retry control."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(_LIVE_STREAM_RECOVERY_TIMEOUT_ALERT_HTML)
            await page.evaluate(
                "document.querySelector('button').addEventListener("
                "'click', () => { document.querySelector('button').dataset.clicked = 'true'; })"
            )

            clicked = await page.evaluate(_RETRY_DELIVERY_TIMEOUT_FN)

            assert clicked is True
            assert await page.evaluate("document.querySelector('button').dataset.clicked") == "true"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_retry_delivery_timeout_clicks_resume_stream_unavailable_button() -> None:
    """The current provider wording uses the same request-owned Retry path."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<aside role="alert"><div>Resume stream unavailable</div>'
                '<button type="button">Retry</button></aside>'
            )
            await page.evaluate(
                "document.querySelector('button').addEventListener("
                "'click', () => { document.querySelector('button').dataset.clicked = 'true'; })"
            )

            clicked = await page.evaluate(_RETRY_DELIVERY_TIMEOUT_FN)

            assert clicked is True
            assert await page.evaluate("document.querySelector('button').dataset.clicked") == "true"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_retry_delivery_timeout_never_clicks_a_non_retry_button() -> None:
    """A visible, enabled button in an unrelated role="alert" whose text is
    not exactly "retry" must never be activated."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<aside role="alert"><div>Something went wrong</div>'
                '<button type="button">Dismiss</button></aside>'
            )
            await page.evaluate(
                "document.querySelector('button').addEventListener("
                "'click', () => { document.querySelector('button').dataset.clicked = 'true'; })"
            )

            clicked = await page.evaluate(_RETRY_DELIVERY_TIMEOUT_FN)

            assert clicked is False
            assert await page.evaluate("document.querySelector('button').dataset.clicked") is None
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_retry_delivery_timeout_never_clicks_an_unrelated_alerts_retry_button() -> None:
    """An unrelated alert's own Retry-labelled button (e.g. an upload
    failure's "Retry upload", whose accessible text after normalization is
    not exactly "retry") must never be clicked, and critically: an alert
    that does not carry the known stream-recovery-timeout message text
    must never be scanned for a retry button at all, even if one of its
    buttons happens to have exactly the text "Retry". This is the
    signal/click divergence fix: only the specific known alert is ever a
    candidate scope."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                '<aside role="alert"><div>Upload failed</div>'
                '<button type="button">Retry</button></aside>'
            )
            await page.evaluate(
                "document.querySelector('button').addEventListener("
                "'click', () => { document.querySelector('button').dataset.clicked = 'true'; })"
            )

            clicked = await page.evaluate(_RETRY_DELIVERY_TIMEOUT_FN)

            assert clicked is False
            assert await page.evaluate("document.querySelector('button').dataset.clicked") is None
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_foreign_carrier_does_not_shadow_a_later_owned_carrier() -> None:
    """A first-encountered foreign/nested carrier must not stop the search:
    a later descendant carrier that IS owned by this block must still be
    found and used, not discarded because querySelector found the foreign
    one first."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div class="block-BQZwFn" data-chatgpt-search-message-ids="foreign">nested unrelated block</div>
                  <div data-chatgpt-search-message-ids="real-user-uuid">prompt</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div>answer</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["latestUserId"] == "real-user-uuid"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_two_owned_carriers_with_different_ids_is_ambiguous() -> None:
    """Two carriers both owned by the same block but disagreeing on the id
    must fail closed to the synthetic id, not silently adopt whichever one
    DOM order or querySelector happens to return first."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-chatgpt-search-message-ids="id-a">part one</div>
                  <div data-chatgpt-search-message-ids="id-b">part two</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div>answer</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["latestUserId"] == "fallback-user-0"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_two_owned_carriers_agreeing_on_id_resolve_to_it() -> None:
    """Two carriers owned by the same block that agree on the same id are
    not ambiguous -- the shared id must be used, not discarded."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-chatgpt-search-message-ids="shared-id">part one</div>
                  <div data-chatgpt-search-message-ids="shared-id">part two</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div>answer</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["latestUserId"] == "shared-id"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_current_renderer_units_restore_prompt_and_repeated_assistant_identity() -> None:
    """The current ChatGPT fallback renderer has no legacy role headings.

    Its user UUID is carried by the user block's ancestor, while the
    assistant UUID is repeated in one search-message attribute.  Both must
    remain request-correlatable for completion detection and operator capture.
    """
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <div class="group/user-message" data-chatgpt-search-message-ids="real-user-uuid">
                    <div data-content-search-unit-key="fallback-turn-0:0:user">prompt</div>
                  </div>
                </div>
                <div class="block-BQZwFn">
                  <div data-content-search-unit-key="fallback-turn-0:2:assistant"
                       data-chatgpt-search-message-ids="real-assistant-uuid real-assistant-uuid">
                    <h4 class="sr-only">ChatGPT said:</h4>
                    <div>answer</div>
                  </div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["userCount"] == 1
            assert snapshot["assistantCount"] == 1
            assert snapshot["latestUserId"] == "real-user-uuid"
            assert snapshot["latestAssistantId"] == "real-assistant-uuid"
            assert snapshot["latestUserText"] == "prompt"
            assert snapshot["latestAssistantText"] == "answer"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_deduplicates_same_durable_user_message_after_answer() -> None:
    """A duplicated DOM copy of one provider message is not a later turn.

    The live renderer can append another visible user node with the same
    durable UUID after its answer. Collapse that copy while retaining truly
    distinct later user messages as separate turns.
    """
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-chatgpt-search-message-ids="user-1">prompt</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div data-chatgpt-search-message-ids="assistant-1">answer</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-chatgpt-search-message-ids="user-1">prompt</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["userCount"] == 1
            assert snapshot["assistantCount"] == 1
            assert snapshot["latestUserId"] == "user-1"
            assert [
                (ref["role"], ref["messageId"]) for ref in snapshot["messageRefs"]
            ] == [("user", "user-1"), ("assistant", "assistant-1")]

            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-chatgpt-search-message-ids="user-1">first prompt</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div data-chatgpt-search-message-ids="assistant-1">answer</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-chatgpt-search-message-ids="user-2">second prompt</div>
                </div>
                """
            )

            distinct_turns = await page.evaluate(_SNAPSHOT_FN, [])

            assert distinct_turns["userCount"] == 2
            assert distinct_turns["latestUserId"] == "user-2"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_dedup_precedes_unanswered_prompt_and_terminal_witness() -> None:
    """Duplicate durable nodes must not poison completion state derived earlier.

    Also cover duplicate assistant nodes and a hidden-first/visible-second
    user copy: the visible element is selected, but the logical turn remains
    in its first conversation position and keeps its terminal action bar.
    """
    signals = [
        dict(name='completion-control', scope='latest-assistant-turn', selectors=['button[aria-label="Copy"]'], visible=True),
        dict(name='more-actions-menu', scope='latest-assistant-turn', selectors=['button[aria-label="More actions"]'], visible=True),
    ]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div data-turn-key="turn-1">
                  <div class="block-BQZwFn" style="display:none">
                    <h4 class="sr-only">You said:</h4>
                    <div data-chatgpt-search-message-ids="user-1">hidden copy</div>
                  </div>
                  <div class="block-BQZwFn">
                    <h4 class="sr-only">ChatGPT said:</h4>
                    <div data-chatgpt-search-message-ids="assistant-1">answer</div>
                  </div>
                  <div class="block-BQZwFn">
                    <h4 class="sr-only">You said:</h4>
                    <div data-chatgpt-search-message-ids="user-1">visible copy</div>
                  </div>
                  <div class="block-BQZwFn">
                    <h4 class="sr-only">ChatGPT said:</h4>
                    <div data-chatgpt-search-message-ids="assistant-1">answer copy</div>
                  </div>
                  <div class="turn-action-controls">
                    <button aria-label="Copy">Copy</button>
                    <button aria-label="More actions">More</button>
                  </div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, signals)

            assert snapshot["userCount"] == 1
            assert snapshot["assistantCount"] == 1
            assert snapshot["latestUserId"] == "user-1"
            assert snapshot["latestAssistantId"] == "assistant-1"
            assert snapshot["latestUserText"].endswith("visible copy")
            assert "hidden copy" not in snapshot["latestUserText"]
            assert snapshot["terminalWitnessAssistantId"] == "assistant-1"
            assert snapshot["domSignals"]["completion-control"] is True
            assert snapshot["domSignals"]["more-actions-menu"] is True
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_does_not_deduplicate_synthetic_message_ids() -> None:
    """Without durable provider IDs, identical text is not message identity."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4><div>same answer</div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4><div>same answer</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["assistantCount"] == 2
            assert [
                ref["messageId"] for ref in snapshot["messageRefs"]
            ] == ["fallback-assistant-0", "fallback-assistant-1"]
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_unlabelled_wrapper_does_not_adopt_a_nested_blocks_label() -> None:
    """An unlabelled outer `.block-BQZwFn` wrapping a labelled nested block
    must not adopt the nested block's h4 label -- that would turn one
    semantic message into two messageEntries (the outer wrapper plus the
    inner block), inflating userCount and shifting every later ordinal."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  wrapper, no label of its own
                  <div class="block-BQZwFn" data-chatgpt-search-message-ids="u1">
                    <h4 class="sr-only">You said:</h4>
                    <div>prompt</div>
                  </div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div>answer</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["userCount"] == 1
            assert snapshot["latestUserId"] == "u1"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_real_user_id_propagates_to_activity_ownership() -> None:
    """A real user id must propagate through to domActivityOwnerPromptMessageId
    and progressBlocks ownership exactly like a synthetic id does -- the
    scoping in _scope_response_snapshot()/turn.py compares raw message ids,
    so a real id must not be treated differently from a fallback-user-N id
    by that comparison."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div data-chatgpt-search-message-ids="real-u">prompt</div>
                </div>
                <div class="block-BQZwFn">
                  <div role="status" style="display:block;width:40px;height:20px">Thinking</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["latestUserId"] == "real-u"
            assert snapshot["domActivityOwnerPromptMessageId"] == "real-u"
            assert snapshot["progressBlocks"][0]["ownerPromptMessageId"] == "real-u"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_real_assistant_id_binds_terminal_witness() -> None:
    """A real assistant id must satisfy the same sibling-action-bar terminal
    witness binding a synthetic fallback-assistant-N id does."""
    signals = [
        dict(name='completion-control', scope='latest-assistant-turn', selectors=['button[aria-label="Copy"]'], visible=True),
        dict(name='more-actions-menu', scope='latest-assistant-turn', selectors=['button[aria-label="More actions"]'], visible=True),
    ]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """<div id="turn"><div>
                  <div class="block-BQZwFn"><h4 class="sr-only">You said:</h4>
                    <div data-chatgpt-search-message-ids="real-u">prompt</div></div>
                  <div class="block-BQZwFn"><h4 class="sr-only">ChatGPT said:</h4>
                    <div data-chatgpt-search-message-ids="real-a"><p>answer</p></div></div>
                  </div><div class="turn-action-controls"><button aria-label="Copy">Copy</button>
                  <button aria-label="More actions">More</button></div></div>"""
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, signals)

            assert snapshot["latestAssistantId"] == "real-a"
            assert snapshot["terminalWitnessAssistantId"] == "real-a"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_reverse_dom_order_uses_visual_conversation_order() -> None:
    """A newest-first DOM must not make a completed response look unanswered."""
    signals = [
        dict(name='completion-control', scope='latest-assistant-turn', selectors=['button[aria-label="Copy"]'], visible=True),
        dict(name='more-actions-menu', scope='latest-assistant-turn', selectors=['button[aria-label="More actions"]'], visible=True),
    ]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """<div id="turn"><div style="display:flex;flex-direction:column-reverse">
                  <div class="block-BQZwFn"><h4 class="sr-only">ChatGPT said:</h4>
                    <div data-chatgpt-search-message-ids="real-a"><p>answer</p></div></div>
                  <div class="block-BQZwFn"><h4 class="sr-only">You said:</h4>
                    <div data-user-message-bubble="true"
                         data-chatgpt-search-message-ids="real-u">prompt</div></div>
                  </div><div class="turn-action-controls"><button aria-label="Copy">Copy</button>
                  <button aria-label="More actions">More</button></div></div>"""
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, signals)

            assert [ref["role"] for ref in snapshot["messageRefs"]] == ["user", "assistant"]
            assert snapshot["latestUserId"] == "real-u"
            assert snapshot["latestAssistantId"] == "real-a"
            assert snapshot["terminalWitnessAssistantId"] == "real-a"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_shared_turn_key_beats_zero_geometry_dom_order() -> None:
    """A provider-paired completed turn is authoritative without layout."""
    signals = [
        dict(name='completion-control', scope='latest-assistant-turn', selectors=['button[aria-label="Copy"]'], visible=True),
        dict(name='more-actions-menu', scope='latest-assistant-turn', selectors=['button[aria-label="More actions"]'], visible=True),
    ]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """<div id="turn"><div>
                  <div class="block-BQZwFn" data-content-search-turn-key="provider-turn-1">
                    <h4 class="sr-only">ChatGPT said:</h4>
                    <div data-chatgpt-search-message-ids="real-a"><p>answer</p></div></div>
                  <div class="block-BQZwFn" data-content-search-turn-key="provider-turn-1">
                    <h4 class="sr-only">You said:</h4>
                    <div data-user-message-bubble="true"
                         data-chatgpt-search-message-ids="real-u">prompt</div></div>
                  </div><div class="turn-action-controls"><button aria-label="Copy">Copy</button>
                  <button aria-label="More actions">More</button></div></div>"""
            )
            await page.evaluate(
                """document.querySelectorAll('.block-BQZwFn').forEach(
                  block => block.getBoundingClientRect = () => ({
                    top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0
                  })
                )"""
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, signals)

            assert [ref["role"] for ref in snapshot["messageRefs"]] == ["user", "assistant"]
            assert snapshot["latestUserId"] == "real-u"
            assert snapshot["latestAssistantId"] == "real-a"
            assert snapshot["terminalWitnessAssistantId"] == "real-a"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_fallback_nested_block_carrier_is_foreign_and_falls_back_to_synthetic() -> None:
    """A `data-chatgpt-search-message-ids` carrier whose nearest
    `.block-BQZwFn` ancestor is a different (nested) block belongs to that
    other semantic message, not this one, and must not be adopted."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div class="block-BQZwFn">
                  <h4 class="sr-only">You said:</h4>
                  <div>outer prompt wrapper
                    <div class="block-BQZwFn" data-chatgpt-search-message-ids="nested-foreign-id">
                      nested unrelated block
                    </div>
                  </div>
                </div>
                <div class="block-BQZwFn">
                  <h4 class="sr-only">ChatGPT said:</h4>
                  <div>answer</div>
                </div>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["latestUserId"] == "fallback-user-0"
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("block_class", ["block-BQZwFn", "BQZwFn7g", "renamed-9xQ", ""])
async def test_message_blocks_are_found_whatever_the_wrapper_class_is_called(block_class) -> None:
    """The wrapper class is a build hash that ChatGPT has already renamed once.

    Blocks are discovered from the "You said:" / "ChatGPT said:" headings they
    own, so a renamed - or entirely missing - class must not blind the snapshot.
    """
    cls = f' class="{block_class}"' if block_class else ""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                f"""
                <main><div data-turn-key="t1"><div data-content-search-turn-key="t1">
                  <div{cls}><h4 class="sr-only" data-conversation-role="user">You said:</h4>
                    <div data-user-message-bubble="true" data-chatgpt-search-message-ids="real-user-uuid">prompt</div></div>
                  <div{cls}><div>working</div></div>
                  <div{cls}><h4 class="sr-only" data-conversation-role="assistant">ChatGPT said:</h4>
                    <div data-chatgpt-search-message-ids="real-assistant-uuid real-assistant-uuid">answer</div></div>
                </div></div></main>
                """
            )

            snapshot = await page.evaluate(_SNAPSHOT_FN, [])

            assert snapshot["userCount"] == 1
            assert snapshot["assistantCount"] == 1
            assert snapshot["latestUserId"] == "real-user-uuid"
            assert snapshot["latestAssistantId"] == "real-assistant-uuid"
            assert snapshot["latestUserText"] == "prompt"
            assert snapshot["latestAssistantText"] == "answer"
        finally:
            await browser.close()
