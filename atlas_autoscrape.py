"""
atlas_autoscrape.py — /auto command backend.

User gives a sequential list of steps, one per line after /auto:

  - Plain label            -> click that single element (as before)
  - Multiple sub-steps, COMMA-separated on one line
                            -> execute EACH in left-to-right order on the
                               same page. Each sub-step is either a click
                               label or an "input:" step (see below), so
                               you can mix them: "input:30,পরবর্তী" types
                               30 then clicks "পরবর্তী". Comma is used
                               (not space) because a single label like
                               "সাধারণ জ্ঞান" itself contains a space.
  - "input:<value>"         -> type <value> into the first visible empty
                               text/number input on the page (e.g. "কয়টা
                               MCQ" field). Does not click anything.
  - "input:<label>=<value>" -> type <value> into the input field that is
                               nearest to/associated with <label> text
                               (use when a page has more than one input).

MULTIPLE RUNS IN ONE COMMAND: separate independent runs with a line
containing only "---". Each run starts fresh from the chorcha.net
homepage, executes its own steps, and produces its own separate CSV —
e.g. picking 3 different sub-topics under the same dropdown parent (which
auto-selects all children on click) as 3 clean single-topic exports
instead of one mixed run.

Before extracting, the final page is polled every ~1s for its MCQ-card
count; once the count is unchanged for 2 consecutive polls (or a max
wait is hit) the page is considered fully loaded, avoiding a partial
extract on slow-loading pages.

This module launches a Playwright browser, restores the chorcha.net login
session from a saved cookie (D1 chorcha_token, set by owner via
/chorchatoken; CHORCHA_TOKEN env var fallback), then executes each
step in order (Subject -> Chapter -> Topic -> ... -> input -> Submit).
After the LAST step of each run, it waits for the page to settle and
returns that run's final page HTML, which is handed to
parse_mhtml_to_mcqs() (atlas_mhtml.py) for direct DOM-based MCQ extraction
— this is far more accurate than screenshot + AI-vision (exact
question/option text/order, correct answer detected from the
orange/green highlighted button, no OCR misreads).

This does NOT do auto-discovery of the menu tree — the user must supply
the exact click path. That keeps it reliable instead of guessing selectors.
"""

import asyncio
import os
import logging
import re
import time
import unicodedata
from io import BytesIO

logger = logging.getLogger(__name__)

CHORCHA_BASE_URL = "https://chorcha.net"
CLICK_TIMEOUT_MS = 15000
SETTLE_WAIT_MS = 1500

# --- Stall guards (2026-12-25 topicwise hang) ---
# Playwright page.evaluate() has NO default timeout: a JS scroll loop on
# an infinite/lazy list (topicwise archive: scrolling grows scrollHeight,
# premium gate after 25 questions) never returned, so step 3/3 hung
# 20+ min with no error (only the 1500s per-run cap would fire).
# Every evaluate/evaluate_handle now goes through a hard wait_for bound,
# every JS scroll loop is iteration+time capped, and progress callbacks
# cannot hang the run either.
EVALUATE_TIMEOUT_S = 45

async def _bounded_evaluate(page, script, arg=None, timeout=EVALUATE_TIMEOUT_S):
    if arg is None:
        return await asyncio.wait_for(page.evaluate(script), timeout=timeout)
    return await asyncio.wait_for(page.evaluate(script, arg), timeout=timeout)

async def _bounded_evaluate_handle(page, script, arg=None, timeout=EVALUATE_TIMEOUT_S):
    if arg is None:
        return await asyncio.wait_for(page.evaluate_handle(script), timeout=timeout)
    return await asyncio.wait_for(page.evaluate_handle(script, arg), timeout=timeout)

async def _safe_progress(progress_cb, *args):
    if not progress_cb:
        return
    try:
        await asyncio.wait_for(progress_cb(*args), timeout=15)
    except AutoScrapeError:
        raise  # /cancel signal must never be swallowed here
    except Exception:
        pass

async def _topicwise_state(page, target):
    """Probe topicwise archive state for `target` subject.
    After a subject count-tab click, Chorcha replaces the subject row
    with a back pill (exact subject name, no count) + chapter pills
    (name + count) and filters questions below. That state = success,
    even though the original "subject (count)" tab no longer exists --
    a retry must NOT search for the subject again and report NOT FOUND.
    """
    try:
        return await _bounded_evaluate(page, """(target) => {
            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
            const wanted = norm(target);
            const esc = wanted.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
            const countRe = new RegExp('^' + esc + '\\s*\\([0-9০-৯]+\\)$');
            const chipRe = /^.+\\s*\\([0-9০-৯]+\\)$/;
            const visible = el => { const r = el.getBoundingClientRect(); const st = getComputedStyle(el);
                return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden'; };
            let backPill = false, countTab = false, chevronBack = false, svgBack = false;
            const chapterChips = [];
            for (const el of document.querySelectorAll('button, a, [role="button"], div, span, li')) {
                if (!visible(el)) continue;
                const t = norm(el.textContent);
                if (!t || t.length > 80) continue;
                if (t === wanted) backPill = true;
                { const r = el.getBoundingClientRect();
                  if (['<','\u2039','\u2190','\u00ab'].includes(t) && r.top < 500 && r.width <= 80) chevronBack = true;
                  if ((el.tagName === 'BUTTON' || el.getAttribute('role') === 'button') && r.top < 500 && r.left < 400
                      && r.width <= 80 && r.height <= 80 && t.length <= 2 && el.querySelector('svg')) svgBack = true; }
                if (countRe.test(t)) countTab = true;
                else if (chipRe.test(t) && !chapterChips.includes(t)) chapterChips.push(t);
            }
            const body = norm(document.body ? document.body.innerText : '');
            const questions = (body.match(/ব্যাখ্যা/g) || []).length;
            return {backPill, chevronBack, svgBack, countTab, chapterChips: chapterChips.slice(0, 20),
                    questions, bodyLen: body.length,
                    selected: (backPill || chevronBack || svgBack) && !countTab && (chapterChips.length > 0 || questions > 0)};
        }""", target, timeout=10)
    except Exception:
        return {"backPill": False, "countTab": False, "chapterChips": [],
                "questions": 0, "bodyLen": 0, "selected": False}


async def _subject_row_present(page):
    """True if >=2 known-subject count pills visible (topicwise subject row)."""
    try:
        return await _bounded_evaluate(page, """() => {
            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
            const subjects = ['বাংলা','English','পদার্থবিজ্ঞান','রসায়ন','রসায়ন','জীববিজ্ঞান','উচ্চতর গণিত','সাধারণ গণিত','সাধারণ জ্ঞান','তথ্য ও যোগাযোগ প্রযুক্তি','মানসিক দক্ষতা'];
            let n = 0; const seen = new Set();
            for (const el of document.querySelectorAll('button, a, [role="button"], div, span, li')) {
                const r = el.getBoundingClientRect();
                if (!r.width || !r.height) continue;
                const t = norm(el.textContent);
                for (const sub of subjects) {
                    if (new RegExp('^' + sub.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&') + '\\s*\\([0-9০-৯]+\\)$').test(t) && !seen.has(sub)) { seen.add(sub); n++; }
                }
            }
            return n >= 2;
        }""", timeout=10)
    except Exception:
        return False



async def _topicwise_pill_debug(page, target):
    """Rect/scroll/viewport/elementFromPoint snapshot for /error debug."""
    try:
        return await _bounded_evaluate(page, """(target) => {
            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
            const wanted = norm(target);
            const esc = wanted.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
            const countRe = new RegExp('^' + esc + '\\s*\\([0-9\u09e6-\u09ef]+\\)$');
            let best = null;
            for (const el of document.querySelectorAll('button, a, [role="button"], div, span, li')) {
                const t = norm(el.textContent);
                if (!countRe.test(t) && t !== wanted) continue;
                const r = el.getBoundingClientRect();
                if (!r.width || !r.height) continue;
                const area = r.width * r.height;
                if (!best || area < best.area) best = {el, area, t};
            }
            if (!best) return {found: false, url: location.href};
            const chain = []; let n = best.el;
            for (let i = 0; i < 6 && n; i++) { chain.push(n.tagName + (n.getAttribute && n.getAttribute('role') ? ':' + n.getAttribute('role') : '')); n = n.parentElement; }
            const r = best.el.getBoundingClientRect();
            const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
            const hit = document.elementFromPoint(cx, cy);
            const scrollers = []; let a = best.el.parentElement;
            while (a) { if (a.scrollWidth > a.clientWidth + 4) scrollers.push({tag: a.tagName, scrollLeft: a.scrollLeft, scrollWidth: a.scrollWidth, clientWidth: a.clientWidth}); a = a.parentElement; }
            return {found: true, text: best.t, tag: best.el.tagName, chain,
                    rect: {left: r.left, top: r.top, right: r.right, bottom: r.bottom, w: r.width, h: r.height},
                    viewport: {w: innerWidth, h: innerHeight}, scrollers,
                    hit: hit ? hit.tagName + ':' + norm(hit.textContent).slice(0, 40) : null,
                    hitIsPill: !!(hit && (hit === best.el || best.el.contains(hit) || hit.contains(best.el))),
                    url: location.href};
        }""", target, timeout=10)
    except Exception as e:
        return {"debugError": str(e)[:200]}

async def _topicwise_pointer_click(page, target):
    """Dispatch full pointer/mouse sequence on innermost matching element
    (and its closest button ancestor) -- some React pills ignore plain
    .click()/mouse at off-screen centre but respond to pointer events."""
    try:
        return await _bounded_evaluate(page, """(target) => {
            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
            const wanted = norm(target);
            const esc = wanted.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
            const countRe = new RegExp('^' + esc + '\\s*\\([0-9\u09e6-\u09ef]+\\)$');
            let best = null;
            for (const el of document.querySelectorAll('button, a, [role="button"], div, span, li')) {
                const t = norm(el.textContent);
                if (!countRe.test(t) && t !== wanted) continue;
                const r = el.getBoundingClientRect();
                if (!r.width || !r.height) continue;
                const area = r.width * r.height;
                if (!best || area < best.area) best = {el, area};
            }
            if (!best) return null;
            const inner = best.el;
            const btn = inner.closest('button,a,[role="button"]') || inner;
            btn.scrollIntoView({block: 'center', inline: 'center'});
            const r = btn.getBoundingClientRect();
            const x = r.left + r.width / 2, y = r.top + r.height / 2;
            for (const node of [inner, btn]) {
                for (const type of ['pointerdown','mousedown','pointerup','mouseup','click']) {
                    const Ev = type.startsWith('pointer') ? PointerEvent : MouseEvent;
                    node.dispatchEvent(new Ev(type, {bubbles: true, cancelable: true, composed: true,
                        clientX: x, clientY: y, button: 0, pointerId: 1, pointerType: 'mouse', isPrimary: true}));
                }
            }
            return {inner: inner.tagName, btn: btn.tagName, x, y};
        }""", target, timeout=10)
    except Exception as e:
        logger.warning(f"[/auto] topicwise pointer click failed: {e}")
        return None

async def _topicwise_real_click(page, target):
    """ICT-type pill sits off-screen right in a horizontal pill row.
    Scroll the row (chevron + scrollLeft) until pill centre is in
    viewport, then real mouse click at centre. Returns True if clicked."""
    for _ in range(12):
        pos = await _bounded_evaluate(page, """(target) => {
            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
            const wanted = norm(target);
            const esc = wanted.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
            const countRe = new RegExp('^' + esc + '\\s*\\([0-9\u09e6-\u09ef]+\\)$');
            let best = null;
            for (const el of document.querySelectorAll('button, a, [role="button"], div, span, li')) {
                const t = norm(el.textContent);
                if (!countRe.test(t) && t !== wanted) continue;
                const r = el.getBoundingClientRect();
                if (!r.width || !r.height) continue;
                const area = r.width * r.height;
                if (!best || area < best.area) best = {el, area};
            }
            if (!best) return null;
            let node = best.el;
            for (let i = 0; i < 5 && node; i++) {
                if (node.tagName === 'BUTTON' || node.tagName === 'A' || node.getAttribute('role') === 'button') break;
                node = node.parentElement;
            }
            const pill = node || best.el;
            // scroll every horizontal scrollable ancestor so pill centres
            let a = pill.parentElement;
            while (a) {
                if (a.scrollWidth > a.clientWidth + 4) {
                    const pr = pill.getBoundingClientRect(), ar = a.getBoundingClientRect();
                    a.scrollLeft += (pr.left + pr.width / 2) - (ar.left + ar.width / 2);
                }
                a = a.parentElement;
            }
            pill.scrollIntoView({block: 'center', inline: 'center'});
            const r = pill.getBoundingClientRect();
            return {x: r.left + r.width / 2, y: r.top + r.height / 2,
                    inView: r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight};
        }""", target, timeout=10)
        if not pos:
            return False
        if pos.get("inView"):
            await page.mouse.click(pos["x"], pos["y"])
            return True
        # click Scroll-right chevron if present, else loop re-scrolls
        clicked = await _bounded_evaluate(page, """() => {
            for (const el of document.querySelectorAll('button, [role="button"]')) {
                const lbl = ((el.getAttribute('aria-label') || '') + ' ' + (el.title || '')).toLowerCase();
                const t = (el.textContent || '').trim();
                const r = el.getBoundingClientRect();
                if ((lbl.includes('scroll right') || t === '>' || t === '\u203a') && r.width && r.top < 500) { el.click(); return true; }
            }
            return false;
        }""", timeout=10)
        await page.wait_for_timeout(400 if clicked else 200)
    return False


async def _topicwise_recover_subject_row(page, target):
    """Wrong/default topicwise page (chapter pills, no subject row):
    back-pill first; if still no subject row, go back and re-click the
    টপিক ভিত্তিক প্রশ্ন segment fresh (bypasses any poisoned click-cache)."""
    await _topicwise_back_to_subjects(page, target)
    if await _subject_row_present(page):
        return True
    try:
        await page.go_back(wait_until="domcontentloaded", timeout=15000)
        await page.wait_for_timeout(1500)
        loc = page.get_by_text("টপিক ভিত্তিক প্রশ্ন", exact=True).first
        await loc.wait_for(state="visible", timeout=10000)
        await loc.click(timeout=10000)
        await page.wait_for_timeout(2000)
    except Exception as e:
        logger.warning(f"[/auto] topicwise recover reclick failed: {e}")
        return False
    return await _subject_row_present(page)


async def _topicwise_back_to_subjects(page, target):
    """Topicwise page may open with a default subject (e.g. Bangla)
    already selected: chapter pills (গদ্য/পদ্য...) show, subject row is
    gone, only a back pill with the default subject name remains.
    Click that back pill to restore the subject row, then caller
    searches for the target subject normally."""
    try:
        clicked = await _bounded_evaluate(page, """(target) => {
            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
            const strip = s => norm(s).replace(/^[\u2190\u2192<\u2039\u00ab\\s]+/, '').replace(/[\u2190\u2192>\u203a\u00bb\\s]+$/, '').trim();
            const subjects = ['বাংলা','English','পদার্থবিজ্ঞান','রসায়ন','জীববিজ্ঞান','উচ্চতর গণিত','সাধারণ গণিত','সাধারণ জ্ঞান','তথ্য ও যোগাযোগ প্রযুক্তি','মানসিক দক্ষতা'];
            const wanted = norm(target);
            const visible = el => { const r = el.getBoundingClientRect(); const st = getComputedStyle(el);
                return r.width > 0 && r.height > 0 && st.display !== 'none' && st.visibility !== 'hidden'; };
            let best = null;
            for (const el of document.querySelectorAll('button, a, [role="button"], div, span, li')) {
                if (!visible(el)) continue;
                const r = el.getBoundingClientRect();
                if (r.top > 500 || r.width > 320 || r.height > 80) continue;
                const t = strip(el.textContent);
                if (!subjects.includes(t) || t === wanted) continue;
                const area = r.width * r.height;
                if (!best || area < best.area) best = {el, area, t};
            }
            if (!best) {
                for (const el of document.querySelectorAll('button, a, [role="button"], div, span')) {
                    if (!visible(el)) continue;
                    const r = el.getBoundingClientRect();
                    if (r.top > 500 || r.width > 80 || r.height > 80) continue;
                    const t = norm(el.textContent);
                    if (['<','\u2039','\u2190','\u00ab'].includes(t)) { el.click(); return 'chevron-back'; }
                }
                return null;
            }
            let node = best.el;
            for (let i = 0; i < 4 && node; i++) {
                if (node.tagName === 'BUTTON' || node.tagName === 'A' || node.getAttribute('role') === 'button') break;
                node = node.parentElement;
            }
            (node || best.el).scrollIntoView({block: 'center', inline: 'center'});
            (node || best.el).click();
            return best.t;
        }""", target, timeout=10)
    except Exception:
        return False
    if not clicked:
        return False
    logger.info(f"[/auto] topicwise default subject {clicked!r} back pill clicked, waiting subject row")
    for _ in range(20):
        await page.wait_for_timeout(500)
        st = await _topicwise_state(page, target)
        if st.get("countTab"):
            return True
    return True


def _topicwise_chips_changed(pre, post):
    """Click-effect evidence: post chapterChips differ from pre and
    questions are present. The target subject chip may legitimately
    REMAIN in post chips (subject row stays visible next to chapter
    chips, or a chapter name starts with the subject name) -- that
    must not turn a working click into a verify FAIL."""
    pre_chips = (pre or {}).get("chapterChips") or []
    post_chips = (post or {}).get("chapterChips") or []
    return bool(pre_chips) and bool(post_chips) and post_chips != pre_chips \
        and bool((post or {}).get("questions"))


async def _topicwise_chip_texts(page):
    """All count-chip texts near the top, for /error debug when a
    topicwise subject (e.g. BSc সাধারণ গণিত) is not found -- shows the
    exact pill spellings the bot page actually rendered."""
    try:
        return await _bounded_evaluate(page, """() => {
            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
            const chipRe = /^.+\\s*\\([0-9\\u09e6-\\u09ef]+\\)$/;
            const out = [];
            for (const el of document.querySelectorAll('button, a, [role="button"], div, span, li')) {
                const r = el.getBoundingClientRect();
                if (!r.width || !r.height || r.top > 900) continue;
                const t = norm(el.textContent);
                if (t && t.length <= 80 && chipRe.test(t) && !out.includes(t)) out.push(t);
            }
            return out.slice(0, 30);
        }""", timeout=10)
    except Exception as e:
        return [f"chip-probe-error: {e}"][:1]


async def _topicwise_find_subject(page, target):
    """Find a topicwise subject pill tolerant of spelling-form drift:
    count suffix stripped, ZWJ/ZWNJ removed, য়/ড়/ঢ় decomposed forms
    and ণ/ন folded, whitespace ignored; exact base first, then folded
    exact, then suffix/contains. If not in DOM, sweep horizontal pill
    scrollers (virtualized rows may only render visible pills, e.g.
    BSc সাধারণ গণিত) and search at each scroll position.
    Returns an ElementHandle or None."""
    try:
        handle = await _bounded_evaluate_handle(page, """async (target) => {
            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
            const fold = s => norm(s)
                .split('\\u200b').join('').split('\\u200c').join('')
                .split('\\u200d').join('').split('\\ufeff').join('')
                .split('\\u09df').join('\\u09af').split('\\u09dc').join('\\u09a1')
                .split('\\u09dd').join('\\u09a2').split('\\u09a3').join('\\u09a8')
                .replace(/\\s+/g, '');
            const wanted = norm(target), wantedFold = fold(target);
            const stripCount = t => t
                .replace(/\\s*\\([0-9\\u09e6-\\u09ef]+\\)\\s*$/, '')
                .replace(/\\s+[0-9\\u09e6-\\u09ef]+\\s*$/, '').trim();
            const search = () => {
                let best = null;
                for (const el of document.querySelectorAll('button, a, [role="button"], div, span, li')) {
                    const r = el.getBoundingClientRect();
                    if (!r.width || !r.height || r.top > 900) continue;
                    const t = norm(el.textContent);
                    if (!t || t.length > 80) continue;
                    const base = stripCount(t);
                    if (!base) continue;
                    const bf = fold(base);
                    let score = -1;
                    if (base === wanted) score = 0;
                    else if (bf === wantedFold) score = 1;
                    else if (bf.length >= 4 && wantedFold.length >= 4
                             && (bf.endsWith(wantedFold) || wantedFold.endsWith(bf))) score = 2;
                    else if (wantedFold.length >= 4 && bf.includes(wantedFold)) score = 3;
                    if (score < 0) continue;
                    const area = r.width * r.height;
                    if (!best || score < best.score
                        || (score === best.score && area < best.area)) best = {el, score, area};
                }
                return best ? best.el : null;
            };
            let hit = search();
            if (hit) return hit;
            const scrollers = [];
            for (const el of document.querySelectorAll('*')) {
                const r = el.getBoundingClientRect();
                if (r.top < 900 && el.scrollWidth > el.clientWidth + 20
                    && el.clientWidth > 100) scrollers.push(el);
            }
            scrollers.sort((a, b) => b.clientWidth - a.clientWidth);
            for (const sc of scrollers.slice(0, 3)) {
                const max = sc.scrollWidth - sc.clientWidth;
                for (let x = 0; x <= max; x += Math.max(150, sc.clientWidth * 0.7)) {
                    sc.scrollLeft = x;
                    await new Promise(r => setTimeout(r, 150));
                    hit = search();
                    if (hit) return hit;
                    if (x >= max) break;
                }
                sc.scrollLeft = max;
                await new Promise(r => setTimeout(r, 150));
                hit = search();
                if (hit) return hit;
            }
            return null;
        }""", target, timeout=30)
        is_null = await _bounded_evaluate(page, "(h) => h === null", handle)
        return None if is_null else handle
    except Exception as e:
        logger.warning(f"[/auto] topicwise subject search failed for {target!r}: {e}")
        return None


# Some category cards (একাডেমিক / মূলবই / মেডিকেল / ভার্সিটি 'ক') render as a
# single flattened image with the label baked in, AND their internal URL
# slug has no derivable relation to the Bengali label or to each other
# (e.g. একাডেমিক -> hsc-chemistry-1st-test-paper, not chem_1-academic) --
# so neither text-matching nor data-event-matching can ever find them.
# Known label -> URL mappings go here, keyed by subject context (the last
# preceding line before these labels in the user's step list, e.g.
# "রসায়ন ১ম পত্র"). Extend this table as more subjects are reported.
KNOWN_CATEGORY_CARD_URLS = {
    "রসায়ন ১ম পত্র": {
        "একাডেমিক": "https://chorcha.net/question-bank/hsc-chemistry-1st-test-paper",
        "মূলবই": "https://chorcha.net/question-bank/chem_1-mainbook",
        "মেডিকেল": "https://chorcha.net/read-archive/chem_1-medical",
        "ভার্সিটি 'ক'": "https://chorcha.net/read-archive/chem_1-versity",
        "MCQ": "https://chorcha.net/question-bank/hsc-chemistry-1st-paper-mcq",
    },
    "জীববিজ্ঞান ১ম পত্র": {
        "একাডেমিক": "https://chorcha.net/question-bank/hsc-biology-1st-test-paper",
        "মূলবই": "https://chorcha.net/question-bank/bio_1-mainbook",
        "মেডিকেল": "https://chorcha.net/read-archive/bio_1-medical",
        "ভার্সিটি 'ক'": "https://chorcha.net/read-archive/bio_1-versity",
        "MCQ": "https://chorcha.net/question-bank/hsc-biology-1st-paper-mcq",
    },
    "জীববিজ্ঞান ২য় পত্র": {
        "একাডেমিক": "https://chorcha.net/question-bank/hsc-biology-2nd-test-paper",
        "মূলবই": "https://chorcha.net/question-bank/bio_2-mainbook",
        "মেডিকেল": "https://chorcha.net/read-archive/bio_2-medical",
        "ভার্সিটি 'ক'": "https://chorcha.net/read-archive/bio_2-versity",
        "MCQ": "https://chorcha.net/question-bank/hsc-biology-2nd-paper-mcq",
    },
    "উচ্চতর গণিত ১ম পত্র": {
        "একাডেমিক": "https://chorcha.net/question-bank/hsc-higher-math-1st-test-paper",
        "মূলবই": "https://chorcha.net/question-bank/math_1-mainbook",
        "মেডিকেল": "https://chorcha.net/read-archive/math_1-medical",
        "ভার্সিটি 'ক'": "https://chorcha.net/read-archive/math_1-versity",
        "MCQ": "https://chorcha.net/question-bank/hsc-higher-math-1st-paper-mcq",
    },
    "উচ্চতর গণিত ২য় পত্র": {
        "একাডেমিক": "https://chorcha.net/question-bank/hsc-higher-math-2nd-test-paper",
        "মূলবই": "https://chorcha.net/question-bank/math_2-mainbook",
        "মেডিকেল": "https://chorcha.net/read-archive/math_2-medical",
        "ভার্সিটি 'ক'": "https://chorcha.net/read-archive/math_2-versity",
        "MCQ": "https://chorcha.net/question-bank/hsc-higher-math-2nd-paper-mcq",
    },
    "পদার্থবিজ্ঞান ১ম পত্র": {
        "একাডেমিক": "https://chorcha.net/question-bank/hsc-physics-1st-test-paper",
        "মূলবই": "https://chorcha.net/question-bank/phys_1-mainbook",
        "মেডিকেল": "https://chorcha.net/read-archive/phys_1-medical",
        "ভার্সিটি 'ক'": "https://chorcha.net/read-archive/phys_1-versity",
        "MCQ": "https://chorcha.net/question-bank/hsc-physics-1st-paper-mcq",
    },
    "পদার্থবিজ্ঞান ২য় পত্র": {
        "একাডেমিক": "https://chorcha.net/question-bank/hsc-physics-2nd-test-paper",
        "মূলবই": "https://chorcha.net/question-bank/phys_2-mainbook",
        "মেডিকেল": "https://chorcha.net/read-archive/phys_2-medical",
        "ভার্সিটি 'ক'": "https://chorcha.net/read-archive/phys_2-versity",
        "MCQ": "https://chorcha.net/question-bank/hsc-physics-2nd-paper-mcq",
    },
}
KNOWN_CATEGORY_CARD_URLS = {
    unicodedata.normalize("NFC", k): {
        unicodedata.normalize("NFC", k2): v2 for k2, v2 in v.items()
    }
    for k, v in KNOWN_CATEGORY_CARD_URLS.items()
}


async def _resolve_chorcha_token() -> str:
    """D1-stored token first (owner refreshes it with /chorchatoken when the
    session expires), CHORCHA_TOKEN env var as fallback. Never logged."""
    try:
        from core import chorcha_token_get
        tok = await asyncio.wait_for(chorcha_token_get(), timeout=10)
        if tok:
            return tok
    except Exception as e:
        logger.warning(f"[autoscrape] D1 chorcha token read failed: {type(e).__name__}")
    return os.environ.get("CHORCHA_TOKEN", "").strip()


def _build_cookies_from_token(token: str = "") -> list:
    """Builds a minimal Playwright cookie list from the chorcha session
    token. Only the auth token is required to restore a logged-in session —
    analytics/ad cookies from the user's original export are intentionally
    dropped (never stored), only the chorcha.net auth token is kept."""
    token = (token or "").strip()
    if not token:
        return []
    return [{
        "name": "token",
        "value": token,
        "domain": ".chorcha.net",
        "path": "/",
        "httpOnly": False,
        "secure": False,
        "sameSite": "Lax",
    }]


class AutoScrapeError(Exception):
    pass


async def _expand_all_ai_explanations(page, per_click_wait_ms: int = 300, max_wait_ms: int = 5000,
                                       concurrency: int = 25, progress_cb=None, run_no: int = 1, run_total: int = 1):
    """
    ব্যাখ্যা expand -- JS-driven (2026-12-25 stall fix).

    Old version fired up to 40 concurrent Playwright locator clicks
    (inner_text/get_attribute/click per button, each with Playwright
    actionability + auto-scroll). On a weak host (Render free) those
    concurrent clicks fight over the viewport and queue behind each
    other -- progress froze at 40/100 for minutes with no error.
    Now: ONE page.evaluate classifies + clicks plain ব্যাখ্যা, AI
    ব্যাখ্যা are clicked in JS batches and polled in JS, progress
    heartbeat every batch, and a hard overall cap guarantees this
    step can never stall the run -- whatever populated by then is
    captured and the CSV still goes out.
    """
    import time as _time
    _deadline = _time.monotonic() + 150  # hard cap for the whole step

    async def _report(done, total, text):
        # Bounded: progress (Telegram edit) can never stall explanation
        # expansion; cancel still propagates via _safe_progress.
        await _safe_progress(progress_cb, done, total, f"[run {run_no}/{run_total}] {text}")

    try:
        info = await asyncio.wait_for(page.evaluate(
            """() => {
                const btns = Array.from(document.querySelectorAll('button'))
                    .filter(b => (b.innerText || '').includes('ব্যাখ্যা'));
                let plain = 0; const ai = [];
                btns.forEach((b, i) => {
                    if ((b.innerText || '').includes('AI')) { ai.push(i); }
                    else {
                        if (b.getAttribute('aria-expanded') !== 'true') {
                            try { b.click(); } catch (e) {}
                        }
                        plain++;
                    }
                });
                return {total: btns.length, plain: plain, ai: ai};
            }"""), timeout=30)
    except AutoScrapeError:
        raise
    except Exception as e:
        logger.warning(f"[/auto] ব্যাখ্যা classify/expand failed (continuing): {e}")
        return
    total = info.get("total", 0)
    ai_indices = info.get("ai", [])
    if total == 0:
        return
    await _report(total - len(ai_indices), total,
                  f"ব্যাখ্যা বাটন যাচাই হচ্ছে... {total - len(ai_indices)}/{total}টা বাটন")
    if not ai_indices:
        # Plain ব্যাখ্যা lazy-loads on click -- bounded poll so CSV
        # capture does not race ahead of the content (max ~15s).
        for _ in range(15):
            if _time.monotonic() > _deadline:
                break
            await page.wait_for_timeout(1000)
            try:
                filled = await asyncio.wait_for(page.evaluate(
                    """() => {
                        const btns = Array.from(document.querySelectorAll('button'))
                            .filter(b => (b.innerText || '').includes('ব্যাখ্যা'));
                        let n = 0;
                        for (const b of btns) {
                            const sec = b.closest('section');
                            if (sec && (sec.innerText || '').length - (b.innerText || '').length > 15) n++;
                        }
                        return n;
                    }"""), timeout=15)
            except Exception:
                break
            await _report(filled, total, f"ব্যাখ্যা লোড হচ্ছে... {filled}/{total}")
            if filled >= total:
                break
        return

    async def _click_batch(indices):
        await asyncio.wait_for(page.evaluate(
            """(indices) => {
                const btns = Array.from(document.querySelectorAll('button'))
                    .filter(b => (b.innerText || '').includes('ব্যাখ্যা'));
                for (const i of indices) {
                    const b = btns[i];
                    if (b && b.getAttribute('aria-expanded') !== 'true') {
                        try { b.click(); } catch (e) {}
                    }
                }
            }""", indices), timeout=30)

    async def _populated(indices):
        return await asyncio.wait_for(page.evaluate(
            """(indices) => {
                const btns = Array.from(document.querySelectorAll('button'))
                    .filter(b => (b.innerText || '').includes('ব্যাখ্যা'));
                const done = [];
                for (const i of indices) {
                    const b = btns[i];
                    if (!b) { done.push(i); continue; }
                    const section = b.closest('section');
                    if (!section) continue;
                    const text = section.innerText || '';
                    if (text.length - (b.innerText || '').length > 15) done.push(i);
                }
                return done;
            }""", indices), timeout=30)

    pending = list(ai_indices)
    done_ai = 0
    # Two passes: normal batches, then one retry pass for stragglers.
    for attempt in range(2):
        if not pending or _time.monotonic() > _deadline:
            break
        still = []
        for batch_start in range(0, len(pending), concurrency):
            if _time.monotonic() > _deadline:
                still.extend(pending[batch_start:])
                break
            batch = pending[batch_start:batch_start + concurrency]
            try:
                await _click_batch(batch)
            except Exception as e:
                logger.warning(f"[/auto] AI ব্যাখ্যা batch click failed: {e}")
            # Poll this batch with heartbeat, bounded per batch.
            batch_deadline = min(_deadline, _time.monotonic() + (max_wait_ms / 1000) + 5)
            remaining = list(batch)
            while remaining and _time.monotonic() < batch_deadline:
                await page.wait_for_timeout(1000)
                try:
                    got = await _populated(remaining)
                except Exception:
                    got = []
                if got:
                    remaining = [i for i in remaining if i not in set(got)]
                    done_ai += len(got)
                await _report(done_ai, len(ai_indices),
                              f"AI ব্যাখ্যা খোলা হচ্ছে... {done_ai}/{len(ai_indices)}")
            still.extend(remaining)
        pending = still
        if pending:
            logger.warning(f"[/auto] {len(pending)} AI ব্যাখ্যা unpopulated after pass {attempt + 1}")
    if pending:
        logger.warning(f"[/auto] {len(pending)} AI ব্যাখ্যা still unpopulated -- "
                       f"continuing to capture/CSV anyway (no stall)")
    await _report(len(ai_indices) - len(pending), len(ai_indices),
                  f"AI ব্যাখ্যা খোলা শেষ: {len(ai_indices) - len(pending)}/{len(ai_indices)}")


async def _click_eye_icon_reveal(page, progress_cb=None, run_no: int = 1, run_total: int = 1):
    """
    কিছু chorcha.net পেজে (যেমন /read/... রিভিউ পেজ) সব প্রশ্নের উত্তর/ব্যাখ্যা
    সেকশন page-level "eye" টগল বাটন (data-event="eye_icon_review") ক্লিক না
    করা পর্যন্ত DOM-এ style="display: none;" অবস্থায় লুকানো থাকে -- prefix
    টা page-wide, প্রতিটা MCQ card-এর ভেতরের আলাদা "ব্যাখ্যা" বাটনের থেকে
    সম্পূর্ণ ভিন্ন লেয়ার। এটা ক্লিক না করলে _expand_all_ai_explanations
    কোনো ব্যাখ্যা বাটনই খুঁজে পাবে না কারণ সেগুলো hidden wrapper-এর ভেতরে।

    বাটনটা ঐচ্ছিক (সব পেজে থাকে না), তাই না পাওয়া গেলে চুপচাপ skip করে।
    """
    try:
        eye_btn = page.locator('button[data-event="eye_icon_review"]')
        count = await eye_btn.count()
    except Exception:
        return
    if count == 0:
        return  # এই পেজে eye-toggle নেই, স্বাভাবিক -- আগে থেকেই visible হতে পারে

    try:
        btn = eye_btn.first
        await btn.scroll_into_view_if_needed(timeout=5000)
        await btn.click(timeout=5000)
        # ক্লিকের পর reveal হওয়া হিডেন সেকশনগুলো DOM-এ বসতে সামান্য সময় লাগে
        await page.wait_for_timeout(600)
        await _safe_progress(progress_cb, 0, 0, f"[run {run_no}/{run_total}] eye আইকন ক্লিক করে উত্তর/ব্যাখ্যা reveal করা হলো")
        logger.info("[/auto] eye_icon_review button clicked -- answers/explanations revealed")
    except Exception as e:
        logger.warning(f"[/auto] eye_icon_review click failed (non-fatal, continuing): {e}")


async def _wait_for_mcq_count_stable(page, progress_cb=None, run_no=1, run_total=1, poll_ms: int = 1000, max_wait_ms: int = 240000):
    """
    Some pages (e.g. প্রশ্নব্যাংক browse) lazy-load MCQ cards only as the
    user scrolls down (viewport-based), while others (e.g. the post-submit
    review page) load everything immediately without any scroll.

    Chorcha.net prints the literal text "আর কোনো প্রশ্ন নেই" once every MCQ
    has been loaded -- this is the ONLY reliable end-of-list signal. A
    naive "count unchanged for 2 polls" heuristic falsely triggers during
    a normal network pause between batches (e.g. loading stalls briefly
    after 750/967 cards), truncating results. So: keep scrolling + polling
    until that end marker appears, or until `max_wait_ms` is hit as a
    last-resort safety cap (raised well above normal load time since large
    banks can take a while).

    If `progress_cb` is given, emits a live "কতটা MCQ পাওয়া গেছে" update on
    every poll so the person can see loading progress in real time, and
    (if the page shows an expected total, e.g. "৯৬৭ টি প্রশ্ন") the running
    count against that target.
    """
    end_marker = "আর কোনো প্রশ্ন নেই"
    card_selector = "div.border.rounded-xl"
    elapsed = 0
    last_count = -1
    stale_polls = 0  # consecutive polls with literally zero new cards AND no end marker yet
    expected_total = None

    async def _try_read_expected_total():
        try:
            text = await _bounded_evaluate(page, "() => document.body.innerText")
        except Exception:
            return None
        # Require the stronger/more specific anchor ("X টি প্রশ্ন" or "X টা
        # প্রশ্ন") rather than a bare "...প্রশ্ন" match, since a loose match
        # can pick up an unrelated small number elsewhere on the page
        # (e.g. an input field's placeholder or an unrelated count). If
        # multiple matches exist, take the LARGEST -- the true total for
        # a long list is never smaller than a coincidental match.
        matches = re.findall(r"([০-৯0-9]+)\s*(?:টি|টা)\s*প্রশ্ন", text)
        if not matches:
            return None
        bn_to_en = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
        values = []
        for digits in matches:
            try:
                values.append(int(digits.translate(bn_to_en)))
            except ValueError:
                continue
        return max(values) if values else None

    last_scroll_y = {"v": 0}
    _wait_deadline = time.monotonic() + max_wait_ms / 1000.0
    while time.monotonic() < _wait_deadline:
        try:
            new_y = await _bounded_evaluate(page, """
                async (fromY) => {
                    // Smaller step (half a viewport, floor 250px) and a longer
                    // per-step pause than before -- a fast, large jump can
                    // leap past an IntersectionObserver-based lazy loader's
                    // trigger zone before it fires for cards in that zone,
                    // silently skipping a whole chunk of MCQs (confirmed via
                    // a real page where ~11 consecutive questions were never
                    // rendered because of exactly this). Finer, slower steps
                    // give every card's trigger zone time to be entered.
                    const step = Math.max(250, window.innerHeight * 0.5, document.body.scrollHeight / 400);
                    let y = fromY;
                    const target = document.body.scrollHeight;
                    let _n = 0; const _t0 = Date.now();
                    while (y < target && _n++ < 500 && Date.now() - _t0 < 35000) {
                        y = Math.min(y + step, target);
                        window.scrollTo(0, y);
                        await new Promise(r => setTimeout(r, 150));
                    }
                    window.scrollTo(0, document.body.scrollHeight);
                    return window.scrollY;
                }
            """, last_scroll_y["v"])
            if isinstance(new_y, (int, float)):
                last_scroll_y["v"] = new_y
        except Exception:
            pass
        try:
            body_text = await _bounded_evaluate(page, "() => document.body.innerText")
        except Exception:
            body_text = ""

        try:
            count = await page.locator(card_selector).count()
        except Exception:
            break

        if expected_total is None or (expected_total < count):
            # Either not found yet, or a stale/wrong smaller reading from
            # an earlier poll -- re-check and never let it undercut what
            # we've already visibly counted.
            fresh_total = await _try_read_expected_total()
            if fresh_total and fresh_total >= count:
                expected_total = fresh_total
            elif expected_total is not None and expected_total < count:
                expected_total = None  # was wrong; stop showing a bogus target

        if progress_cb:
            target_str = f"/{expected_total}" if expected_total else ""
            await _safe_progress(progress_cb,
                count, expected_total or max(count, 1),
                f"[run {run_no}/{run_total}] MCQ লোড হচ্ছে... {count}{target_str} টা পাওয়া গেছে")

        if end_marker in body_text:
            logger.info(f"[/auto] MCQ list end marker found after {elapsed}ms, count={count}")
            last_count = count
            break

        # NOTE: intentionally NOT stopping just because count reached
        # expected_total -- the visible card count can hit the target
        # before the page has actually appended the real end-of-list
        # marker text (lazy-render lag), so a count-only stop risks
        # shipping the CSV while some MCQs are still settling in. Only
        # the end_marker check above, or the stale-poll timeout below
        # (genuinely stuck page), end this loop.

        if count == last_count:
            stale_polls += 1
        else:
            stale_polls = 0
        last_count = count
        if stale_polls >= 3 and count > 0 and ("প্রিমিয়ামে আপগ্রেড" in body_text or "প্রিমিয়াম" in body_text and "আপগ্রেড" in body_text):
            logger.info(f"[/auto] premium gate reached, count stable at {count} -- capturing what is visible")
            if progress_cb:
                await _safe_progress(progress_cb, count, expected_total or count,
                    f"[run {run_no}/{run_total}] প্রিমিয়াম গেট -- দৃশ্যমান {count}টা MCQ নিয়ে CSV বানানো হচ্ছে")
            break
        await page.wait_for_timeout(poll_ms)
        elapsed += poll_ms
        if stale_polls >= 20:
            # ~15s with zero growth AND no end-marker -- likely a page
            # that never shows the marker (e.g. a short list with no
            # "no more" footer). Stop here rather than burning the full
            # max_wait_ms budget.
            logger.info(f"[/auto] MCQ count stable at {last_count} for {stale_polls}s with no end marker, stopping")
            break
    else:
        # Loop exhausted max_wait_ms without hitting the marker or the
        # stale-polls cutoff -- likely still actively loading. Flag this
        # clearly rather than silently returning what we have.
        logger.warning(f"[/auto] MCQ wait hit max_wait_ms={max_wait_ms} without end marker, count={last_count}")
        await _safe_progress(progress_cb,
            last_count, expected_total or last_count,
            f"[run {run_no}/{run_total}] ⚠️ {max_wait_ms // 1000}s পার হয়ে গেছে, এখনো \"আর কোনো প্রশ্ন নেই\" পাওয়া যায়নি "
            f"({last_count}টা পর্যন্ত পাওয়া গেছে) -- কিছু MCQ miss হতে পারে")

    # One more full top-to-bottom incremental pass before capture. The
    # wait loop above can finish (end marker found, count stable) even
    # though some individual card sections never actually rendered during
    # the live scroll -- a lazy-render/hydration timing gap distinct from
    # "page still loading". A second full re-walk gives any such gap
    # another chance to render before we grab the final HTML.
    pre_repass_count = last_count
    try:
        await _bounded_evaluate(page, "window.scrollTo(0, 0)")
        await page.wait_for_timeout(150)
        await _bounded_evaluate(page, """
            async () => {
                // Same slower/finer step as the main polling loop, for the
                // same reason: fast large jumps can skip a lazy loader's
                // trigger zone for a whole chunk of cards.
                const step = Math.max(250, window.innerHeight * 0.5, document.body.scrollHeight / 400);
                let y = 0;
                const target = document.body.scrollHeight;
                let _n = 0; const _t0 = Date.now();
                    while (y < target && _n++ < 500 && Date.now() - _t0 < 35000) {
                    y = Math.min(y + step, target);
                    window.scrollTo(0, y);
                    await new Promise(r => setTimeout(r, 150));
                }
            }
        """)
        logger.info(f"[/auto] re-pass scroll completed without error (pre-count={pre_repass_count})")
    except Exception as e_repass:
        logger.warning(f"[/auto] re-pass scroll FAILED with exception: {e_repass}")

    try:
        recheck_count = await page.locator(card_selector).count()
        logger.info(f"[/auto] post-re-pass card count: {recheck_count} (was {pre_repass_count})")
        if recheck_count > last_count:
            logger.info(f"[/auto] re-pass caught {recheck_count - last_count} additional card(s) ({last_count} -> {recheck_count}) that the live scroll missed")
            last_count = recheck_count
            await page.wait_for_timeout(800)  # let any follow-on renders settle
    except Exception as e_recount:
        logger.warning(f"[/auto] post-re-pass count check FAILED: {e_recount}")

    # Scroll back to top so screenshots/DOM order reads naturally (no
    # functional effect on HTML extraction, just tidy).
    try:
        await _bounded_evaluate(page, "window.scrollTo(0, 0)")
    except Exception:
        pass
    return last_count, expected_total


async def _type_into_input(page, step_index, total, spec: str):
    """
    spec is the text after "input:" prefix.
    - "value"        -> type into first visible empty/enabled text|number input
    - "label=value"  -> type into the input nearest the given label text
    """
    if "=" in spec:
        label, value = spec.split("=", 1)
        label, value = label.strip(), value.strip()
        label_locator = page.get_by_text(label, exact=False).first
        try:
            await label_locator.wait_for(state="visible", timeout=CLICK_TIMEOUT_MS)
        except Exception:
            raise AutoScrapeError(
                f"ধাপ {step_index}/{total}: input label \"{label}\" পাওয়া যায়নি।"
            )
        # Look for an input inside the same container, else fall back to
        # the nearest following input in the DOM.
        container = label_locator.locator(
            "xpath=ancestor::*[self::div or self::label or self::li][1]"
        )
        input_locator = container.locator("input, textarea").first
        try:
            await input_locator.wait_for(state="visible", timeout=3000)
        except Exception:
            input_locator = label_locator.locator(
                "xpath=following::input[1] | following::textarea[1]"
            ).first
            await input_locator.wait_for(state="visible", timeout=CLICK_TIMEOUT_MS)
    else:
        value = spec.strip()
        input_locator = page.locator(
            "input:not([type=hidden]):not([disabled]), textarea:not([disabled])"
        ).first
        try:
            await input_locator.wait_for(state="visible", timeout=CLICK_TIMEOUT_MS)
        except Exception:
            raise AutoScrapeError(
                f"ধাপ {step_index}/{total}: কোনো input field পাওয়া যায়নি এই page-এ।"
            )

    await input_locator.click(timeout=CLICK_TIMEOUT_MS)
    await input_locator.fill("")
    await input_locator.fill(value)
    await page.wait_for_timeout(300)


async def _run_single_sequence(page, lines: list, progress_cb, run_no: int, run_total: int,
                                skip_from_line: int = 0, seed_processed_subs: list = None) -> bytes:
    """Executes one run's click/input steps starting from the chorcha.net
    homepage (page must already be there), then returns that run's final
    page HTML.

    skip_from_line: number of leading `lines` entries to SKIP clicking
    (the caller has already navigated the browser to that point via
    back-navigation, reusing a shared prefix with the previous run).
    seed_processed_subs: processed_subs history to pre-populate with for
    those skipped lines, so subject-context lookback (KNOWN_CATEGORY_CARD_URLS)
    still works correctly for the remaining steps.
    """
    total = len(lines)
    try:
        page.set_default_timeout(20000)
        page.set_default_navigation_timeout(30000)
    except Exception:
        pass
    processed_subs = list(seed_processed_subs) if seed_processed_subs else []
    for i, raw_line in enumerate(lines, 1):
        if i <= skip_from_line:
            continue
        line = raw_line.strip()
        if not line:
            continue

        if progress_cb:
            label = line if run_total == 1 else f"[run {run_no}/{run_total}] {line}"
            await _safe_progress(progress_cb, i, total, label)

        # --- comma-separated sub-steps: each can be "input:..." or
        # a plain click label. Executed strictly in left-to-right
        # order (e.g. "input:30,Next Topic" types then clicks).
        # A sub-step wrapped in double-quotes ("...") is taken AS-IS,
        # commas inside it are literal text (part of the button's own
        # label, e.g. "বিস্তার ও সংরক্ষণ, জীবের পরিবেশ") and are NOT
        # treated as step separators.
        sub_steps = []
        for part in re.findall(r'"[^"]*"|[^,]+', line):
            part = part.strip()
            if not part:
                continue
            if part.startswith('"') and part.endswith('"') and len(part) >= 2:
                part = part[1:-1].strip()
            if part:
                sub_steps.append(part)
        for sub in sub_steps:
            sub = unicodedata.normalize("NFC", sub)
            sub = re.sub(r"\s*\([0-9০-৯]+\)\s*$", "", sub).strip() or sub
            # Recompute subject context every step by scanning everything
            # processed so far in this run (stateless -- avoids relying on
            # a single click-succeeded code path to update it).
            current_subject = next(
                (p for p in reversed(processed_subs) if p in KNOWN_CATEGORY_CARD_URLS),
                None,
            )

            if sub.lower().startswith("input:"):
                spec = sub[len("input:"):]
                await _type_into_input(page, i, total, spec)
                await page.wait_for_timeout(300)
                continue

            if sub.lower().startswith("goto:"):
                # Direct URL navigation -- use when a card's label has no
                # matchable DOM text or data-event (e.g. একাডেমিক/মূলবই/
                # মেডিকেল/ভার্সিটি category cards, whose internal English
                # slug bears no derivable relation to the Bengali label,
                # so text/attribute matching can never find them).
                url = sub[len("goto:"):].strip()
                if not url.startswith("http"):
                    url = CHORCHA_BASE_URL.rstrip("/") + "/" + url.lstrip("/")
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    await page.wait_for_timeout(1200)
                except Exception:
                    raise AutoScrapeError(
                        f"রান {run_no}/{run_total}, ধাপ {i}/{total}: URL \"{url}\"-এ যাওয়া যায়নি।"
                    )
                await page.wait_for_timeout(300)
                continue

            if "=" in sub and not sub.lower().startswith("input:"):
                # "লেখা=link" -> persist this label->URL mapping (D1,
                # survives bot restart) AND use it immediately for this
                # step, instead of clicking. Use for image-only/unmatchable
                # cards where text-matching can never find the element.
                _label_part, _url_part = sub.split("=", 1)
                _label_part, _url_part = _label_part.strip(), _url_part.strip()
                if _url_part.startswith("http"):
                    try:
                        from core import auto_link_map_set
                        await asyncio.wait_for(auto_link_map_set(_label_part, _url_part, context=current_subject or ""), timeout=10)
                    except Exception as e:
                        logger.warning(f"[/auto] auto_link_map_set failed for {_label_part!r}: {e}")
                    try:
                        await page.goto(_url_part, wait_until="domcontentloaded", timeout=20000)
                        await page.wait_for_timeout(1200)
                        processed_subs.append(_label_part)
                        continue
                    except Exception:
                        raise AutoScrapeError(
                            f"ধাপ {i}/{total}: link \"{_url_part}\"-এ যাওয়া যায়নি।"
                        )

            # Saved link-map FIRST (2026-12-25 JU D fix): a label the
            # owner taught via লেখা=link must go straight to that URL.
            # It used to be a last resort after DOM matching, so a
            # partial/fuzzy match on the homepage could click a wrong
            # element first and strand the run on the wrong page
            # (next step then "not found" though it exists).
            try:
                from core import auto_link_map_get as _alm_get
            except Exception:
                try:
                    from auto_storage import auto_link_map_get as _alm_get
                except Exception:
                    _alm_get = None
            _saved_url_early = None
            if _alm_get is not None:
                try:
                    _saved_url_early = await asyncio.wait_for(_alm_get(sub, context=current_subject or ""), timeout=10)
                except Exception:
                    _saved_url_early = None
            if _saved_url_early:
                try:
                    await page.goto(_saved_url_early, wait_until="domcontentloaded", timeout=20000)
                    await page.wait_for_timeout(1500)
                    processed_subs.append(sub)
                    logger.info(f"[/auto] step {i}/{total} sub={sub!r}: matched via saved link-map (early) -> {_saved_url_early}")
                    continue
                except Exception as e:
                    logger.warning(f"[/auto] early saved link-map goto failed for {sub!r}, falling back to matching: {e}")

            # Permanent from-page+label -> target-URL cache, populated
            # automatically after any successful match (see below). Check
            # this BEFORE any DOM matching -- if a previous run (even
            # before a bot restart) already resolved this exact button on
            # this exact page, skip straight to navigating there instead
            # of re-running the whole exact/JS/partial/fuzzy chain.
            _cache_from_url = page.url
            # Cache key includes step context (preceding labels): the same
            # label on a different bank/context must never reuse a target
            # cached elsewhere (poisoned টপিক ভিত্তিক প্রশ্ন -> wrong archive).
            _cache_label = (" > ".join(processed_subs) + " :: " + sub) if processed_subs else sub
            try:
                from core import auto_click_cache_get
                _cached_target = await asyncio.wait_for(auto_click_cache_get(_cache_from_url, _cache_label), timeout=10)
            except Exception:
                _cached_target = None
            if sub == "টপিক ভিত্তিক প্রশ্ন":
                _cached_target = None  # always fresh-click segment; cached archive URL may be poisoned
            if _cached_target:
                try:
                    await page.goto(_cached_target, wait_until="domcontentloaded", timeout=20000)
                    await page.wait_for_timeout(1200)
                    # Sanity-check: confirm the cached target actually
                    # looks like a valid landing (not an error/blank page
                    # from a stale entry saved during an earlier broken
                    # run) before trusting it -- a cheap body-text length
                    # check catches empty/error pages without needing to
                    # re-verify the exact label is present (the label may
                    # legitimately not repeat on the destination page).
                    try:
                        _body_len = await _bounded_evaluate(page, "() => document.body.innerText.length")
                    except Exception:
                        _body_len = 999  # evaluate failed -- don't block on this check
                    if _body_len < 20:
                        raise RuntimeError(f"cached target looks empty/broken (body length {_body_len})")
                    if "টপিক ভিত্তিক প্রশ্ন" in processed_subs and not await _subject_row_present(page):
                        _stc = await _topicwise_state(page, sub)
                        if not _stc.get("selected"):
                            await page.goto(_cache_from_url, wait_until="domcontentloaded", timeout=20000)
                            await page.wait_for_timeout(1200)
                            raise RuntimeError("cached target wrong page (no topicwise subject row), reclicking fresh")
                    processed_subs.append(sub)
                    logger.info(f"[/auto] step {i}/{total} sub={sub!r}: matched via click-cache -> {_cached_target}")
                    continue
                except Exception as e:
                    logger.warning(f"[/auto] click-cache goto failed for {sub!r}, falling back to normal matching: {e}")
                    # fall through to normal matching below -- cache entry
                    # might be stale (page structure changed); don't trust
                    # it blindly if navigating there actually fails.

            _is_topicwise = "টপিক ভিত্তিক প্রশ্ন" in processed_subs
            if _is_topicwise:
                _st = await _topicwise_state(page, sub)
                if _st.get("selected"):
                    processed_subs.append(sub)
                    logger.info(f"[/auto] step {i}/{total} sub={sub!r}: already selected (back pill + chapter/question present), skipping subject search")
                    continue
                if not _st.get("countTab") and not _st.get("chapterChips"):
                    # Subject row may still be rendering -- poll briefly
                    # before searching, else subject reads NOT FOUND.
                    for _ in range(16):
                        await page.wait_for_timeout(500)
                        _st = await _topicwise_state(page, sub)
                        if _st.get("selected") or _st.get("countTab") or _st.get("chapterChips"):
                            break
                    if _st.get("selected"):
                        processed_subs.append(sub)
                        logger.info(f"[/auto] step {i}/{total} sub={sub!r}: selected while waiting subject row, skipping subject search")
                        continue
                if not _st.get("countTab") and _st.get("chapterChips"):
                    await _topicwise_recover_subject_row(page, sub)
            match_method = None
            element_handle = None
            if _is_topicwise:
                element_handle = await _topicwise_find_subject(page, sub)
                if element_handle is not None:
                    match_method = "topicwise-subject-folded"
                    logger.info(f"[/auto] step {i}/{total} sub={sub!r}: matched via topicwise folded subject search")
                else:
                    logger.warning(f"[/auto] topicwise subject search miss sub={sub!r} state={await _topicwise_state(page, sub)} chips={await _topicwise_chip_texts(page)} url={page.url}")
            locator = page.get_by_text(sub, exact=True).first if element_handle is None else None
            try:
                if locator is None:
                    raise RuntimeError("topicwise subject already matched")
                await locator.wait_for(state="visible", timeout=CLICK_TIMEOUT_MS)
                match_method = "exact-text"
            except Exception:
                locator = None
                # Result/CTA pages (e.g. a "retake exam" button after
                # submit) sometimes finish their score-calculation
                # animation and inject the button into the DOM well AFTER
                # networkidle already fired -- a single extra settle
                # wasn't always enough (observed real-world timeouts on
                # "পুনরায় পরীক্ষা দাও"). Poll repeatedly instead of one
                # extra attempt: up to ~25s total, re-checking every 2s,
                # so slow post-submit animations are caught without
                # slowing down the common case where the element was
                # already there (loop exits immediately on first match).
                poll_elapsed_ms = 0
                poll_max_ms = 25000
                poll_step_ms = 2000
                while element_handle is None and poll_elapsed_ms < poll_max_ms:
                    await page.wait_for_timeout(poll_step_ms)
                    poll_elapsed_ms += poll_step_ms
                    if poll_elapsed_ms % 10000 == 0:
                        await _safe_progress(progress_cb, i, total,
                            f"[run {run_no}/{run_total}] ধাপ {i}/{total}: \"{sub}\" খোঁজা হচ্ছে... ({poll_elapsed_ms // 1000}s)")
                    try:
                        # Lazy-loaded card lists only render rows near
                        # the viewport -- walk down while polling so a
                        # below-the-fold card actually enters the DOM.
                        await _bounded_evaluate(page, 
                            "() => { window.scrollBy(0, Math.max(300, window.innerHeight * 0.8)); document.querySelectorAll('*').forEach(el=>{ if(el.scrollWidth>el.clientWidth+20) el.scrollLeft+=Math.max(200, el.clientWidth*0.8); }); }")
                    except Exception:
                        pass
                    try:
                        await page.wait_for_load_state("networkidle", timeout=3000)
                    except Exception:
                        pass
                    locator = page.get_by_text(sub, exact=True).first
                    try:
                        await locator.wait_for(state="visible", timeout=3000)
                        match_method = "exact-text (after poll wait)"
                        break
                    except Exception:
                        locator = None

            # First-attempt-vs-retake label alias: chorcha.net swaps a
            # button's own label depending on exam state -- e.g. an exam
            # never attempted before shows "পরীক্ষা দাও", but the SAME
            # button/position shows "পুনরায় পরীক্ষা দাও" only AFTER at
            # least one attempt exists. If the user wrote the "পুনরায়"
            # variant but this run is hitting the exam for the first
            # time (or vice versa), the exact-text search above
            # legitimately finds nothing -- the literal label just isn't
            # on the page. Strip a leading "পুনরায় " and retry once with
            # the bare label before falling through to the generic
            # JS/partial fallbacks.
            if locator is None and element_handle is None and sub.startswith("পুনরায় "):
                alias = sub[len("পুনরায় "):].strip()
                if alias:
                    alias_locator = page.get_by_text(alias, exact=True).first
                    try:
                        await alias_locator.wait_for(state="visible", timeout=3000)
                        locator = alias_locator
                        match_method = f"exact-text (পুনরায়-alias -> {alias!r})"
                        logger.info(
                            f"[/auto] step {i}/{total} sub={sub!r}: literal label not found "
                            f"(likely first-attempt state), matched first-attempt alias {alias!r} instead"
                        )
                    except Exception:
                        locator = None

            # element_handle may already hold the topicwise subject match above
            if locator is None:
                # Fallback A+B combined, JS-side: Bengali text can be
                # represented in two different Unicode forms for the same
                # visible glyph (e.g. "য়" as one precomposed codepoint
                # U+09DF, or as "য"+nukta two codepoints) -- visually
                # identical but byte-different. CSS attribute selectors
                # and XPath string comparisons do NOT Unicode-normalize,
                # so they silently fail to match across these forms even
                # though Python's own unicodedata.normalize("NFC", ...)
                # was applied to `sub`. Do the comparison inside the page
                # via JS's String.normalize("NFC"), which normalizes both
                # sides consistently.
                try:
                    element_handle = await _bounded_evaluate_handle(page, 
                        """(target) => {
                            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
                            const wanted = norm(target);
                            const all = Array.from(document.querySelectorAll('*'));
                            // Prefer an element whose OWN data-event attribute
                            // ends with "_<label>" (image-only cards).
                            for (const el of all.reverse()) {
                                const ev = el.getAttribute && el.getAttribute('data-event');
                                if (ev && norm(ev).endsWith('_' + wanted)) return el;
                            }
                            // Fallback: element whose full text content
                            // (own + descendants) equals the label, e.g.
                            // a card title split across sibling spans.
                            for (const el of all) {
                                if (el.tagName === 'SCRIPT' || el.tagName === 'STYLE') continue;
                                if (norm(el.textContent) === wanted) return el;
                            }
                            return null;
                        }""",
                        sub,
                    )
                    is_null = await _bounded_evaluate(page, "(h) => h === null", element_handle)
                    if is_null:
                        element_handle = None
                    else:
                        match_method = "js-normalized"
                except Exception:
                    element_handle = None

            if locator is None and element_handle is None and len(sub) >= 2:
                # Fallback: filter/tag-chip buttons often render as
                # "লেবেল<count>" combined in one clickable element (e.g.
                # "গদ্য 1526" as seen in a subject-filter bar) -- an exact
                # match on the bare label never succeeds because the
                # element's real text includes a trailing number. Try a
                # regex match: label followed by optional whitespace and
                # a number, anchored at the start of the element's text.
                try:
                    element_handle = await _bounded_evaluate_handle(page, 
                        """(target) => {
                            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
                            const wanted = norm(target);
                            const re = new RegExp('^' + wanted.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&') + '\\\\s*\\\\(?[0-9০-৯]*\\\\)?\\\\s*$');
                            const all = Array.from(document.querySelectorAll('button, a, [data-event], [role="button"], div, span, li'));
                            let best = null, bestLen = Infinity;
                            for (const el of all) {
                                if (el.tagName === 'SCRIPT' || el.tagName === 'STYLE') continue;
                                const txt = norm(el.textContent);
                                if (re.test(txt) && txt.length < bestLen) {
                                    best = el; bestLen = txt.length;
                                }
                            }
                            return best;
                        }""",
                        sub,
                    )
                    is_null = await _bounded_evaluate(page, "(h) => h === null", element_handle)
                    if is_null:
                        element_handle = None
                    else:
                        match_method = "label-plus-count-chip"
                        logger.info(f"[/auto] step {i}/{total} sub={sub!r}: matched via label+count chip pattern")
                except Exception:
                    element_handle = None

            if locator is None and element_handle is None and len(sub) >= 2:
                # Fallback: partial/keyword match. Only used as a last
                # resort when nothing matched exactly -- picks the
                # SMALLEST element (by text length) whose normalized text
                # contains `sub` as a substring, to reduce the chance of
                # grabbing an oversized ancestor/wrong sibling when the
                # label appears in multiple places. If several elements
                # tie at the same smallest length, none is picked (too
                # ambiguous to guess safely).
                # A trailing "..."/"…" in the user's given label is a
                # truncation marker, not literal text -- strip it so
                # "বিস্তার ও সংরক্ষণ, জী..." matches the same way as
                # "বিস্তার ও সংরক্ষণ, জী" against the real button text.
                sub_for_match = re.sub(r'(\.\.\.|…)\s*$', '', sub).strip() or sub
                try:
                    element_handle = await _bounded_evaluate_handle(page, 
                        """(target) => {
                            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
                            const wanted = norm(target);
                            const all = Array.from(document.querySelectorAll('button, a, [data-event], [role="button"], div, span, li'));
                            let best = null, bestLen = Infinity;
                            for (const el of all) {
                                if (el.tagName === 'SCRIPT' || el.tagName === 'STYLE') continue;
                                const ev = el.getAttribute && el.getAttribute('data-event');
                                const txt = norm(ev || el.textContent);
                                if (!txt.includes(wanted)) continue;
                                // On a length tie, prefer the element deeper in the
                                // DOM tree (more specific / less likely to be an
                                // oversized wrapper) -- an ancestor and its only
                                // meaningful child often report identical
                                // normalized textContent length, and previously
                                // this ambiguity caused the match to be dropped
                                // entirely instead of picking the more specific one.
                                if (txt.length < bestLen) {
                                    best = el; bestLen = txt.length;
                                } else if (txt.length === bestLen && best && el !== best && best.contains(el)) {
                                    best = el; // el is a descendant of current best -- more specific, prefer it
                                }
                            }
                            return best;
                        }""",
                        sub_for_match,
                    )
                    is_null = await _bounded_evaluate(page, "(h) => h === null", element_handle)
                    if is_null:
                        element_handle = None
                    else:
                        match_method = "partial-keyword"
                        logger.info(f"[/auto] step {i}/{total} sub={sub!r}: no exact match, used partial/keyword match")
                except Exception:
                    element_handle = None

            if locator is None and element_handle is None:
                # Fallback: this exact label under the current subject
                # is a known image-only card whose URL has no derivable
                # relation to the label (see KNOWN_CATEGORY_CARD_URLS) --
                # navigate straight there instead of clicking.
                subj_map = KNOWN_CATEGORY_CARD_URLS.get(current_subject or "", {})
                known_url = subj_map.get(sub)
                if known_url:
                    try:
                        logger.info(
                            f"[/auto] step {i}/{total} sub={sub!r}: matched via known-url-map "
                            f"(subject={current_subject!r}) -> {known_url}"
                        )
                        try:
                            await page.goto(known_url, wait_until="domcontentloaded", timeout=30000)
                        except Exception as e_first:
                            logger.warning(f"[/auto] known-url-map goto failed for {sub!r} (attempt 1): {e_first}, retrying once")
                            await page.goto(known_url, wait_until="domcontentloaded", timeout=30000)
                        await page.wait_for_timeout(1200)
                        processed_subs.append(sub)
                        continue
                    except Exception as e:
                        logger.warning(f"[/auto] known-url-map goto failed for {sub!r} (both attempts): {e}")

            if locator is None and element_handle is None:
                # Fallback: previously-saved persistent label->URL mapping
                # (set via a "লেখা=link" step in an earlier run; survives
                # bot restart). Checked after the static in-code map so
                # user-taught mappings extend it without a code change.
                try:
                    from core import auto_link_map_get
                    saved_url = await asyncio.wait_for(auto_link_map_get(sub, context=current_subject or ""), timeout=10)
                except Exception:
                    saved_url = None
                if saved_url:
                    try:
                        logger.info(
                            f"[/auto] step {i}/{total} sub={sub!r}: matched via saved link-map -> {saved_url}"
                        )
                        # domcontentloaded instead of networkidle: chorcha.net
                        # sometimes keeps a background connection open
                        # (analytics/polling) that never lets networkidle
                        # fire, causing spurious 30s timeouts even though
                        # the page itself finished loading. Extra settle
                        # wait covers the gap instead.
                        try:
                            await page.goto(saved_url, wait_until="domcontentloaded", timeout=20000)
                        except Exception:
                            await page.goto(saved_url, wait_until="domcontentloaded", timeout=20000)
                        await page.wait_for_timeout(1500)
                        processed_subs.append(sub)
                        continue
                    except Exception as e:
                        logger.warning(f"[/auto] saved link-map goto failed for {sub!r}: {e}")

            if locator is None and element_handle is None and len(sub) >= 2:
                # Fallback: fuzzy/near-match for minor spelling mistakes
                # (e.g. "গতীবিদ্যা" typed instead of "গতিবিদ্যা"). Collects
                # every clickable candidate's normalized text, then picks
                # the one with the smallest Levenshtein edit-distance to
                # the wanted label -- but only if it's a clear winner
                # (closest match is unambiguously better than the next
                # closest, and the distance is small relative to the
                # label's length) to avoid accidentally clicking the wrong
                # button on a genuinely-wrong or ambiguous label.
                try:
                    candidates = await _bounded_evaluate(page, 
                        """() => {
                            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
                            const all = Array.from(document.querySelectorAll('button, a, [data-event], [role="button"], div, span, li'));
                            const seen = new Set();
                            const out = [];
                            for (const el of all) {
                                const t = norm(el.textContent);
                                if (!t || t.length > 60 || seen.has(t)) continue;
                                seen.add(t);
                                out.push(t);
                            }
                            return out;
                        }"""
                    )
                except Exception:
                    candidates = []

                def _lev(a, b):
                    if a == b:
                        return 0
                    la, lb = len(a), len(b)
                    if la == 0:
                        return lb
                    if lb == 0:
                        return la
                    prev = list(range(lb + 1))
                    for ia in range(1, la + 1):
                        cur = [ia] + [0] * lb
                        for ib in range(1, lb + 1):
                            cost = 0 if a[ia - 1] == b[ib - 1] else 1
                            cur[ib] = min(prev[ib] + 1, cur[ib - 1] + 1, prev[ib - 1] + cost)
                        prev = cur
                    return prev[lb]

                wanted_norm = unicodedata.normalize("NFC", sub).strip()
                scored = sorted(
                    ((c, _lev(wanted_norm, c)) for c in candidates),
                    key=lambda x: x[1],
                )
                fuzzy_target = None
                if scored:
                    best_text, best_dist = scored[0]
                    # Allow up to ~25% of label length as edit distance,
                    # minimum tolerance of 1 char, and require the runner-up
                    # (if any) to be clearly worse so an ambiguous near-tie
                    # doesn't silently click the wrong card.
                    max_allowed = max(1, len(wanted_norm) // 4)
                    second_dist = scored[1][1] if len(scored) > 1 else None
                    if best_dist <= max_allowed and best_dist > 0 and (
                        second_dist is None or second_dist > best_dist
                    ):
                        fuzzy_target = best_text

                if fuzzy_target:
                    try:
                        element_handle = await _bounded_evaluate_handle(page, 
                            """(target) => {
                                const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
                                const wanted = norm(target);
                                const all = Array.from(document.querySelectorAll('button, a, [data-event], [role="button"], div, span, li'));
                                let best = null, bestLen = Infinity;
                                for (const el of all) {
                                    if (norm(el.textContent) === wanted && el.textContent.length < bestLen) {
                                        best = el; bestLen = el.textContent.length;
                                    }
                                }
                                return best;
                            }""",
                            fuzzy_target,
                        )
                        is_null = await _bounded_evaluate(page, "(h) => h === null", element_handle)
                        if is_null:
                            element_handle = None
                        else:
                            match_method = "fuzzy-spelling"
                            logger.info(
                                f"[/auto] step {i}/{total} sub={sub!r}: no exact/partial match, "
                                f"fuzzy-matched to {fuzzy_target!r}"
                            )
                    except Exception:
                        element_handle = None

            if locator is None and element_handle is None:
                # Last resort before giving up: some elements (esp. filter
                # chips whose count badge loads via a separate async
                # request) can still be mid-render even after all the
                # matchers above ran. Wait a bit longer and retry the
                # JS-normalized (exact/data-event) + count-chip matchers
                # once more before declaring NOT FOUND.
                # Lazy/virtualized lists (e.g. JU D set cards) may not
                # render the target until scrolled into view -- scroll
                # the whole page stepwise first, then search again.
                try:
                    await _bounded_evaluate(page, """
                        async () => {
                            const step = Math.max(300, window.innerHeight * 0.6, document.body.scrollHeight / 200);
                            let y = 0; let _n = 0; const _t0 = Date.now();
                            while (y < document.body.scrollHeight && _n++ < 250 && Date.now() - _t0 < 20000) {
                                y += step;
                                window.scrollTo(0, y);
                                await new Promise(r => setTimeout(r, 200));
                            }
                            window.scrollTo(0, 0);
                            for (const el of document.querySelectorAll('*')) { if (Date.now() - _t0 > 25000) break; if (el.scrollWidth > el.clientWidth + 20) { for (let x=0;x<el.scrollWidth && Date.now()-_t0<25000;x+=400){ el.scrollLeft=x; await new Promise(r=>setTimeout(r,40)); } el.scrollLeft=0; } }
                        }
                    """)
                except Exception:
                    pass
                await page.wait_for_timeout(3000)
                if _is_topicwise:
                    _st = await _topicwise_state(page, sub)
                    if _st.get("selected"):
                        processed_subs.append(sub)
                        logger.info(f"[/auto] step {i}/{total} sub={sub!r}: retry found chapter/question state -- subject already selected, success")
                        continue
                try:
                    element_handle = await _bounded_evaluate_handle(page, 
                        """(target) => {
                            const norm = s => (s || '').normalize('NFC').replace(/\\s+/g, ' ').trim();
                            const wanted = norm(target);
                            const all = Array.from(document.querySelectorAll('*'));
                            for (const el of all.reverse()) {
                                const ev = el.getAttribute && el.getAttribute('data-event');
                                if (ev && norm(ev).endsWith('_' + wanted)) return el;
                            }
                            for (const el of all) {
                                if (el.tagName === 'SCRIPT' || el.tagName === 'STYLE') continue;
                                if (norm(el.textContent) === wanted) return el;
                            }
                            const re = new RegExp('^' + wanted.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&') + '\\\\s*\\\\(?[0-9০-৯]*\\\\)?\\\\s*$');
                            let best = null, bestLen = Infinity;
                            for (const el of all) {
                                if (el.tagName === 'SCRIPT' || el.tagName === 'STYLE') continue;
                                const txt = norm(el.textContent);
                                if (re.test(txt) && txt.length < bestLen) {
                                    best = el; bestLen = txt.length;
                                }
                            }
                            return best;
                        }""",
                        sub,
                    )
                    is_null = await _bounded_evaluate(page, "(h) => h === null", element_handle)
                    if is_null:
                        element_handle = None
                    else:
                        match_method = "delayed-retry"
                        logger.info(f"[/auto] step {i}/{total} sub={sub!r}: matched after 6s delayed retry")
                except Exception:
                    element_handle = None

            if locator is None and element_handle is None and _is_topicwise:
                _st = await _topicwise_state(page, sub)
                if _st.get("selected"):
                    processed_subs.append(sub)
                    logger.info(f"[/auto] step {i}/{total} sub={sub!r}: not-found check found chapter/question state -- success, not an error")
                    continue
                await _topicwise_recover_subject_row(page, sub)
                element_handle = await _topicwise_find_subject(page, sub)
                if element_handle is not None:
                    match_method = "topicwise-subject-folded (not-found retry)"
                    logger.info(f"[/auto] step {i}/{total} sub={sub!r}: matched via topicwise folded search after subject-row recover")
            if locator is None and element_handle is None:
                try:
                    _candidates_dump = await _bounded_evaluate(page, 
                        """() => {
                            const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
                            const all = Array.from(document.querySelectorAll('button, a, [data-event], [role="button"]'));
                            const texts = [];
                            for (const el of all) {
                                const t = norm(el.textContent);
                                if (t && t.length < 40) texts.push(t);
                            }
                            return [...new Set(texts)].slice(0, 60);
                        }"""
                    )
                except Exception:
                    _candidates_dump = []
                try:
                    # Targeted probe: search the WHOLE document (any tag,
                    # no length/count cap) for any element whose own text
                    # contains a fragment of the wanted label -- catches
                    # cases where the real button got cut off the capped
                    # general dump above (e.g. buried among 50+ board-list
                    # cards that sort earlier in DOM order).
                    _fragment = sub[:4] if len(sub) >= 4 else sub
                    _targeted_probe = await _bounded_evaluate(page, 
                        """(frag) => {
                            const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
                            const all = Array.from(document.querySelectorAll('*'));
                            const out = [];
                            for (const el of all) {
                                if (el.tagName === 'SCRIPT' || el.tagName === 'STYLE') continue;
                                const own = norm(Array.from(el.childNodes).filter(n => n.nodeType === 3).map(n => n.textContent).join(''));
                                if (own.includes(frag)) {
                                    out.push({tag: el.tagName, text: norm(el.textContent).slice(0, 60), cls: (el.className || '').toString().slice(0, 80)});
                                }
                            }
                            return out.slice(0, 10);
                        }""",
                        _fragment,
                    )
                except Exception:
                    _targeted_probe = []
                if _is_topicwise:
                    logger.error(f"[/auto] topicwise NOT FOUND debug sub={sub!r} state={await _topicwise_state(page, sub)} chips={await _topicwise_chip_texts(page)} pill={await _topicwise_pill_debug(page, sub)} url={page.url}")
                logger.error(
                    f"[/auto] step {i}/{total} sub={sub!r} NOT FOUND. "
                    f"subject_context={current_subject!r}, "
                    f"processed_so_far={processed_subs}, "
                    f"known_subjects_in_map={list(KNOWN_CATEGORY_CARD_URLS.keys())}, "
                    f"visible_candidates={_candidates_dump}, "
                    f"targeted_probe={_targeted_probe}"
                )
                raise AutoScrapeError(
                    f"রান {run_no}/{run_total}, ধাপ {i}/{total}: \"{sub}\" নামে কোনো button/link পাওয়া যায়নি এই page-এ। "
                    f"বানান/স্পেসিং ঠিক আছে কিনা চেক করুন।"
                )
            logger.info(f"[/auto] step {i}/{total} sub={sub!r}: matched via {match_method}")
            _pre_url = page.url
            _pre_state = await _topicwise_state(page, sub) if _is_topicwise else {}
            async def _do_click(js_ancestor=False):
                if locator is not None:
                    if js_ancestor:
                        await locator.evaluate("el => { const t = el.closest('button,a,[role=button],[data-event]') || el; t.scrollIntoView({block:'center',inline:'center'}); t.click(); }")
                    else:
                        await locator.scroll_into_view_if_needed(timeout=5000)
                        await locator.click(timeout=CLICK_TIMEOUT_MS)
                else:
                    _el = element_handle.as_element()
                    if js_ancestor:
                        await _el.evaluate("el => { const t = el.closest('button,a,[role=button],[data-event]') || el.parentElement || el; t.scrollIntoView({block:'center',inline:'center'}); t.click(); }")
                    else:
                        await _el.evaluate("el => el.scrollIntoView({block:'center', inline:'center'})")
                        await _el.scroll_into_view_if_needed(timeout=5000)
                        await _el.click(timeout=CLICK_TIMEOUT_MS)
            async def _click_verified():
                # Poll for a real effect: navigation, topicwise chapter/
                # question state, count-tab gone, or body change.
                for _ in range(20):
                    await page.wait_for_timeout(500)
                    if page.url != _pre_url:
                        return True
                    if _is_topicwise:
                        _st = await _topicwise_state(page, sub)
                        if _st.get("selected"):
                            return True
                        _post_chips = _st.get("chapterChips") or []
                        if _topicwise_chips_changed(_pre_state, _st):
                            return True
                        if _pre_state.get("countTab") and not _st.get("countTab") and (
                                _st.get("backPill") or _st.get("chevronBack") or _st.get("svgBack")
                                or _post_chips != (_pre_state.get("chapterChips") or [])):
                            return True
                    else:
                        try:
                            _bl = await _bounded_evaluate(page, "() => document.body.innerText.length", timeout=5)
                        except Exception:
                            _bl = None
                        if _bl is not None and _pre_state.get("bodyLen") and abs(_bl - _pre_state["bodyLen"]) > 20:
                            return True
                return False
            if not _is_topicwise:
                try:
                    _pre_state = {"bodyLen": await _bounded_evaluate(page, "() => document.body.innerText.length", timeout=5)}
                except Exception:
                    _pre_state = {}
            _real_clicked = False
            if _is_topicwise:
                logger.warning(f"[/auto] topicwise debug BEFORE sub={sub!r} state={_pre_state} pill={await _topicwise_pill_debug(page, sub)}")
                try:
                    _real_clicked = await _topicwise_real_click(page, sub)
                except Exception as _re:
                    logger.warning(f"[/auto] topicwise real click failed: {_re}")
            if _real_clicked and await _click_verified():
                pass
            else:
              if _real_clicked:
                  logger.warning(f"[/auto] step {i}/{total} sub={sub!r}: real click unverified, falling back")
              try:
                await _do_click()
              except Exception as _ce:
                raise AutoScrapeError(f"রান {run_no}/{run_total}, ধাপ {i}/{total}: \"{sub}\" click timeout/fail: {_ce}")
              if not await _click_verified():
                  # Inner span may have swallowed the click -- retry on the
                  # clickable ancestor, then verify again before success.
                  logger.warning(f"[/auto] step {i}/{total} sub={sub!r}: click had no verified effect, retrying via clickable ancestor")
                  try:
                      await _do_click(js_ancestor=True)
                  except Exception as _ce:
                      raise AutoScrapeError(f"রান {run_no}/{run_total}, ধাপ {i}/{total}: \"{sub}\" click timeout/fail: {_ce}")
                  if not await _click_verified():
                      if _is_topicwise:
                          _ptr = await _topicwise_pointer_click(page, sub)
                          logger.warning(f"[/auto] topicwise pointer click sub={sub!r} result={_ptr}")
                          if _ptr and await _click_verified():
                              pass
                          else:
                            _st = await _topicwise_state(page, sub)
                            if _st.get("selected") or _topicwise_chips_changed(_pre_state, _st):
                              pass  # chapter/question present = success
                            else:
                              logger.error(f"[/auto] topicwise verify FAIL sub={sub!r} pre={_pre_state} post={_st} pill={await _topicwise_pill_debug(page, sub)}")
                              raise AutoScrapeError(f"রান {run_no}/{run_total}, ধাপ {i}/{total}: \"{sub}\" click-এর পর chapter/question আসেনি (verify fail)।")
                      else:
                          logger.warning(f"[/auto] step {i}/{total} sub={sub!r}: click effect unverified (same-page toggle?), continuing")
              await page.wait_for_timeout(400)  # small gap between multi-selects
            processed_subs.append(sub)

            # Save this successful (from-page, label) -> target-url match
            # to the permanent click-cache so future runs skip matching
            # entirely for this exact button. Best-effort -- never let a
            # cache-write failure interrupt the actual scrape.
            #
            # Skip saving if page.url is identical to the page we clicked
            # from: this happens when the click was a same-page filter/tab
            # toggle (no real navigation) or fired before navigation had
            # actually started -- caching it would create a useless
            # self-loop entry that later gets served instead of doing real
            # navigation, silently stranding future runs on the wrong page.
            if sub == "টপিক ভিত্তিক প্রশ্ন" and not await _subject_row_present(page):
                logger.warning(f"[/auto] step {i}/{total} sub={sub!r}: landed without subject row, NOT caching target {page.url}")
            elif page.url != _cache_from_url:
                try:
                    from core import auto_click_cache_set
                    await asyncio.wait_for(auto_click_cache_set(_cache_from_url, _cache_label, page.url), timeout=10)
                except Exception as e:
                    logger.warning(f"[/auto] auto_click_cache_set failed for {sub!r}: {e}")
            else:
                logger.info(f"[/auto] step {i}/{total} sub={sub!r}: URL unchanged after click, skipping cache save (avoids self-loop)")

        await page.wait_for_timeout(SETTLE_WAIT_MS)
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass  # some steps are pure client-side, no network wait needed

    # Wait for MCQ cards to finish loading (slow pages keep adding cards
    # after navigation "settles"), then expand AI ব্যাখ্যা before grabbing HTML.
    await _wait_for_mcq_count_stable(page, progress_cb=progress_cb, run_no=run_no, run_total=run_total)
    await _click_eye_icon_reveal(page, progress_cb=progress_cb, run_no=run_no, run_total=run_total)
    _diag_card_selector = "div.border.rounded-xl"
    try:
        pre_expand_count = await page.locator(_diag_card_selector).count()
        logger.info(f"[/auto] card count before AI ব্যাখ্যা expansion: {pre_expand_count}")
    except Exception:
        pre_expand_count = None
    try:
        await asyncio.wait_for(
            _expand_all_ai_explanations(page, progress_cb=progress_cb, run_no=run_no, run_total=run_total),
            timeout=180)
    except AutoScrapeError:
        raise
    except Exception as e:
        logger.warning(f"[/auto] ব্যাখ্যা expansion timed out/failed ({e}) -- capturing page as-is for CSV")
    try:
        post_expand_count = await page.locator(_diag_card_selector).count()
        logger.info(f"[/auto] card count after AI ব্যাখ্যা expansion: {post_expand_count} (was {pre_expand_count})")
        if pre_expand_count is not None and post_expand_count < pre_expand_count:
            logger.warning(f"[/auto] CARD COUNT DROPPED during AI ব্যাখ্যা expansion: {pre_expand_count} -> {post_expand_count} (lost {pre_expand_count - post_expand_count})")
    except Exception:
        pass

    # FINAL VERIFICATION PASS: right before capturing HTML, do one more
    # full top-to-bottom scroll + settle. _wait_for_mcq_count_stable's own
    # re-pass runs BEFORE AI-explanation expansion, which can itself
    # trigger further lazy-render/layout shifts that reveal a few more
    # cards lower on the page -- this catches exactly that gap so cards
    # near the end of a long list are never silently missing from the
    # final captured HTML.
    try:
        pre_final_count = await page.locator(_diag_card_selector).count()
        await _bounded_evaluate(page, "window.scrollTo(0, 0)")
        await page.wait_for_timeout(150)
        await _bounded_evaluate(page, """
            async () => {
                const step = Math.max(250, window.innerHeight * 0.5, document.body.scrollHeight / 400);
                let y = 0;
                const target = document.body.scrollHeight;
                let _n = 0; const _t0 = Date.now();
                    while (y < target && _n++ < 500 && Date.now() - _t0 < 35000) {
                    y = Math.min(y + step, target);
                    window.scrollTo(0, y);
                    await new Promise(r => setTimeout(r, 150));
                }
            }
        """)
        await page.wait_for_timeout(1000)  # let any late renders settle
        post_final_count = await page.locator(_diag_card_selector).count()
        if post_final_count > pre_final_count:
            logger.warning(f"[/auto] FINAL verification pass caught {post_final_count - pre_final_count} more card(s) ({pre_final_count} -> {post_final_count}) after AI ব্যাখ্যা expansion -- would have been missing without this pass")
            await page.wait_for_timeout(800)
        else:
            logger.info(f"[/auto] final verification pass: no change ({pre_final_count} cards, confirmed stable)")
        await _bounded_evaluate(page, "window.scrollTo(0, 0)")
    except Exception as e_final:
        logger.warning(f"[/auto] final verification pass failed (non-fatal): {e_final}")

    html = await asyncio.wait_for(page.content(), timeout=30)
    _parser_selector = "div[class*='rounded-xl'][class*='p-5'], div[class*='rounded-xl'][class*='pb-6']"
    try:
        final_card_count = await page.locator(_parser_selector).count()
        logger.info(f"[/auto] HTML captured with {final_card_count} card-like divs in final DOM (run {run_no}/{run_total})")
    except Exception:
        final_card_count = None

    # EXTRA SAFETY LOOP (additive -- doesn't remove/alter anything above):
    # re-check using the EXACT selector parse_mhtml_to_mcqs() itself uses
    # (the diagnostic selectors above use a looser "div.border.rounded-xl"
    # match, which can under/over-count vs the real parser). If one more
    # scroll pass still turns up MORE matching cards than what we just
    # captured, that means content was still settling -- re-capture the
    # HTML again (up to 2 extra tries) and keep whichever capture has the
    # most cards, so a late-rendering card near the end of a long list
    # can never end up missing from the final CSV.
    best_html, best_count = html, (final_card_count or 0)
    for _retry in range(2):
        try:
            await _bounded_evaluate(page, "window.scrollTo(0, 0)")
            await page.wait_for_timeout(150)
            await _bounded_evaluate(page, """
                async () => {
                    const step = Math.max(250, window.innerHeight * 0.5, document.body.scrollHeight / 400);
                    let y = 0;
                    const target = document.body.scrollHeight;
                    let _n = 0; const _t0 = Date.now();
                    while (y < target && _n++ < 500 && Date.now() - _t0 < 35000) {
                        y = Math.min(y + step, target);
                        window.scrollTo(0, y);
                        await new Promise(r => setTimeout(r, 150));
                    }
                }
            """)
            await page.wait_for_timeout(1200)
            recheck_count = await page.locator(_parser_selector).count()
            if recheck_count > best_count:
                logger.warning(f"[/auto] SAFETY RETRY {_retry+1}: found {recheck_count} cards (was {best_count}) -- recapturing HTML")
                await _bounded_evaluate(page, "window.scrollTo(0, 0)")
                await page.wait_for_timeout(150)
                new_html = await asyncio.wait_for(page.content(), timeout=30)
                best_html, best_count = new_html, recheck_count
            else:
                logger.info(f"[/auto] safety retry {_retry+1}: no improvement ({recheck_count} cards), stopping retries")
                break
        except Exception as e_retry:
            logger.warning(f"[/auto] safety retry {_retry+1} failed (non-fatal): {e_retry}")
            break
    html = best_html
    try:
        await _bounded_evaluate(page, "window.scrollTo(0, 0)")
    except Exception:
        pass

    # TAG-BASED VERIFICATION (the real bug-catching check): a plain card
    # COUNT can look "stable" even when a whole chunk of real MCQs failed
    # to render and the page just ends up with fewer total cards overall
    # (not a positional gap, since chorcha.net doesn't renumber -- it's
    # simply short by however many failed to load). Each real MCQ card
    # carries a stable "tag-cyan" span (e.g. "Din.B 25", "SB 23") that
    # uniquely identifies its source question, present ONLY on real MCQ
    # cards (never on parent/passage-only cards). Counting these tags is a
    # far more reliable signal than raw card count, since it's immune to
    # the parent/context-card accounting confusion entirely. Confirmed on
    # a real page: the full manually-saved page had 240 tagged cards, the
    # bot's own capture had only 226 -- 14 real MCQs missing despite the
    # total *card* count elsewhere looking self-consistent.
    async def _count_tagged_cards():
        try:
            return await _bounded_evaluate(page, """
                () => {
                    const cards = document.querySelectorAll(
                        "div[class*='rounded-xl'][class*='p-5'], div[class*='rounded-xl'][class*='pb-6']"
                    );
                    let n = 0;
                    for (const c of cards) {
                        if (c.querySelector("span[class*='tag-cyan']")) n++;
                    }
                    return n;
                }
            """)
        except Exception:
            return None

    async def _read_serial_numbers():
        # Universal check (doesn't depend on tag-cyan spans existing) --
        # reads each card's own leading number and returns only TOP-LEVEL
        # ones (skips nested "10.1"/"10.2" style, which aren't part of the
        # main sequence). If the page's own numbering has a gap (e.g.
        # ...23, 24, 36... skipping 25-35), that means real questions were
        # never rendered into the DOM at all.
        try:
            raw = await _bounded_evaluate(page, """
                () => {
                    const cards = document.querySelectorAll(
                        "div[class*='rounded-xl'][class*='p-5'], div[class*='rounded-xl'][class*='pb-6']"
                    );
                    const out = [];
                    for (const c of cards) {
                        const qd = c.querySelector("div[class*='font-medium']");
                        if (!qd) { continue; }
                        const t = qd.textContent || "";
                        const m = t.match(/^\\s*([0-9\\u09E6-\\u09EF]+)\\s*[\\.\\)\\-\\u0983:]/);
                        if (m) out.push(m[1]);
                    }
                    return out;
                }
            """)
        except Exception:
            return []
        bn2en = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
        nums = []
        for n in (raw or []):
            if "." in n:
                continue  # nested sub-question, not part of main sequence
            try:
                nums.append(int(n.translate(bn2en)))
            except ValueError:
                pass
        return nums

    async def _serial_gap_report():
        nums = await _read_serial_numbers()
        gaps = [(a, b) for a, b in zip(nums, nums[1:]) if b - a > 1]
        return gaps, len(nums)

    prev_tag_count = await _count_tagged_cards()
    prev_gaps, _ = await _serial_gap_report()
    for _tag_retry in range(3):
        if prev_tag_count is None and not prev_gaps:
            break
        try:
            await _bounded_evaluate(page, "window.scrollTo(0, 0)")
            await page.wait_for_timeout(200)
            await _bounded_evaluate(page, """
                async () => {
                    // Slow, fine-grained scroll -- last-resort pass
                    // specifically to give a lazy loader every chance to
                    // fire for cards that were missed the first time.
                    const step = Math.max(150, window.innerHeight * 0.3, document.body.scrollHeight / 400);
                    let y = 0;
                    const target = document.body.scrollHeight;
                    let _n = 0; const _t0 = Date.now();
                    while (y < target && _n++ < 500 && Date.now() - _t0 < 35000) {
                        y = Math.min(y + step, target);
                        window.scrollTo(0, y);
                        await new Promise(r => setTimeout(r, 220));
                    }
                }
            """)
            await page.wait_for_timeout(1500)
        except Exception as e_tag:
            logger.warning(f"[/auto] tag-verification scroll pass failed (non-fatal): {e_tag}")
            break
        new_tag_count = await _count_tagged_cards()
        if new_tag_count is None:
            break
        if new_tag_count > prev_tag_count:
            logger.warning(f"[/auto] TAG-VERIFICATION: found MORE real MCQ cards on retry {_tag_retry+1} ({prev_tag_count} -> {new_tag_count}) -- recapturing HTML (would have been missing without this pass)")
            prev_tag_count = new_tag_count
            html = await asyncio.wait_for(page.content(), timeout=30)
        else:
            logger.info(f"[/auto] tag-verification stable at {new_tag_count} real MCQ card(s) after retry {_tag_retry+1}, stopping")
            break
    else:
        logger.warning(f"[/auto] tag-verification count still changing after all retries (run {run_no}/{run_total}) -- proceeding with best available capture ({prev_tag_count} tagged cards)")

    return html.encode("utf-8"), processed_subs


async def run_auto_click_sequence(
    labels: list,
    progress_cb=None,
    on_run_complete=None,
    on_run_error=None,
    cancel_cb=None,
) -> list:
    """
    Launches a browser, restores session. `labels` may contain one or more
    runs separated by a line containing only "---" -- each run executes
    its own steps. When a run shares a leading sequence of identical steps
    with the immediately previous run (typical for the "OldName>NewName"
    sibling-topic shorthand, which only changes ONE step near the end),
    the shared prefix is NOT re-clicked from the homepage again -- instead
    the browser navigates back exactly enough steps to land back at the
    divergence point, then only the new/changed steps from there onward
    are clicked. This is both faster and avoids redundant navigation.

    Returns a list of HTML byte-strings, one per run (in order), each for
    direct DOM-based MCQ extraction via parse_mhtml_to_mcqs() — no
    screenshot / AI-vision needed.

    progress_cb(step_index, total_steps, label) -- optional async callback
    for live status updates in Telegram.

    on_run_complete(html_bytes, run_no, run_total) -- optional async
    callback fired immediately after each run's HTML is captured, so the
    caller can parse+send that run's CSV right away instead of waiting
    for every run to finish first.
    """
    cookies = _build_cookies_from_token(await _resolve_chorcha_token())
    if not cookies:
        raise AutoScrapeError(
            "Chorcha token সেট করা নেই। Owner /chorchatoken <token> দিয়ে নতুন token সেভ করুন।"
        )

    # Split into runs on a line containing only "---"
    runs = [[]]
    for raw_line in labels:
        if raw_line.strip() in ("---", "***"):
            runs.append([])
        else:
            runs[-1].append(raw_line)
    runs = [r for r in runs if any(l.strip() for l in r)]
    if not runs:
        raise AutoScrapeError("কোনো ধাপ পাওয়া যায়নি।")

    from playwright.async_api import async_playwright

    # Kept in sync with atlas_rayvila.py -- see that file for the full
    # story. --single-process/--no-zygote reliably SIGTRAP here in the
    # sandboxed container; --disable-crashpad-for-testing works around
    # Crashpad's blocked startup handshake instead.
    _launch_args = ["--no-sandbox", "--disable-setuid-sandbox",
                     "--disable-dev-shm-usage", "--disable-gpu",
                     "--disable-crashpad-for-testing"]

    async with async_playwright() as pw:
        try:
            browser = await asyncio.wait_for(
                pw.chromium.launch(headless=True, args=_launch_args), timeout=90)
        except Exception as e:
            import os
            sys_chromium = os.environ.get("CHROMIUM_PATH")
            logger.warning(
                f"[autoscrape] bundled Chromium launch failed ({e}); "
                f"retrying with system chromium at {sys_chromium!r}"
            )
            if not sys_chromium:
                raise
            browser = await asyncio.wait_for(pw.chromium.launch(
                headless=True, executable_path=sys_chromium, args=_launch_args
            ), timeout=90)
        try:
            context = await asyncio.wait_for(
                browser.new_context(viewport={"width": 1280, "height": 900}), timeout=60)
            await asyncio.wait_for(context.add_cookies(cookies), timeout=30)
            page = await asyncio.wait_for(context.new_page(), timeout=60)

            html_results = []
            run_failures = []
            run_total = len(runs)
            prev_run_lines = None  # the previous run's raw `lines` list, for prefix comparison
            prev_processed_subs = []  # processed_subs history at the end of the previous run
            for run_no, run_lines in enumerate(runs, 1):
                common_prefix = 0
                if prev_run_lines is not None:
                    for a, b in zip(prev_run_lines, run_lines):
                        if a.strip() == b.strip():
                            common_prefix += 1
                        else:
                            break

                # NOTE: previously this reused a shared prefix with
                # go_back() instead of re-clicking from the homepage.
                # go_back() replays browser history, which does not
                # reliably restore in-page JS/DOM state on this SPA --
                # divergent-step clicks after a go_back() chain could land
                # on stale state and fail to find the target button even
                # though the same label works fine as a fresh direct run.
                # Always restart fresh from the homepage and re-click the
                # full step sequence for every run; slower per-run but
                # matches the reliability of a standalone /auto run.
                try:
                    if page.is_closed():
                        page = await asyncio.wait_for(context.new_page(), timeout=60)
                    try:
                        await page.goto(CHORCHA_BASE_URL, wait_until="domcontentloaded", timeout=20000)
                    except Exception:
                        await page.goto(CHORCHA_BASE_URL, wait_until="domcontentloaded", timeout=20000)
                    await page.wait_for_timeout(SETTLE_WAIT_MS)
                except Exception as e:
                    logger.error(f"[/auto] run {run_no}/{run_total} start-page failed, continuing: {e}")
                    run_failures.append((run_no, f"রান {run_no}/{run_total} শুরু ব্যর্থ: {e}"))
                    if on_run_error:
                        try:
                            await asyncio.wait_for(on_run_error(f"রান {run_no}/{run_total} শুরু ব্যর্থ: {e}", run_no, run_total), timeout=60)
                        except Exception:
                            pass
                    prev_run_lines = run_lines
                    continue

                # Per-run isolation (2026-12-25 JU D fix): one run
                # failing (button not found, timeout, ...) must NOT
                # kill the remaining runs in a ---/*** sequence.
                # Report that run's error and continue with the next.
                _main_task = asyncio.current_task()
                async def _heartbeat(_rn=run_no, _t0=time.monotonic(), _mt=_main_task):
                    _tick = 0
                    while True:
                        await asyncio.sleep(10)
                        _tick += 1
                        # /cancel used to only surface at the next progress
                        # call -- a step stuck in Playwright/Telegram never
                        # reached one. Cancel the run task directly.
                        if cancel_cb is not None:
                            try:
                                _cancelled = bool(cancel_cb())
                            except Exception:
                                _cancelled = False
                            if _cancelled and _mt is not None and not _mt.done():
                                logger.warning(f"[/auto] cancel flag seen by heartbeat run {_rn} -- cancelling run task")
                                _mt.cancel()
                                return
                        if _tick % 3 == 0:
                            await _safe_progress(progress_cb, 0, 0,
                                f"[run {_rn}/{run_total}] চলছে... {int(time.monotonic() - _t0)}s পার হয়েছে")
                _hb_task = asyncio.ensure_future(_heartbeat())
                try:
                    html, processed_subs_this_run = await asyncio.wait_for(
                        _run_single_sequence(
                            page, run_lines, progress_cb, run_no, run_total,
                            skip_from_line=0, seed_processed_subs=[],
                        ), timeout=1500)
                except AutoScrapeError as e:
                    if str(e).startswith("🛑"):
                        raise  # /cancel stops everything
                    logger.error(f"[/auto] run {run_no}/{run_total} failed, continuing with next run: {e}")
                    run_failures.append((run_no, str(e)))
                    if on_run_error:
                        try:
                            await asyncio.wait_for(on_run_error(str(e), run_no, run_total), timeout=60)
                        except Exception:
                            pass
                    prev_run_lines = run_lines
                    continue
                except Exception as e:
                    logger.error(f"[/auto] run {run_no}/{run_total} failed ({type(e).__name__}: {e}), continuing with next run")
                    run_failures.append((run_no, f"রান {run_no}/{run_total} ব্যর্থ: {e}"))
                    if on_run_error:
                        try:
                            await asyncio.wait_for(on_run_error(f"রান {run_no}/{run_total} ব্যর্থ: {e}", run_no, run_total), timeout=60)
                        except Exception:
                            pass
                    prev_run_lines = run_lines
                    continue
                finally:
                    _hb_task.cancel()
                html_results.append(html)
                prev_run_lines = run_lines
                prev_processed_subs = processed_subs_this_run

                if on_run_complete:
                    try:
                        # Parse+CSV+Telegram for one run must not stall
                        # every later run forever (was unbounded).
                        await asyncio.wait_for(on_run_complete(html, run_no, run_total), timeout=900)
                    except AutoScrapeError as e:
                        if str(e).startswith("🛑"):
                            raise
                        logger.warning(f"[/auto] on_run_complete callback failed for run {run_no}: {e}")
                    except Exception as e:
                        logger.warning(f"[/auto] on_run_complete callback failed for run {run_no}: {e}")

            if run_failures and not html_results:
                raise AutoScrapeError(
                    "সব run ব্যর্থ হয়েছে:\n" +
                    "\n".join(f"• রান {n}: {m}" for n, m in run_failures))
            return html_results
        finally:
            try:
                await asyncio.wait_for(browser.close(), timeout=15)
            except Exception:
                pass
