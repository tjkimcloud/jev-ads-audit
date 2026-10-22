// Competitor dashboard page script. Every string in DATA (ad copy, brand names, search queries)
// is untrusted: it is only ever placed with textContent, a property such as .title, or a vetted
// attribute value. No HTML parsing APIs, no eval, no network.
'use strict';
(function () {
  const DATA = JSON.parse(document.getElementById('data').textContent);
  const Q = DATA.questions || {};
  const UNITS = DATA.units || [];
  const IMAGES = DATA.images || {};
  const BY_ID = new Map(UNITS.map(function (u) { return [u.id, u]; }));
  // What the charts count: "concepts" (a creative repeated under several records counts once) or "ads".
  const LABEL = (DATA.meta && DATA.meta.unit_label) || 'ads';
  const ATTRS = new Set(['class', 'href', 'target', 'rel', 'dir', 'scope', 'role', 'aria-label', 'aria-live', 'aria-hidden',
    'for', 'type', 'placeholder', 'alt', 'loading', 'tabindex', 'colspan', 'id']);

  // el('div', {class: 'x', text: 'y', title: 'z'}, child, ...). Children: nodes or strings (text).
  function el(tag, props) {
    const e = document.createElement(tag);
    if (props) {
      Object.keys(props).forEach(function (k) {
        const v = props[k];
        if (v === null || v === undefined) return;
        if (k === 'text') e.textContent = String(v);
        else if (k === 'title') e.title = String(v);
        else if (ATTRS.has(k)) e.setAttribute(k, String(v));
        else throw new Error('attribute not allowed: ' + k);
      });
    }
    for (let i = 2; i < arguments.length; i++) {
      const c = arguments[i];
      if (c === null || c === undefined || c === false) continue;
      e.appendChild(typeof c === 'string' || typeof c === 'number' ? document.createTextNode(String(c)) : c);
    }
    return e;
  }
  // Untrusted text: isolated so bidi controls can't reorder the page around it.
  function txt(tag, value, cls) {
    return el(tag, { class: cls ? 't ' + cls : 't', dir: 'auto', text: value == null ? '' : String(value) });
  }
  function safeUrl(u) {
    if (typeof u !== 'string') return null;
    try {
      const x = new URL(u);
      return (x.protocol === 'http:' || x.protocol === 'https:') && x.hostname ? x.href : null;
    } catch (e) { return null; }
  }
  function safeImage(src) {
    return typeof src === 'string' && /^data:image\/(jpeg|png);base64,[A-Za-z0-9+/=]+$/.test(src) ? src : null;
  }
  function pretty(key) { return String(key).replace(/_/g, ' '); }
  function pct(a, b) { return b ? Math.round((100 * a) / b) + '%' : '-'; }
  function definition(qid, opt) {
    const q = Q[qid];
    return q && q.defs && typeof q.defs[opt] === 'string' ? q.defs[opt] : '';
  }
  function body(id) { return document.querySelector('#' + id + ' .body'); }

  // --- overview ---------------------------------------------------------------------------------
  function overview() {
    const m = DATA.meta;
    const root = document.getElementById('overview-body');
    const c = m.counts;
    root.appendChild(el('p', { class: 'sub' },
      'Workspace ', txt('span', m.workspace), ' · you are ', txt('span', m.subject),
      ' · generated ' + m.generated_at));
    const range = m.date_range ? m.date_range[0] + ' to ' + m.date_range[1] : 'no dates';
    const kpis = el('div', { class: 'kpis' });
    [
      ['Ads', c.ads, c.units !== c.ads ? c.units + ' creative variants' : 'current ads'],
      ['Concepts', c.concepts, m.concepts_missing ? m.concepts_missing + ' variants not grouped yet (run adsaudit concepts)'
        : 'repeated creatives grouped'],
      ['Brands', c.brands, 'with current ads'],
      ['Channels', c.channels.length, c.channels.join(', ') || 'none'],
      ['Formats', c.formats.length, c.formats.join(', ') || 'none'],
      ['Date range', null, range],
    ].forEach(function (k) {
      const tile = el('div', { class: 'kpi' }, el('div', { class: 'label', text: k[0] }));
      if (k[1] !== null) tile.appendChild(el('div', { class: 'value', text: k[1] }));
      tile.appendChild(txt('div', k[2], 'detail'));
      kpis.appendChild(tile);
    });
    root.appendChild(kpis);
    root.appendChild(el('p', { class: 'small sub', text: m.count_mode === 'variants'
      ? 'Charts count every ad variant (built with --count variants).'
      : 'Charts count each concept once: a creative repeated under several ad records is one concept, judged by its earliest-collected copy.' }));    const packs = (m.packs || []).map(function (p) { return p.pack_version + ' / ' + p.model + ' (' + p.judgments + ')'; });
    root.appendChild(el('p', { class: 'small muted' },
      'Judgments: ' + (packs.length ? packs.join('; ') : 'none yet') +
      (m.loaded_pack_version ? ' · workspace packs now ' + m.loaded_pack_version : '')));
    if (m.small_sample && m.small_sample.length) {
      const b = el('div', { class: 'banner', role: 'note' });
      b.appendChild(document.createTextNode('Small sample: '));
      b.appendChild(txt('span', m.small_sample.join(', ')));
      b.appendChild(document.createTextNode(' ' + (m.small_sample.length === 1 ? 'has' : 'have') + ' fewer than ' +
        m.small_sample_threshold + ' ads. Treat these patterns as directional, not conclusive.'));
      root.appendChild(b);
    }
    const toc = document.querySelector('nav.toc');
    [['#profiles', 'Competitor profiles'], ['#market', 'Market map'], ['#gallery', 'Ad gallery'],
      ['#searches', 'Saved searches'], ['#method', 'Method']].forEach(function (l) {
      toc.appendChild(el('a', { href: l[0], text: l[1] }));
    });
  }

  // --- charts -------------------------------------------------------------------------------------
  // One series: every bar takes the series color; bar length = share of n; the count is at the tip.
  function distChart(title, qid, dist) {
    const box = el('div', { class: 'chart' });
    box.appendChild(el('h4', null, title + ' ', el('span', { class: 'n', text: 'n=' + dist.n })));
    if (!dist.n || !dist.counts.length) {
      box.appendChild(el('div', { class: 'empty', text: 'No judged ' + LABEL + '.' }));
      return box;
    }
    dist.counts.forEach(function (pair) {
      const opt = pair[0], count = pair[1];
      const share = count / dist.n;
      const tip = pretty(opt) + ': ' + count + ' of ' + dist.n + ' (' + pct(count, dist.n) + ')' +
        (definition(qid, opt) ? '\n' + definition(qid, opt) : '');
      const bar = el('div', { class: 'bar' });
      bar.style.width = Math.max(1, Math.round(share * 100)) + '%';
      const cell = el('div', { class: 'bar-cell' }, bar, el('span', { class: 'bar-value', text: count + ' · ' + pct(count, dist.n) }));
      box.appendChild(el('div', { class: 'bar-row', title: tip },
        txt('span', pretty(opt), 'bar-label'), cell));
    });
    return box;
  }

  function meter(label, yes, n, tip) {
    const fill = el('span');
    fill.style.width = (n ? Math.round((100 * yes) / n) : 0) + '%';
    return el('div', { class: 'meter-row', title: tip || (label + ': ' + yes + ' of ' + n) },
      el('span', { class: 'bar-label', text: label }),
      el('div', { class: 'meter-wrap' }, el('div', { class: 'meter' }, fill),
        el('span', { class: 'bar-value', text: n ? pct(yes, n) + ' (' + yes + '/' + n + ')' : 'n=0' })));
  }

  function rateChart(rates) {
    const box = el('div', { class: 'chart' }, el('h4', { text: 'Visual and craft (share yes)' }));
    Object.keys(rates).forEach(function (qid) {
      const r = rates[qid];
      box.appendChild(meter(pretty(qid), r.yes, r.n));
    });
    return box;
  }

  function presentChart(kind, p, qid) {
    const box = el('div', { class: 'chart' });
    box.appendChild(el('h4', null, 'All ' + kind + 's present (multi-label) ', el('span', { class: 'n', text: 'n=' + p.n })));
    if (!p.n || !p.counts.length) {
      box.appendChild(el('div', { class: 'empty', text: p.n ? 'None above 50%.' : 'No judged ' + LABEL + '.' }));
      return box;
    }
    p.counts.forEach(function (pair) {
      box.appendChild(meter(pretty(pair[0]), pair[1], p.n,
        pretty(pair[0]) + ': ' + pair[1] + ' of ' + p.n + ' ' + LABEL + (definition(qid, pair[0]) ? '\n' + definition(qid, pair[0]) : '')));
    });
    return box;
  }

  // --- ad cards -----------------------------------------------------------------------------------
  function thumb(u) {
    const box = el('div', { class: 'thumb' });
    const src = u.img ? safeImage(IMAGES[u.img]) : null;
    if (src) {
      const img = el('img', { alt: 'Ad image', loading: 'lazy' });
      img.src = src;
      box.appendChild(img);
    } else {
      box.textContent = u.img ? 'image not embedded' : 'no image';
    }
    return box;
  }

  function labelChips(u) {
    const chips = el('div', { class: 'chips' });
    ['hook_type', 'main_promise', 'primary_pain', 'offer_type', 'visual_type'].forEach(function (qid) {
      const v = u.labels[qid];
      if (typeof v !== 'string') return;
      const reviewed = u.reviewed.indexOf(qid) >= 0;
      chips.appendChild(el('span', {
        class: reviewed ? 'chip rev' : 'chip',
        title: pretty(qid) + ': ' + pretty(v) + (reviewed ? ' (reviewed by a person)' : ' (Jev, unreviewed)'),
        text: pretty(qid).replace(/^primary |^main /, '') + ': ' + pretty(v) + (reviewed ? ' ✓' : ''),
      }));
    });
    return chips;
  }

  function adCard(u) {
    const card = el('article', { class: 'ad' });
    card.appendChild(thumb(u));
    const c = el('div', { class: 'content' });
    c.appendChild(el('div', { class: 'meta' }, txt('span', u.brand), u.subject ? ' (you)' : '',
      ' · ' + u.platform + ' · ' + u.format,
      u.tl ? el('span', { class: 'tl', title: 'Thought Leader ad: posted from an employee’s profile, promoted by the company', text: 'Thought Leader' }) : null,
      u.concept_size > 1 ? el('span', { class: 'dup', title: 'The same creative appears as ' + u.concept_size + ' ad variants (one concept)', text: '×' + u.concept_size }) : null));
    if (u.hook) c.appendChild(txt('div', u.hook, 'hook'));
    if (u.headline && u.headline !== u.hook) c.appendChild(txt('div', u.headline, 'small'));
    if (u.body) {
      c.appendChild(el('details', null, el('summary', { text: 'Body' }), txt('p', u.body)));
    }
    if (u.cta) c.appendChild(el('div', { class: 'small sub' }, 'CTA: ', txt('span', u.cta)));
    c.appendChild(labelChips(u));
    const href = safeUrl(u.link);
    if (href) {
      const a = el('a', { class: 'link', target: '_blank', rel: 'noopener noreferrer', text: 'Open in ad library' });
      a.href = href;
      c.appendChild(a);
    }
    card.appendChild(c);
    return card;
  }

  // --- profiles -----------------------------------------------------------------------------------
  function profiles() {
    const root = body('profiles');
    if (!DATA.brands.length) { root.appendChild(el('p', { class: 'empty', text: 'No brands yet.' })); return; }
    const empty = DATA.brands.filter(function (b) { return !b.units; });
    if (empty.length) {
      const note = el('p', { class: 'small sub' }, 'No current ads collected for: ');
      empty.forEach(function (b, i) {
        if (i) note.appendChild(document.createTextNode(', '));
        note.appendChild(txt('span', b.name));
        if (b.is_subject) note.appendChild(document.createTextNode(' (you)'));
      });
      root.appendChild(note);
    }
    DATA.brands.forEach(function (b) {
      if (!b.units) return;
      const sec = el('section', { class: 'brand card', 'aria-label': 'Profile' });
      const head = el('div', { class: 'brand-head' }, txt('h3', b.name));
      if (b.is_subject) head.appendChild(el('span', { class: 'you', text: 'you' }));
      head.appendChild(el('span', { class: 'sub small',
        text: b.ads + ' ads · ' + b.concepts + ' concepts · ' + b.judged + ' of ' + b.counted + ' ' + LABEL + ' judged' }));
      if (b.tl && b.tl.n) {
        head.appendChild(el('span', { class: 'sub small', title: 'Share of ' + LABEL + ' run as Thought Leader ads (posted from an employee’s profile)',
          text: 'Thought Leader share ' + pct(b.tl.yes, b.tl.n) + ' (' + b.tl.yes + '/' + b.tl.n + ')' }));
      }
      sec.appendChild(head);
      const charts = el('div', { class: 'charts' });
      Object.keys(b.dist).forEach(function (qid) {
        charts.appendChild(distChart(Q[qid] ? Q[qid].title : pretty(qid), qid, b.dist[qid]));
      });
      charts.appendChild(rateChart(b.rates));
      charts.appendChild(presentChart('pain', b.present.pain, 'pains_present'));
      charts.appendChild(presentChart('promise', b.present.promise, 'promises_present'));
      sec.appendChild(charts);
      if (b.examples.length) {
        sec.appendChild(el('h4', { text: 'Example ads' }));
        const ex = el('div', { class: 'examples' });
        b.examples.forEach(function (id) { if (BY_ID.has(id)) ex.appendChild(adCard(BY_ID.get(id))); });
        sec.appendChild(ex);
      }
      root.appendChild(sec);
    });
  }

  // --- market map ---------------------------------------------------------------------------------
  function heatClass(share) {
    if (!share) return 'h0';
    return 'h' + Math.min(6, Math.max(1, Math.ceil(share * 6)));
  }

  function matrix(kind, m, qid) {
    const wrap = el('div', { class: 'card matrix-wrap' });
    wrap.appendChild(el('h3', { text: 'Brand × ' + kind }));
    wrap.appendChild(el('p', { class: 'small sub',
      text: 'Cells: judged ' + LABEL + ' expressing the ' + kind + ' / judged ' + LABEL + ' of that brand (its primary ' + kind +
        ' or any ' + kind + ' scored above 50%). OPEN = no competitor uses it; CROWDED = most competitors do.' }));
    if (!m.options.length || !m.rows.length) {
      wrap.appendChild(el('p', { class: 'empty', text: 'No data.' }));
      return wrap;
    }
    const table = el('table', { class: 'matrix' });
    const hr = el('tr', null, el('th', { scope: 'col', text: 'Brand' }));
    m.options.forEach(function (o) {
      const th = el('th', { class: 'opt', scope: 'col', title: definition(qid, o) }, pretty(o));
      if (m.open.indexOf(o) >= 0) th.appendChild(el('div', null, el('span', { class: 'tag open', text: 'OPEN' })));
      if (m.crowded.indexOf(o) >= 0) th.appendChild(el('div', null, el('span', { class: 'tag crowded', text: 'CROWDED' })));
      hr.appendChild(th);
    });
    table.appendChild(el('thead', null, hr));
    const tb = el('tbody');
    m.rows.forEach(function (r) {
      const tr = el('tr', null, el('th', { scope: 'row' }, txt('span', r.brand), r.subject ? ' (you)' : ''));
      m.options.forEach(function (o) {
        const count = r.cells[o] || 0;
        const share = r.n ? count / r.n : 0;
        tr.appendChild(el('td', {
          class: r.n ? heatClass(share) : 'h0',
          title: r.brand + ' – ' + pretty(o) + ': ' + count + ' of ' + r.n + ' judged ' + LABEL + ' (' + pct(count, r.n) + ')',
          text: r.n ? count + '/' + r.n : '-',
        }));
      });
      tb.appendChild(tr);
    });
    table.appendChild(tb);
    wrap.appendChild(table);
    const legend = el('div', { class: 'legend', 'aria-hidden': 'true' });
    legend.appendChild(el('span', { text: 'Share of the brand’s judged ' + LABEL + ': 0%' }));
    for (let i = 0; i <= 6; i++) legend.appendChild(el('span', { class: 'sw h' + i }));
    legend.appendChild(el('span', { text: '100%' }));
    wrap.appendChild(legend);
    return wrap;
  }

  function market() {
    const root = body('market');
    const mk = DATA.market;
    const opens = el('div', { class: 'card', 'aria-label': 'Open angles' }, el('h3', { text: 'Open angles' }));
    if (mk.open_angles.length) {
      const ul = el('ul', { class: 'angles' });
      mk.open_angles.forEach(function (line) { ul.appendChild(txt('li', line)); });
      opens.appendChild(ul);
    } else {
      opens.appendChild(el('p', { class: 'empty', text: 'None found: every pain and promise is used by some competitor, or nothing is judged yet.' }));
    }
    root.appendChild(opens);
    root.appendChild(matrix('pain', mk.pain, 'pains_present'));
    root.appendChild(matrix('promise', mk.promise, 'promises_present'));
    const vis = el('div', { class: 'card' }, el('h3', { text: 'Visuals: share of judged ' + LABEL }));
    if (!mk.visual.length) vis.appendChild(el('p', { class: 'empty', text: 'No data.' }));
    const charts = el('div', { class: 'charts' });
    mk.visual.forEach(function (v) {
      const box = el('div', { class: 'chart' }, el('h4', null, txt('span', v.brand), v.subject ? ' (you)' : ''));
      box.appendChild(meter('shows product', v.product.yes, v.product.n));
      box.appendChild(meter('human face', v.faces.yes, v.faces.n));
      charts.appendChild(box);
    });
    vis.appendChild(charts);
    root.appendChild(vis);
  }

  // --- gallery ------------------------------------------------------------------------------------
  function gallery() {
    const root = body('gallery');
    const filters = el('div', { class: 'filters', role: 'search' });
    const selects = {};
    function addSelect(key, label, values) {
      const id = 'f-' + key;
      const s = el('select', { id: id });
      s.appendChild(el('option', { text: 'All' }));
      s.options[0].value = '';
      values.forEach(function (v) {
        const o = el('option', { text: pretty(v) });
        o.value = v;
        s.appendChild(o);
      });
      s.addEventListener('change', apply);
      selects[key] = s;
      filters.appendChild(el('label', { for: id }, label, s));
    }
    function distinct(fn) {
      const set = new Set();
      UNITS.forEach(function (u) { const v = fn(u); if (typeof v === 'string' && v) set.add(v); });
      return Array.from(set).sort();
    }
    addSelect('brand', 'Brand', distinct(function (u) { return u.brand; }));
    ['hook_type', 'main_promise', 'visual_type'].forEach(function (qid) {
      addSelect(qid, Q[qid] ? Q[qid].title : pretty(qid), distinct(function (u) { return u.labels[qid]; }));
    });
    const search = el('input', { id: 'f-text', type: 'search', placeholder: 'Words in the ad' });
    search.addEventListener('input', apply);
    filters.appendChild(el('label', { for: 'f-text' }, 'Search', search));
    const count = el('div', { class: 'small sub', 'aria-live': 'polite' });
    root.appendChild(filters);
    root.appendChild(count);
    const grid = el('div', { class: 'grid' });
    root.appendChild(grid);
    const cards = UNITS.map(function (u) {
      const hay = [u.brand, u.hook, u.headline, u.body, u.description, u.cta].filter(Boolean).join('\n').toLowerCase();
      const card = adCard(u);
      grid.appendChild(card);
      return { u: u, card: card, hay: hay };
    });
    function apply() {
      const want = {};
      Object.keys(selects).forEach(function (k) { want[k] = selects[k].value; });
      const words = search.value.toLowerCase().split(/\s+/).filter(Boolean);
      let shown = 0;
      cards.forEach(function (c) {
        let ok = (!want.brand || c.u.brand === want.brand);
        ['hook_type', 'main_promise', 'visual_type'].forEach(function (q) {
          if (want[q] && c.u.labels[q] !== want[q]) ok = false;
        });
        if (ok && words.length) ok = words.every(function (w) { return c.hay.indexOf(w) >= 0; });
        c.card.hidden = !ok;
        if (ok) shown++;
      });
      count.textContent = 'Showing ' + shown + ' of ' + cards.length + ' ads';
    }
    apply();
    if (!UNITS.length) root.appendChild(el('p', { class: 'empty', text: 'No current ads.' }));
  }

  // --- saved searches -----------------------------------------------------------------------------
  function searches() {
    const root = body('searches');
    if (!DATA.searches.length) {
      root.appendChild(el('p', { class: 'empty', text: 'No searches yet. Run: adsaudit -w <workspace> search "<topic>"' }));
      return;
    }
    DATA.searches.forEach(function (s) {
      const card = el('div', { class: 'card search' });
      card.appendChild(el('h3', null, '“', txt('span', s.query), '”'));
      card.appendChild(el('div', { class: 'small sub',
        text: String(s.created_at).slice(0, 16).replace('T', ' ') + ' · ' + s.matches + ' matches of ' + s.candidates + ' candidates' }));
      const by = el('div', { class: 'small' }, 'By brand (' + LABEL + '): ');
      if (!s.by_brand.length) by.appendChild(document.createTextNode('none'));
      s.by_brand.forEach(function (pair, i) {
        if (i) by.appendChild(document.createTextNode(', '));
        by.appendChild(txt('span', pair[0]));
        by.appendChild(document.createTextNode(' ' + pair[1]));
      });
      card.appendChild(by);
      if (s.top.length) {
        const ol = el('ol', { class: 'small' });
        s.top.forEach(function (t) {
          ol.appendChild(el('li', null, txt('span', t.brand), ': ', txt('span', t.hook),
            t.relevance == null ? '' : ' (relevance ' + Number(t.relevance).toFixed(2) + (t.role ? ', ' + t.role : '') + ')'));
        });
        card.appendChild(ol);
      }
      root.appendChild(card);
    });
  }

  // --- method -------------------------------------------------------------------------------------
  function method() {
    const m = DATA.meta;
    const root = body('method');
    [
      'Labels are Jev’s answers (a small judgment model) on each ad’s current copy and image, unreviewed unless marked ✓: ' +
        m.judgments_reviewed + ' of ' + m.judgments_total + ' current judgments (' + pct(m.judgments_reviewed, m.judgments_total) +
        ') were confirmed or corrected by a person, and corrections replace Jev’s answer.',
      (m.count_mode === 'variants'
        ? 'Counts are per creative variant (one current version of an ad). '
        : 'Counts are per concept: current variants of one brand and channel with the same or nearly the same copy (and matching images, when both have one) are one concept, counted once through its earliest-collected variant. The gallery still shows every variant. ') +
        'A pain or promise counts as present when it is the ad’s primary one or Jev scores it above 50%. Yes-rates count a probability of 50% or more as yes.',
      'Image labels are experimental. Thumbnails embedded: ' + m.images_embedded + ' of ' + m.images_total +
        (m.images_total > m.images_embedded ? ' (cap ' + m.max_images + '; the rest show “image not embedded”).' : '.'),
      'Ad library data shows what ran, not how it performed: no spend, reach or results.',
      'This file is self-contained and makes no network requests.',
    ].forEach(function (line) { root.appendChild(el('p', { class: 'small', text: line })); });
  }

  overview();
  profiles();
  market();
  gallery();
  searches();
  method();
})();
