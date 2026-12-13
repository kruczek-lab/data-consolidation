<script>
  // One group of copies or versions with what was decided (or suggested), why, and buttons to change it.
  // Every member has a Keep / Leave out switch; the buttons below save the choice.
  import { bytes, plural, previewUrl, seconds } from '../format.js';
  import { api, toast } from '../state.svelte.js';
  import GradeBadge from './GradeBadge.svelte';
  import Thumb from './Thumb.svelte';

  let {
    group,
    busy = false,
    onchoose,            // (action, keepRefs) => void
    oncompare = null,    // photos and videos: open the compare sheet
    onsimilar = null,    // "the same for similar groups"
    onskip = null,
    keys = false,        // show keyboard hints
    heading = 'h2',
  } = $props();

  const isMedia = $derived(group.kind === 'near_photo' || group.kind === 'near_video' || group.kind === 'burst' || group.kind === 'edit');
  const isFolder = $derived(group.kind === 'folder');
  const isSong = $derived(group.kind === 'music');
  function tagLine(a) {
    if (!a) return '';
    const head = [a.artist, a.title].filter(Boolean).join(' – ');
    const album = a.album ? `${a.album}${a.date ? ` (${String(a.date).slice(0, 4)})` : ''}` : '';
    const track = a.track ? `track ${String(a.track).split('/')[0]}` : '';
    return [head || 'No title or artist', album, track].filter(Boolean).join(' · ');
  }
  function songFacts(m) {
    return [m.duration_s ? seconds(m.duration_s) : '', bytes(m.size), m.audio && !m.audio.art ? 'no cover art' : '',
      m.audio?.channels === 1 ? 'mono' : '', m.copies > 1 ? plural(m.copies, 'identical copy', 'identical copies') : '']
      .filter(Boolean).join(' · ');
  }

  // Songs: which version a kept song's name and tags in the archive come from.
  let tagNow = $state({});
  let tagBusy = $state(false);
  $effect(() => {
    tagNow = Object.fromEntries(group.members.map((m) => [m.ref, m.tags]));
  });
  // Where songs go is worked out again in the background after each choice (it takes a few
  // seconds with a large library, so nothing waits for it): until then this card shows the last
  // one and asks again now and then.
  $effect(() => {
    if (!isSong || !Object.values(tagNow).some((t) => t && t.current === false)) return;
    const gid = group.id;
    let wait = 1500;
    let timer = 0;
    let gone = false;
    const ask = async () => {
      try {
        const r = await api.get(`/api/review/groups/${gid}/tags`);
        if (gone) return;
        if (r.current) {
          tagNow = r.tags;
          return;
        }
      } catch {
        if (gone) return;
      }
      wait = Math.min(wait * 1.5, 15000);
      timer = setTimeout(ask, wait);
    };
    timer = setTimeout(ask, wait);
    return () => {
      gone = true;
      clearTimeout(timer);
    };
  });
  const cidOf = (m) => Number(m.ref.split(':')[1]);
  async function setTagSource(m, value) {
    tagBusy = true;
    try {
      const donor = value === 'auto' ? null : Number(value);
      const r = await api.post('/api/music/tag-source', { content_id: cidOf(m), donor });
      if (r.group) tagNow = Object.fromEntries(r.group.members.map((x) => [x.ref, x.tags]));
      toast(donor === null ? 'Worked out automatically again.' : donor === 0 ? 'Only its own tags will be used.'
        : "That version's tags will be used, and its own for the rest.", 'neutral', 4000);
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      tagBusy = false;
    }
  }

  // What each switch starts at: the suggestion if there is one, else the decision.
  function initial(m) {
    if (group.status === 'review') return m.suggested === 'drop' ? 'drop' : 'keep';
    return m.decision === 'drop' ? 'drop' : 'keep';
  }
  let pick = $state({});
  $effect(() => {
    pick = Object.fromEntries(group.members.map((m) => [m.ref, initial(m)]));
  });
  const keptRefs = $derived(group.members.filter((m) => pick[m.ref] === 'keep').map((m) => m.ref));
  const changed = $derived(group.members.some((m) => pick[m.ref] && pick[m.ref] !== initial(m)));
  const current = $derived(group.members.filter((m) => m.decision !== 'drop').map((m) => m.ref));
  const sameAsNow = $derived(keptRefs.length === current.length && keptRefs.every((r) => current.includes(r)));

  function toggle(m) {
    const next = pick[m.ref] === 'keep' ? 'drop' : 'keep';
    if (next === 'drop' && keptRefs.length <= 1) return; // something is always kept
    pick = { ...pick, [m.ref]: next };
  }

  export function accept() {
    if (busy) return;
    if (changed) onchoose('keep', keptRefs);
    else if (group.can.accept) onchoose('accept', []);
    else if (group.status === 'review') onchoose('keep_all', []);
  }
  export function keepAll() {
    if (!busy && group.can.keep_all) onchoose('keep_all', []);
  }

  const dropWord = $derived(isFolder ? 'Merge' : 'Leave out');
  const REASON_TONE = { conflict: 'warn', changed: 'info', savings: 'neutral' };
  const REASON_WORD = { conflict: 'Rules disagree', changed: 'Changed since you decided' };

  function facts(x) {
    const out = [];
    if (x.width) out.push(`${x.width}×${x.height}`);
    out.push(bytes(x.size));
    if (x.jpeg_quality) out.push(`quality ${x.jpeg_quality}`);
    if (x.duration_s) out.push(seconds(x.duration_s));
    return out.join(' · ');
  }
  function taken(x) {
    if (!x.taken_at) return x.family === 'video' ? '' : 'No camera details';
    const t = new Date(x.taken_at).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
    return x.camera ? `${x.camera}, ${t}` : t;
  }
  function src(x) {
    return x.preview ? previewUrl(x.hex, 'preview') : x.thumb ? previewUrl(x.hex, 'thumb') : null;
  }
  const primaryText = $derived(
    changed ? 'Save my choice' : group.status === 'review' ? (group.can.accept ? 'Accept suggestion' : 'Keep as suggested') : 'Keep this decision',
  );
</script>

<article class="card stack rc" aria-label={group.title}>
  <div class="row between" style="align-items:flex-start">
    <div class="stack" style="gap:2px;flex:1 1 260px;min-width:0">
      <span class="label">{group.kind_text}</span>
      <svelte:element this={heading} class="wrap title">{group.title}</svelte:element>
    </div>
    <div class="row" style="gap:6px">
      {#if group.status === 'review' && group.review_reason === 'savings'}
        <span class="badge neutral num">{group.could_save ? `Would save ${bytes(group.could_save)}` : 'To review'}</span>
      {:else if group.status === 'review'}
        <span class="badge {REASON_TONE[group.review_reason] || 'neutral'}">{REASON_WORD[group.review_reason] || 'To review'}</span>
      {:else if group.status === 'user'}
        <span class="badge info">Your choice</span>
      {:else}
        <span class="badge good">Decided</span>
      {/if}
    </div>
  </div>

  {#if group.status === 'review'}
    <div class="note info suggestion">
      <strong>Suggestion:</strong> {group.suggestion || 'Keep everything.'}
      {#if group.review_text && group.review_reason !== 'savings'}<br /><span class="tiny">{group.review_text}</span>{/if}
    </div>
    <p class="tiny muted">Until you decide: {group.decision}</p>
  {:else}
    <p class="small">{group.decision}</p>
    {#if group.choice}<p class="tiny muted">You chose this{group.choice.actor === 'bulk' ? ' (together with similar groups)' : ''}.</p>{/if}
  {/if}

  {#if isMedia}
    <div class="media" style="--n:{Math.min(group.members.length, 4)}">
      {#each group.members as m (m.ref)}
        {@const p = pick[m.ref] || initial(m)}
        <figure class:dropped={p === 'drop'}>
          <button class="imgbtn" onclick={() => oncompare?.(group.members.indexOf(m))} disabled={!oncompare} title="Compare">
            {#if src(m)}
              <img src={src(m)} alt="Version {m.number}" loading="lazy" class={m.health || ''} />
            {:else}
              <Thumb kind={m.family === 'video' ? 'video' : 'photo'} size={96} />
            {/if}
            <span class="num-badge">{m.number}</span>
          </button>
          {@render sw(m, p)}
          <span class="tiny num">{facts(m)}</span>
          {#if m.health === 'corrupt' || m.health === 'suspect'}<span><GradeBadge grade={m.health} /></span>{/if}
          {#if taken(m)}<span class="tiny muted">{taken(m)}</span>{/if}
          {#if m.archived}
            <a class="tiny wrap" href="/browse?volume={m.archived.volume_id}&dir={m.archived.dir_id}"><strong>{m.archived.label}</strong> · {m.archived.path}</a>
          {/if}
          {#if m.copies > 1}<span class="tiny muted">{plural(m.copies, 'identical copy', 'identical copies')}</span>{/if}
          {#if m.reason}<span class="tiny reason">{m.reason}</span>{/if}
        </figure>
      {/each}
    </div>
  {:else if isSong}
    <ul class="places">
      {#each group.members as m (m.ref)}
        {@const p = pick[m.ref] || initial(m)}
        <li class:dropped={p === 'drop'}>
          <div class="row between" style="align-items:flex-start">
            <span class="wrap" style="flex:1 1 220px">
              <span class="num-inline">{m.number}</span>
              <strong>{m.audio?.quality || bytes(m.size)}</strong>
              {#if m.health === 'corrupt' || m.health === 'suspect'} <GradeBadge grade={m.health} />{/if}
            </span>
            {@render sw(m, p)}
          </div>
          <span class="small wrap">{tagLine(m.audio)}</span>
          <span class="tiny muted num">{songFacts(m)}</span>
          {#if m.clip}
            <audio controls preload="none" src={previewUrl(m.hex, 'clip')}>Your browser can't play this clip.</audio>
          {/if}
          {#if m.archived}
            <a class="tiny wrap" href="/browse?volume={m.archived.volume_id}&dir={m.archived.dir_id}"><strong>{m.archived.label}</strong> · {m.archived.path}</a>
          {/if}
          {#if m.reason}<span class="tiny reason">{m.reason}</span>{/if}
          {#if tagNow[m.ref] && p === 'keep'}
            {@const t = tagNow[m.ref]}
            <div class="tagsrc stack">
              {#if t.archive_path}
                <span class="tiny wrap">In the archive: {t.archive_path}{#if t.current === false}<span class="muted">{' · updating after your latest choices…'}</span>{/if}</span>
              {:else}
                <span class="tiny muted">Working out where it goes in the archive…</span>
              {/if}
              {#if t.from_version}<span class="tiny wrap">{t.from_version[0].toUpperCase() + t.from_version.slice(1)}</span>{/if}
              <label class="tiny row" style="gap:6px">
                <span>Name and tags from</span>
                <select value={t.pick === null || t.pick === undefined ? 'auto' : String(t.pick)} disabled={busy || tagBusy}
                  onchange={(e) => setTagSource(m, e.currentTarget.value)}>
                  <option value="auto">automatic: what it lacks, from the best match</option>
                  <option value="0">its own tags only</option>
                  {#each group.members.filter((o) => o.ref !== m.ref && o.ref.startsWith('content:')) as o (o.ref)}
                    <option value={String(cidOf(o))}>version {o.number} ({o.audio?.quality || bytes(o.size)}): its tags first</option>
                  {/each}
                </select>
              </label>
            </div>
          {/if}
        </li>
      {/each}
    </ul>
    {#if group.members.some((m) => m.clip)}<p class="tiny muted">Each clip is 30 seconds of that file, saved as a small MP3 while checking: enough to tell whether two files are the same recording, not to judge their sound quality.</p>{/if}
  {:else}
    <ul class="places">
      {#each group.members as m (m.ref)}
        {@const p = pick[m.ref] || initial(m)}
        <li class:dropped={p === 'drop'}>
          <div class="row between" style="align-items:flex-start">
            <span class="wrap" style="flex:1 1 220px">
              <span class="num-inline">{m.number}</span>
              <strong>{m.label}</strong> · {m.display_path || m.path}
              {#if m.connected === false}<span class="tiny muted"> (not connected)</span>{/if}
            </span>
            {@render sw(m, p)}
          </div>
          <span class="tiny muted num">
            {#if m.kind_text}{m.kind_text} · {/if}{plural(m.files, 'file')} · {bytes(m.bytes)}
            {#if m.only_here?.files}<span class="warn-text"> · {plural(m.only_here.files, 'file')} only here</span>{/if}
            {#if m.missing?.files} · lacks {m.missing.files}{/if}
          </span>
          {#if m.reason}<span class="tiny reason">{m.reason}</span>{/if}
        </li>
      {/each}
    </ul>
    {#if isFolder}
      <p class="tiny muted">“Merge” keeps that copy's extra files inside the kept copy: nothing is lost. Keep both to archive them separately.</p>
    {/if}
  {/if}

  {#if group.can.keep || group.can.accept}
    <div class="row actions">
      <button class="btn primary" disabled={busy || (!changed && sameAsNow && group.status !== 'review')} onclick={accept}>
        {primaryText}{#if keys}<kbd>{changed ? '↵' : '1'}</kbd>{/if}
      </button>
      {#if group.can.keep_all && !(group.status !== 'review' && group.members.every((m) => m.decision !== 'drop'))}
        <button class="btn" disabled={busy} onclick={keepAll}>
          {isFolder ? 'Keep all separately' : 'Keep everything'}{#if keys}<kbd>2</kbd>{/if}
        </button>
      {/if}
      {#if onskip}<button class="btn quiet" disabled={busy} onclick={onskip}>Skip{#if keys}<kbd>S</kbd>{/if}</button>{/if}
      <span class="spacer"></span>
      {#if oncompare}<button class="btn small quiet" onclick={() => oncompare(0)}>Compare{#if keys}<kbd>C</kbd>{/if}</button>{/if}
      {#if isFolder}<a class="btn small quiet" href="/duplicates/folders/{group.id}">Compare the folders</a>{/if}
      {#if onsimilar}<button class="btn small quiet" onclick={onsimilar}>Same for similar…{#if keys}<kbd>A</kbd>{/if}</button>{/if}
    </div>
  {/if}

  {#if group.trace?.length || group.relations?.length || group.found}
    <details>
      <summary class="small">Why</summary>
      <div class="stack why small" style="gap:6px">
        {#if group.found}<p>{group.found}</p>{/if}
        {#if group.trace?.length}
          <p class="muted">Rules, in order:
            {#each group.trace as t, i}
              <span class:decided={t.result === 'decided'}>{t.label}{t.result === 'decided' ? ' (decided it)' : t.result === 'tie' ? ' (a tie)' : ''}</span>{i < group.trace.length - 1 ? ' → ' : ''}
            {/each}
          </p>
        {/if}
        {#each group.relations || [] as r}
          {@const a = group.members.find((m) => m.content_id === r.a)}
          {@const b = group.members.find((m) => m.content_id === r.b)}
          <p class="muted">{a?.number ?? '?'} and {b?.number ?? '?'}: {r.signals?.join('; ')} ({r.confidence === 'high' ? 'clear' : r.confidence === 'medium' ? 'probable' : 'possible'}).</p>
        {/each}
      </div>
    </details>
  {/if}
</article>

{#snippet sw(m, p)}
  <button class="sw {p}" role="switch" aria-checked={p === 'keep'} onclick={() => toggle(m)} disabled={busy || !group.can.keep}
    aria-label="{p === 'keep' ? 'Keep' : dropWord} number {m.number}" title="Tap to change">
    {#if p === 'keep'}✓ Keep{:else}{isFolder ? '↳ Merge' : '– Leave out'}{/if}
  </button>
{/snippet}

<style>
  .rc {
    gap: 14px;
  }
  .tagsrc {
    gap: 4px;
    margin-top: 4px;
    padding: 8px 10px;
    border-radius: 8px;
    background: var(--surface-2);
  }
  .tagsrc select {
    max-width: 100%;
    font-size: inherit;
  }
  .title {
    font-size: 20px;
  }
  .suggestion {
    font-size: 15px;
  }
  .media {
    display: grid;
    grid-template-columns: repeat(var(--n), minmax(0, 1fr));
    gap: 14px;
  }
  figure {
    margin: 0;
    display: flex;
    flex-direction: column;
    gap: 5px;
    min-width: 0;
  }
  .imgbtn {
    position: relative;
    display: flex;
    align-items: center;
    justify-content: center;
    height: 220px;
    padding: 0;
    border: none;
    background: var(--surface-2);
    border-radius: 10px;
    cursor: pointer;
    overflow: hidden;
  }
  .imgbtn:disabled {
    cursor: default;
  }
  .imgbtn img {
    width: 100%;
    height: 100%;
    object-fit: contain;
  }
  img.corrupt {
    outline: 2px solid var(--bad);
    outline-offset: -2px;
  }
  .num-badge,
  .num-inline {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-width: 24px;
    height: 24px;
    border-radius: 7px;
    font-size: 13px;
    font-weight: 750;
    background: var(--surface);
    color: var(--ink);
    border: 1px solid var(--border-strong);
  }
  .num-badge {
    position: absolute;
    top: 6px;
    left: 6px;
  }
  .num-inline {
    margin-right: 6px;
  }
  .dropped .imgbtn {
    opacity: 0.45;
  }
  .dropped .imgbtn::after {
    content: '';
    position: absolute;
    inset: 0;
    background: repeating-linear-gradient(135deg, transparent 0 10px, rgb(0 0 0 / 0.06) 10px 12px);
  }
  .sw {
    align-self: flex-start;
    min-height: 36px;
    padding: 0 12px;
    border-radius: 999px;
    font: inherit;
    font-size: 14px;
    font-weight: 700;
    cursor: pointer;
    white-space: nowrap;
    border: 1px solid;
  }
  .sw.keep {
    color: var(--good);
    background: var(--good-bg);
    border-color: transparent;
  }
  .sw.drop {
    color: var(--warn);
    background: var(--warn-bg);
    border-color: var(--warn-border);
  }
  .sw:disabled {
    cursor: default;
  }
  .reason {
    color: var(--ink-2);
  }
  .places {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .places li {
    display: flex;
    flex-direction: column;
    gap: 3px;
    padding: 8px 0 8px 12px;
    border-left: 3px solid var(--good);
  }
  .places li.dropped {
    border-left-color: var(--warn-border);
  }
  .places audio {
    width: 100%;
    max-width: 420px;
    height: 36px;
    margin-top: 4px;
  }
  .places li.dropped > .row > .wrap {
    color: var(--muted);
  }
  .warn-text {
    color: var(--warn);
    font-weight: 600;
  }
  .actions {
    gap: 8px;
  }
  .spacer {
    flex: 1 1 auto;
  }
  kbd {
    font: inherit;
    font-size: 11px;
    font-weight: 700;
    border: 1px solid currentColor;
    border-radius: 4px;
    padding: 0 4px;
    margin-left: 6px;
    opacity: 0.7;
  }
  .why {
    margin-top: 6px;
  }
  .decided {
    color: var(--ink);
    font-weight: 650;
  }
  summary {
    cursor: pointer;
    font-weight: 600;
  }
  @media (max-width: 760px) {
    .media {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .imgbtn {
      height: 150px;
    }
    .title {
      font-size: 18px;
    }
    .actions .btn:not(.small) {
      flex: 1 1 140px;
    }
    kbd {
      display: none;
    }
  }
</style>
