"""The engine's own page scripts: accessibility snapshot, element facts, page state.

These are **fixed, engine-owned** scripts. There is no JavaScript-evaluation tool for
model runs (ADR-0005); the model only ever sees the snapshot these scripts produce.
Everything they read from the page is untrusted text (S3).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from .classify import ElementFacts
from .walls import PageMarkers

__all__ = [
    "BOX_TARGETS_JS",
    "CLICK_POINT_JS",
    "COLLECT_JS",
    "FACTS_JS",
    "PAGE_JS",
    "ClickPoint",
    "FrameState",
    "PageState",
    "RawNode",
    "click_point_from_js",
    "facts_from_js",
    "page_state_from_js",
    "raw_nodes_from_js",
]

_HELPERS = r"""
const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().slice(0, 200);
const isVisible = (el) => {
  if (!(el instanceof Element)) return false;
  const st = getComputedStyle(el);
  if (st.display === 'none' || st.visibility === 'hidden' || st.visibility === 'collapse') return false;
  if (parseFloat(st.opacity || '1') === 0) return false;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
};
const textOf = (el) => norm((el && (el.innerText || el.textContent)) || '');
// Web components (SAP UI5 date pickers, seen live) keep their inputs in open shadow
// roots: these helpers walk through them; closed roots stay out of reach.
const hostOf = (el) => { const r = el.getRootNode(); return (r instanceof ShadowRoot) ? r.host : null; };
const parentDeep = (el) => el.parentElement || hostOf(el);
const closestDeep = (el, sel) => {
  for (let n = el; n; n = hostOf(n)) { const c = n.closest(sel); if (c) return c; }
  return null;
};
const containsDeep = (a, b) => { for (let n = b; n; n = parentDeep(n)) if (n === a) return true; return false; };
const deepAll = (sel, root, out = []) => {
  if (root.shadowRoot) deepAll(sel, root.shadowRoot, out);
  for (const el of root.querySelectorAll('*')) {
    if (el.matches(sel)) out.push(el);
    if (el.shadowRoot) deepAll(sel, el.shadowRoot, out);
  }
  return out;
};
const hostLabel = (el) => {
  for (let h = hostOf(el); h; h = hostOf(h)) {
    const t = h.getAttribute('accessible-name') || h.getAttribute('aria-label') || h.getAttribute('title');
    if (t && t.trim()) return norm(t);
  }
  return '';
};
const byIds = (el, ids) => {
  const root = el.getRootNode();
  return ids.split(/\s+/).map((id) => (root.getElementById ? root.getElementById(id) : null) ||
    document.getElementById(id)).filter(Boolean).map(textOf).join(' ');
};
const typeOf = (el) => (el.getAttribute('type') || '').toLowerCase();
const tagOf = (el) => el.tagName.toLowerCase();
// A custom-styled checkbox or radio (seen live: MUI on TurboHire, HuntingCube): the input
// is transparent or takes no pointer events, and a styled box drawn next to it or around
// it is what a person sees and clicks: its next sibling, else a wrapper (two levels, never
// past its label), holding no other control and no link.
const boxOf = (el) => {
  const lone = (n) => !!n && isVisible(n) && !n.matches('a[href],button') &&
    !n.querySelector('a[href],button,select,textarea') &&
    [...n.querySelectorAll('input')].every((i) => i === el);
  if (lone(el.nextElementSibling)) return el.nextElementSibling;
  let p = el.parentElement;
  for (let i = 0; p && i < 2 && tagOf(p) !== 'label'; i++, p = p.parentElement) {
    if (lone(p)) return p;
  }
  return null;
};
const accName = (el) => {
  const lb = el.getAttribute('aria-labelledby');
  if (lb) { const t = byIds(el, lb); if (t) return norm(t); }
  const al = el.getAttribute('aria-label');
  if (al && al.trim()) return norm(al);
  const tag = tagOf(el); const type = typeOf(el);
  if (tag === 'input' && ['submit', 'button', 'reset'].includes(type)) {
    return norm(el.value || (type === 'submit' ? 'Submit' : type));
  }
  if (tag === 'input' && type === 'image') return norm(el.alt || el.value || 'Submit');
  if (['input', 'select', 'textarea'].includes(tag)) {
    if (el.labels && el.labels.length) {
      const t = [...el.labels].map(textOf).join(' '); if (t) return norm(t);
    }
    const wrap = el.closest('label'); if (wrap) return textOf(wrap);
    const host = hostLabel(el); if (host) return host;
    const hint = norm(el.getAttribute('placeholder') || el.getAttribute('title') || '');
    const own = hint || norm(el.getAttribute('name') || '');
    // A checkbox with no label and only an id for a name ("172" on Avature,
    // "termsCondition1" on TurboHire, seen live): the text beside it says what it is
    // ("I accept the Candidate Privacy Policy"), from the nearest wrapper that holds no
    // other field. Checkboxes only: a radio's own value ("1" on a rating scale) is its name.
    if (type === 'checkbox' && !/[a-z]/i.test(hint)) {
      let p = el.parentElement;
      for (let i = 0; p && i < 3; i++, p = p.parentElement) {
        if ([...p.querySelectorAll('input:not([type=hidden]),select,textarea')].some((f) => f !== el)) break;
        const t = textOf(p);
        if (/[a-z]/i.test(t)) return t.length <= 300 ? t : own;
      }
    }
    // A hidden file input with no label behind its own "Upload resume" button (a
    // drop zone, seen live on Cutshort): the button beside it says what it takes.
    if (type === 'file' && !/[a-z]/i.test(own)) {
      let p = el.parentElement;
      for (let i = 0; p && i < 2 && p !== document.body; i++, p = p.parentElement) {
        if ([...p.querySelectorAll('input[type=file]')].some((f) => f !== el)) break;
        for (const b of p.querySelectorAll('button,[role=button],a,label')) {
          const t = accName(b);
          if (/[a-z]/i.test(t) && t.length <= 80) return t;
        }
        const t = textOf(p);
        if (/[a-z]/i.test(t) && t.length <= 120) return t;
      }
      return own || 'file upload';
    }
    return own;
  }
  if (['fieldset'].includes(tag)) { const lg = el.querySelector('legend'); if (lg) return textOf(lg); }
  if (tag === 'img') return norm(el.alt);
  const t = textOf(el); if (t) return t;
  return norm(el.getAttribute('title') || el.getAttribute('value') || '');
};
const roleOf = (el) => {
  const r = (el.getAttribute('role') || '').trim().split(/\s+/)[0];
  if (r) return r;
  const tag = tagOf(el); const type = typeOf(el) || 'text';
  if (tag === 'a' && el.hasAttribute('href')) return 'link';
  // An anchor with no href wired up as a control (focusable or with its own onclick):
  // Avature's "From Computer" upload trigger, seen live, was missing from the snapshot.
  if (tag === 'a' && (el.hasAttribute('tabindex') || el.hasAttribute('onclick'))) return 'button';
  if (tag === 'button') return 'button';
  if (tag === 'select') return el.multiple ? 'listbox' : 'combobox';
  if (tag === 'textarea') return 'textbox';
  if (tag === 'input') {
    if (['submit', 'button', 'reset', 'image'].includes(type)) return 'button';
    if (type === 'checkbox') return 'checkbox';
    if (type === 'radio') return 'radio';
    if (type === 'file') return 'file';
    if (type === 'hidden') return '';
    if (type === 'number') return 'spinbutton';
    if (type === 'range') return 'slider';
    return 'textbox';
  }
  if (/^h[1-6]$/.test(tag)) return 'heading';
  if (tag === 'form') return 'form';
  if (tag === 'dialog') return 'dialog';
  if (tag === 'fieldset') return 'group';
  if (el.isContentEditable) return 'textbox';
  return '';
};
const INTERACTIVE = 'button,a[href],a[tabindex],a[onclick],input,select,textarea,label,[role=button],[role=link],' +
  '[role=checkbox],[role=radio],[role=option],[role=combobox],[role=menuitem],[role=tab],' +
  '[role=switch],[role=textbox],[contenteditable=""],[contenteditable="true"]';
const isSubmitControl = (c) => {
  if (!c) return false;
  const tag = tagOf(c); const type = typeOf(c);
  if (tag === 'button') return (type === '' || type === 'submit') && !!c.form;
  return tag === 'input' && (type === 'submit' || type === 'image');
};
const isScripted = (el) => {
  // A non-semantic element wired up as a control: an onclick attribute, or its own
  // pointer cursor (not one inherited from a parent).
  if (el.hasAttribute('onclick')) return true;
  const cur = getComputedStyle(el).cursor;
  if (cur !== 'pointer') return false;
  const p = el.parentElement;
  return !p || getComputedStyle(p).cursor !== 'pointer';
};
const stableSelector = (el) => {
  const tag = tagOf(el);
  if (hostOf(el)) {
    // Inside a shadow root ids and names are local: only the role and name are stable.
    const r0 = roleOf(el); const n0 = accName(el);
    return (r0 && n0) ? 'role=' + r0 + '[name="' + n0.replace(/"/g, '\\"') + '"]' : '';
  }
  const id = el.getAttribute('id');
  if (id && document.querySelectorAll('#' + CSS.escape(id)).length === 1) return 'css=#' + CSS.escape(id);
  const aid = el.getAttribute('data-automation-id');
  if (aid) return 'css=' + tag + '[data-automation-id="' + aid.replace(/"/g, '\\"') + '"]';
  const name = el.getAttribute('name');
  if (name) {
    let sel = tag + '[name="' + name.replace(/"/g, '\\"') + '"]';
    if (['radio', 'checkbox'].includes(typeOf(el)) && el.value) sel += '[value="' + el.value.replace(/"/g, '\\"') + '"]';
    return 'css=' + sel;
  }
  const role = roleOf(el); const an = accName(el);
  if (role && an) return 'role=' + role + '[name="' + an.replace(/"/g, '\\"') + '"]';
  return '';
};
const factsOf = (raw) => {
  let el = raw.closest(INTERACTIVE) || raw;
  const tag = tagOf(el); const type = typeOf(el);
  let labelForSubmit = false;
  if (tag === 'label') {
    const c = el.control;
    if (c && isSubmitControl(c)) labelForSubmit = true;
    else if (c) el = c;
  }
  const t2 = tagOf(el); const ty2 = typeOf(el);
  const labels = el.labels ? [...el.labels] : [];
  // The attribute, not form.action: an input named "action" would clobber the property.
  const owner = el.form || closestDeep(el, 'form');
  let formAction = '';
  try {
    // A submit button's own formaction attribute overrides its form's action.
    const raw = el.hasAttribute('formaction') ? el.getAttribute('formaction')
      : (owner ? owner.getAttribute('action') : null);
    formAction = raw ? new URL(raw, document.baseURI).href : '';
  } catch (e) { formAction = 'invalid:'; }
  // The account button this control is, or the one a Workday click_filter overlay covers
  // (its parent's only button), and the fields around the nearest password input.
  let accountBtn = null;
  if (el.getAttribute('data-automation-id') === 'click_filter') {
    const kids = el.parentElement ? [...el.parentElement.children].filter((c) => tagOf(c) === 'button') : [];
    if (kids.length === 1) accountBtn = kids[0];
  } else if (t2 === 'button' || (t2 === 'input' && ['submit', 'button'].includes(ty2))) {
    accountBtn = el;
  }
  let scope = owner;
  if (!scope || !scope.querySelector('input[type=password]')) {
    scope = null;
    let n = (accountBtn || el).parentElement;
    for (let i = 0; n && i < 12; i += 1, n = n.parentElement) {
      if (n.querySelector('input[type=password]')) { scope = n; break; }
    }
  }
  let scopePasswords = 0; let scopeIdentity = 0; let scopeOther = 0;
  if (scope) {
    for (const f of scope.querySelectorAll('input,select,textarea')) {
      const ft = tagOf(f) === 'input' ? typeOf(f) : tagOf(f);
      if (ft === 'password') scopePasswords += 1;
      else if (['email', 'text', ''].includes(ft)) scopeIdentity += 1;
      else if (!['checkbox', 'hidden', 'submit', 'button'].includes(ft)) scopeOther += 1;
    }
  }
  return {
    tag: t2, type: t2 === 'button' ? (ty2 || (el.form ? 'submit' : 'button')) : ty2,
    role: roleOf(el), name: accName(el),
    in_form: !!owner,
    in_dialog: !!closestDeep(el, 'dialog,[role=dialog],[role=alertdialog]'),
    href: (t2 === 'a' && el.href) ? el.href : null,
    editable: (['input', 'textarea'].includes(t2) && !['checkbox', 'radio', 'file', 'submit',
      'button', 'image', 'reset', 'hidden'].includes(ty2)) || el.isContentEditable,
    multiline: t2 === 'textarea' || el.isContentEditable,
    password: t2 === 'input' && ty2 === 'password',
    file_input: t2 === 'input' && ty2 === 'file',
    label_for_submit: labelForSubmit,
    visible: isVisible(el), label_visible: labels.some(isVisible),
    disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
    frame_url: location.href, stable_selector: stableSelector(el), form_action: formAction,
    raw_href: el.hasAttribute('href') ? (el.getAttribute('href') || '') : null,
    scripted: isScripted(el),
    autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase().slice(0, 60),
    inputmode: (el.getAttribute('inputmode') || '').toLowerCase().slice(0, 20),
    haspopup: (el.getAttribute('aria-haspopup') || '').toLowerCase().slice(0, 20),
    max_length: (t2 === 'input' && typeof el.maxLength === 'number') ? el.maxLength : -1,
    password_fields: owner ? owner.querySelectorAll('input[type=password]').length : 0,
    dom_id: (el.getAttribute('id') || '').slice(0, 80),
    account_button_id: accountBtn ? (accountBtn.getAttribute('data-automation-id') || '').slice(0, 80) : '',
    account_button_text: accountBtn ? (accountBtn.textContent || '').trim().slice(0, 80) : '',
    scope_passwords: scopePasswords,
    scope_identity_fields: scopeIdentity,
    scope_other_fields: scopeOther,
  };
};
"""

COLLECT_JS = (
    "(maxNodes) => {"
    + _HELPERS
    + r"""
  const INCLUDE = new Set(['link', 'button', 'textbox', 'searchbox', 'combobox', 'listbox',
    'checkbox', 'radio', 'file', 'slider', 'spinbutton', 'switch', 'heading', 'form', 'dialog',
    'alertdialog', 'group', 'radiogroup', 'alert', 'option', 'menuitem', 'tab']);
  const CONTAINERS = new Set(['form', 'dialog', 'alertdialog', 'group', 'radiogroup']);
  const all = deepAll('a[href],a[tabindex],a[onclick],button,input,select,textarea,[role],' +
    '[contenteditable=""],[contenteditable="true"],h1,h2,h3,h4,h5,h6,form,dialog,fieldset', document);
  const elements = []; const info = []; const kept = new Set(); let truncated = false;
  for (const el of all) {
    const role = roleOf(el);
    if (!INCLUDE.has(role)) continue;
    const tag = tagOf(el); const type = typeOf(el);
    let shown = isVisible(el);
    if (!shown && (type === 'file')) shown = true;
    if (!shown && ['radio', 'checkbox'].includes(type)) {
      const st = getComputedStyle(el);
      shown = [...(el.labels || [])].some(isVisible) ||
        (st.display !== 'none' && st.visibility !== 'hidden' && !!boxOf(el));
    }
    if (!shown && CONTAINERS.has(role)) shown = el.getClientRects().length > 0;
    if (!shown) continue;
    if (role === 'group' && !el.querySelector('input,select,textarea,button')) continue;
    if (elements.length >= maxNodes) { truncated = true; break; }
    let depth = 0; let p = parentDeep(el);
    while (p) { if (kept.has(p)) depth += 1; p = parentDeep(p); }
    if (CONTAINERS.has(role)) kept.add(el);
    let value = null; let checked = null; let options = [];
    if (tag === 'select') {
      value = el.selectedIndex >= 0 ? norm(el.options[el.selectedIndex].text) : null;
      options = [...el.options].slice(0, 300).map((o) => norm(o.text));
    } else if (['radio', 'checkbox'].includes(type)) {
      checked = !!el.checked;
    } else if (tag === 'input' || tag === 'textarea') {
      value = type === 'password' ? null : (el.value || '').slice(0, 300);
    } else if (role === 'checkbox' || role === 'radio' || role === 'switch') {
      checked = el.getAttribute('aria-checked') === 'true';
    }
    elements.push(el);
    info.push({
      role, name: accName(el), value, checked, options, depth,
      required: !!(el.required || el.getAttribute('aria-required') === 'true'),
      disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
      otp: (el.getAttribute('autocomplete') || '').toLowerCase().includes('one-time-code'),
      facts: factsOf(el),
    });
  }
  return { elements, info, truncated };
}"""
)
"""Collect the accessibility snapshot of one frame: ``(maxNodes) => {elements, info, truncated}``."""

FACTS_JS = "(raw) => {" + _HELPERS + "\n  return factsOf(raw);\n}"
"""Read the gate facts of one element (or its closest interactive ancestor)."""

PAGE_JS = (
    "(maxChars) => {"
    + _HELPERS
    + r"""
  const text = document.body ? (document.body.innerText || '').slice(0, maxChars) : '';
  const headings = [...document.querySelectorAll('h1,h2,h3,h4,[role=heading],legend')]
    .filter(isVisible).map(textOf).filter(Boolean).slice(0, 60);
  const widgets = [];
  for (const f of document.querySelectorAll('iframe')) {
    if (!isVisible(f)) continue;
    const src = (f.getAttribute('src') || '').toLowerCase();
    const r = f.getBoundingClientRect();
    if (src.includes('recaptcha') && (src.includes('bframe') ||
        (src.includes('anchor') && !src.includes('size=invisible')))) widgets.push('recaptcha');
    else if (src.includes('hcaptcha') && !src.includes('size=invisible') && r.height > 40) widgets.push('hcaptcha');
    else if (src.includes('challenges.cloudflare.com')) widgets.push('turnstile');
    else if (src.includes('arkoselabs') || src.includes('funcaptcha')) widgets.push('arkose');
    else if (src.includes('captcha-delivery') || src.includes('datadome')) widgets.push('datadome');
  }
  const sel = '.g-recaptcha,.h-captcha,.cf-turnstile,#px-captcha,[data-captcha],' +
    '[id*="captcha" i],[class*="captcha" i]';
  for (const el of document.querySelectorAll(sel)) {
    if (!isVisible(el) || el.closest('.grecaptcha-badge')) continue;
    if ((el.getAttribute('data-size') || '').toLowerCase() === 'invisible') continue;
    if (el.getBoundingClientRect().height < 30) continue;
    widgets.push(el.id || (typeof el.className === 'string' ? el.className.split(' ')[0] : 'captcha'));
  }
  const password = deepAll('input[type=password]', document).some(isVisible);
  const vals = deepAll('input,select,textarea', document).map((e) => {
    const ty = typeOf(e);
    if (ty === 'checkbox' || ty === 'radio') return e.checked ? '1' : '0';
    if (ty === 'password') return String((e.value || '').length);
    return e.value || '';
  }).join('\u001f');
  const s = location.href + '\u001e' + text + '\u001e' + vals;
  let h = 0x811c9dc5;
  for (let i = 0; i < s.length; i += 1) { h ^= s.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; }
  return { url: location.href, title: document.title || '', text, headings,
    captcha_widget: widgets.length > 0, widgets: widgets.slice(0, 5), password_field: password,
    fingerprint: h.toString(16) + ':' + s.length };
}"""
)
"""Read the page state: ``(maxChars) => {url, title, text, headings, markers, fingerprint}``."""

CLICK_POINT_JS = (
    "(e) => {"
    + _HELPERS
    + r"""
  // At once, even on a page that scrolls smoothly: the box is read right after.
  const root = document.documentElement; const sb = root.style.scrollBehavior;
  root.style.scrollBehavior = 'auto';
  if (e.scrollIntoViewIfNeeded) e.scrollIntoViewIfNeeded(true);
  else e.scrollIntoView({ block: 'center', inline: 'center' });
  root.style.scrollBehavior = sb;
  const inner = deepAll('button,input,a,label,[role],[onclick]', e).slice(0, 80).map(factsOf);
  const r = e.getBoundingClientRect();
  const left = Math.max(r.left, 0); const top = Math.max(r.top, 0);
  const right = Math.min(r.right, window.innerWidth);
  const bottom = Math.min(r.bottom, window.innerHeight);
  if (right <= left || bottom <= top) return { point: null, hit: null, inside: false, inner };
  const x = (left + right) / 2; const y = (top + bottom) / 2;
  // The document answers with a shadow host: follow it down to the element really hit.
  let hit = document.elementFromPoint(x, y);
  while (hit && hit.shadowRoot) {
    const d = hit.shadowRoot.elementFromPoint(x, y);
    if (!d || d === hit) break;
    hit = d;
  }
  const cs = getComputedStyle(e);
  const bl = parseFloat(cs.borderLeftWidth) || 0; const bt = parseFloat(cs.borderTopWidth) || 0;
  return { point: { x: x - r.left - bl, y: y - r.top - bt }, hit: hit ? factsOf(hit) : null,
    inside: !!hit && containsDeep(e, hit), inner };
}"""
)
"""Where a click on one element lands: the centre of its visible box (relative to its
padding box, as Playwright's ``position`` wants it), the gate facts of the element at
that point (``elementFromPoint``) and of every control inside the element."""

BOX_TARGETS_JS = (
    "(e) => {"
    + _HELPERS
    + r"""
  if (e.scrollIntoViewIfNeeded) e.scrollIntoViewIfNeeded(true);
  else e.scrollIntoView({ block: 'center', inline: 'center' });
  const out = [];
  const r = e.getBoundingClientRect();
  if (r.width > 0 && r.height > 0) {
    const x = r.left + r.width / 2; const y = r.top + r.height / 2;
    let hit = document.elementFromPoint(x, y);
    while (hit && hit.shadowRoot) {
      const d = hit.shadowRoot.elementFromPoint(x, y);
      if (!d || d === hit) break;
      hit = d;
    }
    if (hit === e) out.push(e);
  }
  const box = boxOf(e);
  if (box) out.push(box);
  for (const l of (e.labels || [])) if (isVisible(l) && !out.includes(l)) out.push(l);
  return out;
}"""
)
"""What to click to tick one radio or checkbox input, in order: the input itself when it
is the element at its own centre, the styled box that stands for it (see ``boxOf``),
then its visible labels."""


@dataclass(frozen=True, slots=True)
class FrameState:
    """One pinned child frame as the gate sees it (Greenhouse embeds, iCIMS iframes)."""

    url: str
    text: str
    headings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PageState:
    """The page as the gate sees it (URL, visible text, headings, wall markers).

    ``url``, ``text`` and ``headings`` are the main frame's; ``frames`` holds every
    pinned child frame, ``markers`` and ``fingerprint`` cover all of them.
    """

    url: str
    title: str
    text: str
    headings: tuple[str, ...]
    markers: PageMarkers
    fingerprint: str
    frames: tuple[FrameState, ...] = ()

    @property
    def documents(self) -> list[tuple[str, str]]:
        """``(url, text)`` of the main frame and every pinned child frame."""
        return [(self.url, self.text), *((f.url, f.text) for f in self.frames)]

    def headings_for(self, frame_url: str | None) -> list[str]:
        """The main frame's headings plus those of the child frame at ``frame_url``."""
        headings = list(self.headings)
        if frame_url and frame_url != self.url:
            for frame in self.frames:
                if frame.url == frame_url:
                    headings.extend(frame.headings)
        return headings

    def with_frames(self, children: list[PageState]) -> PageState:
        """Merge the states of pinned child frames into this main-frame state."""
        if not children:
            return self
        markers = PageMarkers(
            captcha_widget=self.markers.captcha_widget
            or any(c.markers.captcha_widget for c in children),
            password_field=self.markers.password_field
            or any(c.markers.password_field for c in children),
            widgets=(*self.markers.widgets, *(w for c in children for w in c.markers.widgets))[:5],
        )
        return PageState(
            url=self.url,
            title=self.title,
            text=self.text,
            headings=self.headings,
            markers=markers,
            fingerprint="|".join([self.fingerprint, *(c.fingerprint for c in children)]),
            frames=tuple(FrameState(c.url, c.text, c.headings) for c in children),
        )


@dataclass(frozen=True, slots=True)
class ClickPoint:
    """Result of :data:`CLICK_POINT_JS` for one element."""

    position: tuple[float, float] | None
    """Click offset from the element's padding box, or None when it is off screen."""
    hit: ElementFacts | None
    """Gate facts of the (closest control of the) element at the click point."""
    inside: bool
    """True when the element at the click point is the target or inside it."""
    inner: tuple[ElementFacts, ...]
    """Gate facts of the controls inside the target."""


@dataclass(frozen=True, slots=True)
class RawNode:
    """One snapshot node before ref assignment."""

    role: str
    name: str
    value: str | None
    checked: bool | None
    options: tuple[str, ...]
    depth: int
    required: bool
    disabled: bool
    facts: ElementFacts
    otp: bool = False
    """The field is an ``autocomplete=one-time-code`` field: its value is never shown."""


def _str(data: dict[str, Any], key: str, default: str = "") -> str:
    value = data.get(key)
    return value if isinstance(value, str) else default


def _bool(data: dict[str, Any], key: str) -> bool:
    return bool(data.get(key))


def _int(data: dict[str, Any], key: str, default: int = 0) -> int:
    value = data.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def facts_from_js(raw: object) -> ElementFacts:
    """Build :class:`ElementFacts` from the ``FACTS_JS`` result."""
    data = cast("dict[str, Any]", raw) if isinstance(raw, dict) else {}
    href = data.get("href")
    raw_href = data.get("raw_href")
    max_length = data.get("max_length")
    password_fields = data.get("password_fields")
    return ElementFacts(
        tag=_str(data, "tag"),
        type=_str(data, "type"),
        role=_str(data, "role"),
        name=_str(data, "name"),
        in_form=_bool(data, "in_form"),
        in_dialog=_bool(data, "in_dialog"),
        href=href if isinstance(href, str) else None,
        editable=_bool(data, "editable"),
        multiline=_bool(data, "multiline"),
        password=_bool(data, "password"),
        file_input=_bool(data, "file_input"),
        label_for_submit=_bool(data, "label_for_submit"),
        visible=_bool(data, "visible") or _bool(data, "label_visible"),
        disabled=_bool(data, "disabled"),
        frame_url=_str(data, "frame_url"),
        stable_selector=_str(data, "stable_selector"),
        form_action=_str(data, "form_action"),
        raw_href=raw_href if isinstance(raw_href, str) else None,
        scripted=_bool(data, "scripted"),
        autocomplete=_str(data, "autocomplete"),
        inputmode=_str(data, "inputmode"),
        haspopup=_str(data, "haspopup"),
        max_length=max_length if isinstance(max_length, int) else -1,
        password_fields=password_fields if isinstance(password_fields, int) else 0,
        dom_id=_str(data, "dom_id"),
        account_button_id=_str(data, "account_button_id"),
        account_button_text=_str(data, "account_button_text"),
        scope_passwords=_int(data, "scope_passwords"),
        scope_identity_fields=_int(data, "scope_identity_fields"),
        scope_other_fields=_int(data, "scope_other_fields", -1),
    )


def click_point_from_js(raw: object) -> ClickPoint:
    """Build :class:`ClickPoint` from the ``CLICK_POINT_JS`` result."""
    data = cast("dict[str, Any]", raw) if isinstance(raw, dict) else {}
    point = data.get("point")
    position: tuple[float, float] | None = None
    if isinstance(point, dict):
        coords = cast("dict[str, Any]", point)
        x, y = coords.get("x"), coords.get("y")
        if isinstance(x, int | float) and isinstance(y, int | float):
            position = (float(x), float(y))
    hit = data.get("hit")
    inner_raw = data.get("inner")
    inner = (
        tuple(facts_from_js(item) for item in cast("list[object]", inner_raw))
        if isinstance(inner_raw, list)
        else ()
    )
    return ClickPoint(
        position=position,
        hit=facts_from_js(cast("object", hit)) if isinstance(hit, dict) else None,
        inside=_bool(data, "inside"),
        inner=inner,
    )


def page_state_from_js(raw: object) -> PageState:
    """Build :class:`PageState` from the ``PAGE_JS`` result."""
    data = cast("dict[str, Any]", raw) if isinstance(raw, dict) else {}
    headings_raw = data.get("headings")
    headings = (
        tuple(h for h in cast("list[object]", headings_raw) if isinstance(h, str))
        if isinstance(headings_raw, list)
        else ()
    )
    widgets_raw = data.get("widgets")
    widgets = (
        tuple(w for w in cast("list[object]", widgets_raw) if isinstance(w, str))
        if isinstance(widgets_raw, list)
        else ()
    )
    return PageState(
        url=_str(data, "url"),
        title=_str(data, "title"),
        text=_str(data, "text"),
        headings=headings,
        markers=PageMarkers(
            captcha_widget=_bool(data, "captcha_widget"),
            password_field=_bool(data, "password_field"),
            widgets=widgets,
        ),
        fingerprint=_str(data, "fingerprint"),
    )


def raw_nodes_from_js(raw: object) -> list[RawNode]:
    """Build the node list from the ``info`` array of ``COLLECT_JS``."""
    items = cast("list[object]", raw) if isinstance(raw, list) else []
    nodes: list[RawNode] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        data = cast("dict[str, Any]", item)
        value = data.get("value")
        checked = data.get("checked")
        options_raw = data.get("options")
        options = (
            tuple(o for o in cast("list[object]", options_raw) if isinstance(o, str))
            if isinstance(options_raw, list)
            else ()
        )
        depth = data.get("depth")
        nodes.append(
            RawNode(
                role=_str(data, "role"),
                name=_str(data, "name"),
                value=value if isinstance(value, str) else None,
                checked=checked if isinstance(checked, bool) else None,
                options=options,
                depth=depth if isinstance(depth, int) and depth >= 0 else 0,
                required=_bool(data, "required"),
                disabled=_bool(data, "disabled"),
                facts=facts_from_js(data.get("facts")),
                otp=_bool(data, "otp"),
            )
        )
    return nodes
