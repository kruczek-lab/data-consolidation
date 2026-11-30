<script>
  import { untrack } from 'svelte';
  import { api, query, setQuery, live } from '../lib/state.svelte.js';
  import { bytes, count, plural, GRADE } from '../lib/format.js';
  import Thumb from '../lib/components/Thumb.svelte';
  import FileSheet from '../lib/components/FileSheet.svelte';

  const q0 = query();
  let grade = $state(q0.get('grade') || 'corrupt');
  let group = $state(q0.get('group') || '');
  let volume = $state(q0.get('volume') || '');
  let res = $state(null);
  let items = $state([]);
  let drives = $state([]);
  let err = $state('');
  let open = $state(-1);
  let loading = $state(false);

  const GROUPS = [['', 'All kinds'], ['photos', 'Photos'], ['videos', 'Videos'], ['music', 'Music'], ['documents', 'Documents'], ['other', 'Other']];
  const ORDER = ['corrupt', 'suspect', 'unchecked', 'pending', 'healthy'];
  const KIND = { photos: 'photo', videos: 'video', music: 'audio', documents: 'document', other: 'other' };

  async function load(offset = 0) {
    loading = true;
    try {
      const p = new URLSearchParams({ grade, offset: String(offset), limit: '60' });
      if (group) p.set('group', group);
      if (volume) p.set('volume_id', volume);
      const r = await api.get(`/api/health?${p}`);
      res = r;
      items = offset ? [...items, ...r.items] : r.items;
      err = '';
    } catch (e) {
      err = e.message;
    } finally {
      loading = false;
    }
  }
  $effect(() => {
    const params = { grade: grade === 'corrupt' ? null : grade, group: group || null, volume: volume || null };
    untrack(() => {
      setQuery(params);
      load(0);
    });
  });
  $effect(() => {
    api.get('/api/drives').then((r) => (drives = r.drives.filter((d) => d.role === 'source')), () => {});
  });
  // Refresh the counts when a scan finishes.
  let lastDone = '';
  $effect(() => {
    const done = live.jobs.filter((j) => j.state !== 'running').map((j) => j.id).join(',');
    if (lastDone && done !== lastDone && open < 0) load(0);
    lastDone = done;
  });

  const counts = $derived(res?.counts);
  const groupCount = (g) => (counts && g ? counts.by_group[g]?.[grade] ?? 0 : counts?.by_grade[grade]?.files ?? 0);

  function gridKey(e) {
    const i = Number(e.target?.dataset?.i);
    if (Number.isNaN(i)) return;
    const step = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: cols(), ArrowUp: -cols() }[e.key];
    if (!step) return;
    e.preventDefault();
    const next = document.querySelector(`[data-i="${Math.min(items.length - 1, Math.max(0, i + step))}"]`);
    next?.focus();
  }
  function cols() {
    const grid = document.querySelector('.hgrid');
    if (!grid) return 1;
    return getComputedStyle(grid).gridTemplateColumns.split(' ').length;
  }
  function closeSheet() {
    const i = open;
    open = -1;
    setTimeout(() => document.querySelector(`[data-i="${i}"]`)?.focus(), 0);
  }
</script>

<main class="page">
  <div class="stack" style="gap:6px">
    <h1>Health</h1>
    <p class="muted small">
      Every photo, video and song is decoded while its drive is scanned, and documents get basic checks. Each distinct file
      is checked once, however many copies there are. Nothing is ever discarded: damaged files with no healthy copy go
      to quarantine.
    </p>
  </div>
  {#if err}<p class="note bad">{err}</p>{/if}

  {#if counts}
    <div class="tiles" role="group" aria-label="Grade">
      {#each ORDER as g}
        {@const c = counts.by_grade[g]}
        {#if c.files || g === 'corrupt' || g === 'suspect'}
          <button class="tile {GRADE[g].tone}" aria-pressed={grade === g} onclick={() => { grade = g; }}>
            <span class="small">{res.grades[g].word}</span>
            <span class="big num">{count(c.files)}</span>
            <span class="tiny">{bytes(c.bytes)}</span>
          </button>
        {/if}
      {/each}
    </div>
    <p class="small muted">{res.grades[grade].text}
      {#if counts.by_grade.pending.files && grade !== 'pending'}
        {plural(counts.by_grade.pending.files, 'file')} {counts.by_grade.pending.files === 1 ? "hasn't" : "haven't"} been checked yet: they're checked during their drive's next deep scan.
      {/if}
    </p>
    <div class="row">
      <div class="chips" role="group" aria-label="Kind of file">
        {#each GROUPS as [id, text]}
          {#if !id || groupCount(id)}
            <button class="chip" aria-pressed={group === id} onclick={() => { group = id; }}>{text}{id ? ` ${count(groupCount(id))}` : ''}</button>
          {/if}
        {/each}
      </div>
      <select bind:value={volume} aria-label="Drive" style="max-width:260px">
        <option value="">All drives</option>
        {#each drives as d}<option value={String(d.id)}>{d.label}</option>{/each}
      </select>
    </div>
  {/if}

  {#if res}
    {#if items.length}
      <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
      <ul class="hgrid" onkeydown={gridKey} role="list">
        {#each items as it, i (it.content_id)}
          <li>
            <button class="item" data-i={i} onclick={() => (open = i)}>
              <Thumb hex={it.hex} has={it.thumb} kind={KIND[it.group] || 'other'} grade={it.grade} size={88} alt="" />
              <span class="text">
                <span class="name wrap">{it.name}</span>
                {#if it.grade !== 'healthy'}<span class="why small">{it.summary}</span>{/if}
                <span class="where tiny muted wrap">{it.label} · {it.path}</span>
                {#if it.copies.length > 1}<span class="tiny muted">{it.copies.length} identical copies</span>{/if}
              </span>
            </button>
          </li>
        {/each}
      </ul>
      {#if items.length < res.total}
        <button class="btn" disabled={loading} onclick={() => load(items.length)}>Show more ({count(res.total - items.length)} left)</button>
      {/if}
    {:else if !loading}
      <p class="card muted">
        {grade === 'corrupt' ? 'No damaged files found so far.' : grade === 'suspect' ? 'Nothing doubtful found so far.' : 'None.'}
        {#if counts.checked === 0}Scan a drive to check its files.{/if}
      </p>
    {/if}
  {:else if !err}
    <p class="muted">Loading…</p>
  {/if}

  {#if open >= 0 && items[open]}
    <FileSheet fileId={items[open].file_id} onclose={closeSheet} position="{open + 1} of {res.total}"
      onprev={open > 0 ? () => open-- : null}
      onnext={open < items.length - 1 ? () => open++ : items.length < res.total ? async () => { await load(items.length); open++; } : null} />
  {/if}
</main>

<style>
  .tiles {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 10px;
  }
  .tile {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 2px;
    padding: 12px 16px;
    border-radius: var(--radius);
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--ink);
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  .tile .big {
    font-size: 26px;
  }
  .tile[aria-pressed='true'] {
    border-width: 2px;
    border-color: var(--accent);
  }
  .tile.bad[aria-pressed='true'] {
    border-color: var(--bad);
    background: var(--bad-bg);
    color: var(--bad);
  }
  .tile.warn[aria-pressed='true'] {
    border-color: var(--warn);
    background: var(--warn-bg);
    color: var(--warn);
  }
  .tile.good[aria-pressed='true'] {
    border-color: var(--good);
    background: var(--good-bg);
    color: var(--good);
  }
  .hgrid {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
    gap: 10px;
  }
  .item {
    width: 100%;
    display: flex;
    gap: 12px;
    align-items: flex-start;
    padding: 10px;
    border-radius: 12px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--ink);
    font: inherit;
    text-align: left;
    cursor: pointer;
    min-height: 108px;
  }
  .item:hover {
    border-color: var(--border-strong);
  }
  .text {
    display: flex;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
  }
  .name {
    font-weight: 650;
  }
  .why {
    display: -webkit-box;
    -webkit-line-clamp: 3;
    line-clamp: 3;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }
  @media (max-width: 420px) {
    .hgrid {
      grid-template-columns: 1fr;
    }
    .tiles {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }
</style>
