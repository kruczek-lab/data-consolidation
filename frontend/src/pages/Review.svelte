<script>
  // Review: the summary of what was decided, the suggestions waiting for you (one at a time, with keys on a
  // desktop and swipes on a phone), spot-checks of automatic decisions, and everything you chose, with undo.
  import { untrack } from 'svelte';
  import { api, live, route, query, setQuery, toast, dismissToast, reviewInfo } from '../lib/state.svelte.js';
  import { bytes, count, plural, ago, datetime } from '../lib/format.js';
  import ReviewCard from '../lib/components/ReviewCard.svelte';
  import PhotoCompare from '../lib/components/PhotoCompare.svelte';
  import SpotCheck from '../lib/components/SpotCheck.svelte';

  let tab = $state(query().get('tab') || 'queue');
  let sum = $state(null);
  let items = $state([]);
  let total = $state(0);
  let idx = $state(0);
  let skipped = $state(new Set());
  let busy = $state(false);
  let err = $state('');
  let loaded = $state(false);
  let card = $state();
  let compareAt = $state(-1);
  let similar = $state(null); // { action, data, loading }
  let hist = $state(null);
  let lastUndo = null;
  // /review?group=12 shows one decision (from a file's details, your choices, or Duplicates).
  const oneId = $derived(Number(new URLSearchParams(route.search).get('group')) || null);
  let one = $state(null);
  let oneErr = $state('');
  $effect(() => {
    const id = oneId;
    untrack(() => {
      one = null;
      oneErr = '';
      if (id) loadOne(id);
    });
  });
  async function loadOne(id) {
    try {
      one = await api.get(`/api/review/groups/${id}`);
    } catch (e) {
      oneErr = e.message;
    }
  }
  async function decideOne(action, keep) {
    busy = true;
    try {
      const r = await api.post(`/api/review/groups/${one.id}`, { action, keep });
      one = r.group;
      sum = r.summary;
      reviewInfo.suggestions = sum.suggestions;
      const choiceId = r.choice.id;
      const gid = one.id;
      toast(r.choice.summary || 'Saved.', 'neutral', 6000, {
        label: 'Undo',
        run: async () => {
          await undo(choiceId, gid, false);
          loadOne(gid);
        },
      });
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
    }
  }
  const narrow = typeof matchMedia === 'function' && matchMedia('(max-width: 760px)').matches;

  const TABS = [
    ['queue', 'To review'],
    ['spot', 'Spot-check'],
    ['history', 'Your choices'],
  ];

  async function loadSummary() {
    try {
      sum = await api.get('/api/review');
      reviewInfo.suggestions = sum.suggestions;
    } catch (e) {
      err = e.message;
    }
  }
  async function loadQueue(focusId = null) {
    try {
      const keep = focusId ?? items[idx]?.id;
      const r = await api.get('/api/review/queue?limit=100');
      items = r.items;
      total = r.total;
      const at = keep != null ? items.findIndex((g) => g.id === keep) : -1;
      idx = at >= 0 ? at : Math.min(idx, Math.max(0, items.length - 1));
      loaded = true;
      err = '';
    } catch (e) {
      err = e.message;
    }
  }
  async function loadHistory(more = false) {
    try {
      const r = await api.get(`/api/review/history?offset=${more ? hist.items.length : 0}&limit=50`);
      hist = more ? { ...r, items: [...hist.items, ...r.items] } : r;
    } catch (e) {
      err = e.message;
    }
  }
  $effect(() => {
    const t = tab;
    untrack(() => {
      setQuery({ tab: t === 'queue' ? null : t });
      if (t === 'history') loadHistory();
    });
  });
  // First load, and again whenever a job finishes (deciding runs as a job after scans and rule changes).
  let lastJobs = null;
  $effect(() => {
    const now = live.jobs.map((j) => `${j.id}:${j.state}`).join(',');
    untrack(() => {
      if (now === lastJobs) return;
      const first = lastJobs === null;
      lastJobs = now;
      loadSummary();
      if (first || !busy) loadQueue();
      if (tab === 'history' && !first) loadHistory();
    });
  });

  const g = $derived(items[idx] || null);
  const left = $derived(items.filter((x) => !skipped.has(x.id)).length);

  async function decide(action, keep) {
    if (!g || busy) return;
    const gid = g.id;
    busy = true;
    try {
      const r = await api.post(`/api/review/groups/${gid}`, { action, keep });
      sum = r.summary;
      reviewInfo.suggestions = sum.suggestions;
      const i = items.findIndex((x) => x.id === gid);
      if (r.group?.status === 'review') items[i] = r.group;
      else if (i >= 0) {
        items.splice(i, 1);
        total = Math.max(0, total - 1);
        if (skipped.has(gid)) skipped = new Set([...skipped].filter((x) => x !== gid));
      }
      idx = nextUnskipped(Math.min(i, items.length - 1));
      const choiceId = r.choice.id;
      let tid = 0;
      const run = () => {
        dismissToast(tid);
        if (lastUndo === run) lastUndo = null;
        return undo(choiceId, gid);
      };
      lastUndo = run;
      tid = toast(r.choice.summary || 'Saved.', 'neutral', 6000, { label: 'Undo', run });
    } catch (e) {
      toast(e.message, 'bad');
      if (e.status === 404) loadQueue();
    } finally {
      busy = false;
    }
  }
  async function undo(choiceId, gid, toQueue = true) {
    try {
      const r = await api.post(`/api/review/choices/${choiceId}/undo`);
      sum = r.summary;
      reviewInfo.suggestions = sum.suggestions;
      lastUndo = null;
      if (toQueue) tab = 'queue';
      await loadQueue(gid);
      if (tab === 'history') loadHistory();
      toast('Undone.');
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
  function nextUnskipped(from) {
    if (!items.length) return 0;
    for (let k = 0; k < items.length; k++) {
      const j = (from + k) % items.length;
      if (!skipped.has(items[j].id)) return j;
    }
    return Math.max(0, Math.min(from, items.length - 1));
  }
  function skip() {
    if (!g) return;
    skipped = new Set([...skipped, g.id]);
    idx = nextUnskipped(idx + 1);
  }
  function go(d) {
    if (!items.length) return;
    idx = (idx + d + items.length) % items.length;
  }
  function startOver() {
    skipped = new Set();
    idx = 0;
  }

  async function openSimilar(action = 'accept') {
    if (!g) return;
    similar = { action, data: null, loading: true };
    try {
      const data = await api.get(`/api/review/groups/${g.id}/similar?action=${action}`);
      similar = { action, data, loading: false };
    } catch (e) {
      similar = null;
      toast(e.message, 'bad');
    }
  }
  async function applySimilar(pattern) {
    const gid = g.id;
    busy = true;
    try {
      const r = await api.post(`/api/review/groups/${gid}/similar`, { action: similar.action, pattern });
      sum = r.summary;
      reviewInfo.suggestions = sum.suggestions;
      similar = null;
      const bid = r.bulk.id;
      let tid = 0;
      const run = async () => {
        dismissToast(tid);
        if (lastUndo === run) lastUndo = null;
        try {
          const u = await api.post(`/api/review/bulk/${bid}/undo`);
          sum = u.summary;
          reviewInfo.suggestions = sum.suggestions;
          await loadQueue(gid);
          toast('Undone.');
        } catch (e) {
          toast(e.message, 'bad');
        }
      };
      lastUndo = run;
      tid = toast(`Done for ${plural(r.bulk.n_groups, 'group')}.`, 'neutral', 8000, { label: 'Undo', run });
      await loadQueue();
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
    }
  }

  function key(e) {
    if (tab !== 'queue' || oneId || compareAt >= 0 || similar || e.metaKey || e.ctrlKey || e.altKey) return;
    const t = e.target;
    if (t instanceof HTMLElement && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    const k = e.key.toLowerCase();
    if (k === 'z' || k === 'u') {
      if (lastUndo) lastUndo();
      return;
    }
    if (!g) return;
    if (k === '1' || (k === 'enter' && t === document.body)) card?.accept();
    else if (k === '2' || k === 'b') card?.keepAll();
    else if (k === 's') skip();
    else if (k === 'arrowright') go(1);
    else if (k === 'arrowleft') go(-1);
    else if (k === 'a' && canSimilar(g)) openSimilar();
    else if (k === 'c' && isMedia(g)) compareAt = 0;
    else return;
    e.preventDefault();
  }
  function isMedia(x) {
    return x && (x.kind === 'near_photo' || x.kind === 'near_video');
  }
  function canSimilar(x) {
    return isMedia(x) || x?.kind === 'music';
  }

  // Swipes on a phone: right accepts, left keeps everything.
  let sx = null, sy = null;
  let dx = $state(0);
  let swiping = $state(false);
  function ts(e) {
    if (e.touches.length !== 1 || busy) return;
    sx = e.touches[0].clientX;
    sy = e.touches[0].clientY;
    swiping = false;
    dx = 0;
  }
  function tm(e) {
    if (sx === null) return;
    const x = e.touches[0].clientX - sx;
    const y = e.touches[0].clientY - sy;
    if (!swiping && Math.abs(x) > 12 && Math.abs(x) > Math.abs(y) * 1.5) swiping = true;
    if (swiping) dx = x;
  }
  function te() {
    if (sx === null) return;
    const d = dx;
    sx = sy = null;
    swiping = false;
    dx = 0;
    if (d > 100) card?.accept();
    else if (d < -100 && g?.can.keep_all) card?.keepAll();
  }

  const st = $derived(sum?.status);
  const shown = $derived(oneId ? one : g);
  const compareGroup = $derived(shown && compareAt >= 0 ? { ...shown, explanation: shown.found } : null);
</script>

<svelte:window onkeydown={key} />

<main class="page">
  <div class="stack" style="gap:6px">
    <div class="row between">
      <h1>Review</h1>
      <a class="small" href="/duplicates">Everything found</a>
    </div>
    {#if sum}
      <section class="banner" aria-label="Summary">
        <p class="banner-text">{sum.text}</p>
        <div class="facts">
          <div><span class="num strong">{bytes(sum.saved_bytes)}</span><span class="tiny">saved by archiving each file once</span></div>
          {#if sum.left_out}<div><span class="num strong">{count(sum.left_out)}</span><span class="tiny">worse copies left out</span></div>{/if}
          {#if sum.quarantine}<div><a href="/health"><span class="num strong">{count(sum.quarantine)}</span></a><span class="tiny">damaged, to quarantine</span></div>{/if}
          {#if sum.flagged}<div><a href="/health?grade=suspect"><span class="num strong">{count(sum.flagged)}</span></a><span class="tiny">kept and flagged</span></div>{/if}
        </div>
        <p class="tiny banner-muted">
          {#if st?.running}Deciding now…
          {:else if st && !st.ever}Nothing decided yet. It happens by itself once drives are scanned.
          {:else if st}{st.up_to_date ? 'Up to date' : 'Out of date: deciding again soon'} · decided {ago(st.resolved_at)}{/if}
          · Nothing is copied until you approve a plan.
        </p>
      </section>
    {/if}
  </div>
  {#if err}<p class="note bad">{err}</p>{/if}

  {#if oneId}
    <div class="row between">
      <h2>One decision</h2>
      <a class="small" href="/review">All suggestions</a>
    </div>
    {#if oneErr}<p class="note bad">{oneErr}</p>{/if}
    {#if one}
      <ReviewCard group={one} {busy} onchoose={decideOne} oncompare={isMedia(one) ? (i) => (compareAt = i) : null} />
      <p class="tiny muted">Change it with the switches. Your choice is kept when drives are scanned again or rules change.</p>
    {:else if !oneErr}
      <p class="muted">Loading…</p>
    {/if}
  {:else}
  <div class="tabs" role="tablist">
    {#each TABS as [id, name]}
      <button role="tab" aria-selected={tab === id} onclick={() => (tab = id)}>
        {name}{id === 'queue' && total ? ` (${count(total)})` : ''}
      </button>
    {/each}
  </div>

  {#if tab === 'queue'}
    {#if !loaded}
      <p class="muted">Loading…</p>
    {:else if !items.length}
      <section class="card stack">
        <h2>Nothing to review</h2>
        <p class="muted">
          {#if st?.ever}
            Everything was decided by the rules. Only certain cases leave anything out; when the rules aren't sure, both
            copies are kept and a suggestion shows up here if it would save at least
            {bytes(5_000_000)} (you can change that in <a href="/settings#rules">Settings</a>).
          {:else}
            Suggestions show up here once your drives are scanned and duplicates have been looked for.
          {/if}
        </p>
        {#if st?.ever}
          <div class="row"><button class="btn" onclick={() => (tab = 'spot')}>Spot-check a few decisions</button></div>
        {/if}
      </section>
    {:else}
      <div class="row between small">
        <span class="muted num">
          {`${idx + 1} of ${count(total)}`}{sum?.could_save ? ` · ${bytes(sum.could_save)} could be saved in all` : ''}{sum?.top
            ? ` · the first ${sum.top.groups} hold ${sum.top.share}% of it`
            : ''}
        </span>
        <span class="row" style="gap:4px">
          <button class="btn small" onclick={() => go(-1)} aria-label="Previous" title="Previous (←)">‹</button>
          <button class="btn small" onclick={() => go(1)} aria-label="Next" title="Next (→)">›</button>
        </span>
      </div>

      {#if left === 0}
        <section class="card stack">
          <p>You've skipped all {count(items.length)}. They stay here; whatever you don't decide is kept.</p>
          <div class="row"><button class="btn" onclick={startOver}>Go through them again</button></div>
        </section>
      {:else if g}
        <div class="swipe" class:swiping role="group" aria-label="Suggestion" style="--dx:{dx}px;--rot:{(dx / 40).toFixed(2)}deg" ontouchstart={ts} ontouchmove={tm} ontouchend={te} ontouchcancel={te}>
          {#if swiping}
            <div class="hint {dx > 0 ? 'right' : 'left'}" style="opacity:{Math.min(1, Math.abs(dx) / 100)}">
              {dx > 0 ? (g.can.accept ? 'Accept' : 'Keep') : 'Keep everything'}
            </div>
          {/if}
          {#key g.id}
            <ReviewCard bind:this={card} group={g} {busy} keys={!narrow} onchoose={decide}
              oncompare={isMedia(g) ? (i) => (compareAt = i) : null}
              onsimilar={canSimilar(g) ? () => openSimilar() : null} onskip={skip} />
          {/key}
        </div>
        <p class="tiny muted">
          {#if narrow}Swipe right to accept, left to keep everything. Tap a switch to choose yourself.
          {:else}Keys: 1 accept · 2 keep everything · S skip · ← → move · Z undo · C compare · A same for similar.{/if}
          Every choice can be undone under “Your choices”.
        </p>
      {/if}

      {#if items.length > 1}
        <section class="stack" style="gap:6px" aria-label="Up next">
          <h3 class="small muted">All suggestions</h3>
          <ul class="upnext">
            {#each items as x, i (x.id)}
              <li>
                <button class="linklike" class:cur={i === idx} onclick={() => (idx = i)}>
                  <span class="wrap">{x.title}</span>
                  <span class="tiny muted nowrap">{skipped.has(x.id) ? 'skipped · ' : ''}{x.could_save ? bytes(x.could_save) : x.kind_text}</span>
                </button>
              </li>
            {/each}
          </ul>
          {#if total > items.length}<p class="tiny muted">and {count(total - items.length)} more after these.</p>{/if}
        </section>
      {/if}
    {/if}
  {:else if tab === 'spot'}
    <SpotCheck />
  {:else if tab === 'history'}
    {#if !hist}
      <p class="muted">Loading…</p>
    {:else if !hist.items.length}
      <p class="card muted">You haven't decided anything yet. Your choices are listed here, newest first, each with an undo.</p>
    {:else}
      <section class="card stack">
        <p class="small muted">Newest first. Your choices are kept when drives are scanned again or rules change.</p>
        <ul class="hist">
          {#each hist.items as h (h.id)}
            <li class:undone={h.undone_at}>
              <div class="stack" style="gap:2px;min-width:0;flex:1 1 260px">
                <span class="wrap">
                  {#if h.group_id}<a href="/review?group={h.group_id}"><strong>{h.title}</strong></a>{:else}<strong>{h.title}</strong>{/if}
                  <span class="tiny muted"> · {h.kind_text}</span>
                </span>
                <span class="small">{h.summary}</span>
                <span class="tiny muted">
                  {datetime(h.ts)}{h.actor === 'bulk' && h.bulk_text ? ` · as part of “${h.bulk_text}”` : ''}{h.actor === 'spot_check' ? ' · from a spot-check' : ''}
                  {#if h.undone_at} · undone {ago(h.undone_at)}{/if}
                </span>
              </div>
              {#if !h.undone_at && !hist.plan_locked}
                <button class="btn small" onclick={() => undo(h.id, h.group_id, false)}>Undo</button>
              {/if}
            </li>
          {/each}
        </ul>
        {#if hist.items.length < hist.total}
          <button class="btn" onclick={() => loadHistory(true)}>Show more</button>
        {/if}
      </section>
    {/if}
  {/if}

  {/if}

  {#if compareGroup}
    <PhotoCompare group={compareGroup} onclose={() => (compareAt = -1)} />
  {/if}

  {#if similar}
    <div class="sheet" role="dialog" aria-modal="true" aria-labelledby="sim-h" tabindex="-1"
      onclick={(e) => e.target === e.currentTarget && (similar = null)} onkeydown={(e) => e.key === 'Escape' && (similar = null)}>
      <div class="card stack sheet-body">
        <div class="row between">
          <h2 id="sim-h">The same for similar groups</h2>
          <button class="btn small" onclick={() => (similar = null)}>Close</button>
        </div>
        <div class="chips" role="group" aria-label="What to do">
          <button class="chip" aria-pressed={similar.action === 'accept'} onclick={() => openSimilar('accept')}>Leave out the worse copy</button>
          <button class="chip" aria-pressed={similar.action === 'keep_all'} onclick={() => openSimilar('keep_all')}>Keep everything</button>
        </div>
        {#if similar.loading}
          <p class="muted">Looking…</p>
        {:else if !similar.data?.patterns?.length}
          <p class="muted">No other suggestion is like this one.</p>
        {:else}
          {#each similar.data.patterns as p}
            <div class="stack pattern" style="gap:6px">
              <p><strong>{p.text}</strong></p>
              {#if p.saves}<p class="small">Saves {bytes(p.saves)} in all.</p>{/if}
              {#if p.sample?.length}<p class="tiny muted wrap">For example: {p.sample.join(', ')}</p>{/if}
              <div class="row">
                <button class="btn primary" disabled={busy} onclick={() => applySimilar(p.key)}>Do this for {plural(p.groups, 'group')}</button>
              </div>
            </div>
          {/each}
          <p class="tiny muted">You can undo this in one go afterwards.</p>
        {/if}
      </div>
    </div>
  {/if}
</main>

<style>
  .banner {
    display: flex;
    flex-direction: column;
    gap: 10px;
    background: var(--hero);
    color: var(--hero-ink);
    border-radius: var(--radius);
    padding: 16px 20px;
  }
  .banner-text {
    font-size: 17px;
    font-weight: 600;
  }
  .banner-muted {
    color: var(--hero-muted);
  }
  .banner a {
    color: var(--hero-accent);
  }
  .facts {
    display: flex;
    flex-wrap: wrap;
    gap: 6px 28px;
  }
  .facts > div {
    display: flex;
    flex-direction: column;
  }
  .facts .tiny {
    color: var(--hero-muted);
  }
  .strong {
    font-size: 22px;
    font-weight: 700;
  }
  @media (max-width: 760px) {
    .banner {
      padding: 12px 14px;
      gap: 6px;
    }
    .banner-text {
      font-size: 14px;
    }
    .facts {
      gap: 2px 14px;
    }
    .facts > div {
      flex-direction: row;
      align-items: baseline;
      gap: 5px;
    }
    .strong {
      font-size: 15px;
    }
  }
  .swipe {
    position: relative;
    touch-action: pan-y;
    overflow-x: clip;
  }
  .swipe.swiping > :global(article) {
    transform: translateX(var(--dx)) rotate(var(--rot));
  }
  .swipe > :global(article) {
    transition: transform 0.15s ease-out;
  }
  .swipe.swiping > :global(article) {
    transition: none;
  }
  .hint {
    position: absolute;
    top: 12px;
    z-index: 2;
    padding: 6px 14px;
    border-radius: 999px;
    font-weight: 750;
    pointer-events: none;
  }
  .hint.right {
    left: 12px;
    background: var(--good-bg);
    color: var(--good);
  }
  .hint.left {
    right: 12px;
    background: var(--accent-bg);
    color: var(--accent-ink);
  }
  .upnext,
  .hist {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
  }
  .upnext li + li,
  .hist li + li {
    border-top: 1px solid var(--border);
  }
  .upnext button {
    display: flex;
    justify-content: space-between;
    gap: 12px;
    width: 100%;
    min-height: 44px;
    padding: 6px 4px;
    align-items: center;
  }
  .upnext button.cur {
    font-weight: 700;
    color: var(--accent-ink);
  }
  .hist li {
    display: flex;
    flex-wrap: wrap;
    gap: 8px 12px;
    align-items: center;
    padding: 10px 0;
  }
  .hist li.undone {
    opacity: 0.6;
  }
  .linklike {
    background: none;
    border: none;
    font: inherit;
    color: inherit;
    cursor: pointer;
    text-align: left;
  }
  .pattern {
    border-top: 1px solid var(--border);
    padding-top: 12px;
  }
  .sheet {
    position: fixed;
    inset: 0;
    background: rgb(0 0 0 / 0.35);
    display: flex;
    align-items: flex-end;
    justify-content: center;
    z-index: 40;
    padding: 16px;
  }
  .sheet-body {
    width: 100%;
    max-width: 640px;
    max-height: min(90vh, calc(100dvh - 100px));
    overflow: auto;
    margin-bottom: 64px;
  }
  @media (min-width: 761px) {
    .sheet {
      align-items: center;
    }
    .sheet-body {
      margin-bottom: 0;
    }
  }
</style>
