<script>
  import { untrack } from 'svelte';
  import { api, query, setQuery, live, toast } from '../lib/state.svelte.js';
  import { bytes, count, plural, ago } from '../lib/format.js';
  import Thumb from '../lib/components/Thumb.svelte';
  import GradeBadge from '../lib/components/GradeBadge.svelte';
  import FileSheet from '../lib/components/FileSheet.svelte';
  import PhotoCompare from '../lib/components/PhotoCompare.svelte';

  const q0 = query();
  let tab = $state(q0.get('tab') || 'folders');
  let photoKind = $state(q0.get('kind') || 'near_photo');
  let sum = $state(null);
  let list = $state(null);
  let items = $state([]);
  let err = $state('');
  let loading = $state(false);
  let fileOpen = $state(null);
  let groupOpen = $state(-1);

  const TABS = [
    ['folders', 'Folders'],
    ['photos', 'Similar photos'],
    ['songs', 'Songs'],
    ['exact', 'Exact copies'],
    ['libraries', 'Libraries'],
  ];
  const PHOTO_KINDS = [
    ['near_photo', 'Same photo'],
    ['burst', 'Bursts'],
    ['edit', 'Edits'],
    ['near_video', 'Videos'],
  ];
  const LABEL_TONE = { identical: 'good', renamed: 'info', near: 'warn', contained: 'info' };
  const CONF = { high: ['Clear case', 'good'], medium: ['Probably', 'info'], low: ['Maybe', 'neutral'] };

  async function loadSummary() {
    try {
      sum = await api.get('/api/duplicates');
    } catch (e) {
      err = e.message;
    }
  }
  async function load(offset = 0) {
    loading = true;
    try {
      let url;
      if (tab === 'exact') url = `/api/duplicates/exact?offset=${offset}&limit=60`;
      else if (tab === 'folders') url = `/api/duplicates/folders?offset=${offset}&limit=40`;
      else if (tab === 'photos') url = `/api/duplicates/photos?kind=${photoKind}&offset=${offset}&limit=30`;
      else if (tab === 'songs') url = `/api/duplicates/photos?kind=music&offset=${offset}&limit=40`;
      else url = '/api/duplicates/libraries';
      const r = await api.get(url);
      list = r;
      items = offset ? [...items, ...r.items] : r.items;
      err = '';
    } catch (e) {
      err = e.message;
    } finally {
      loading = false;
    }
  }
  $effect(() => {
    const params = { tab: tab === 'folders' ? null : tab, kind: tab === 'photos' && photoKind !== 'near_photo' ? photoKind : null };
    untrack(() => {
      setQuery(params);
      load(0);
    });
  });
  // Load the summary now, and again when a job starts or finishes (a scan, or the duplicate search itself).
  let lastJobs = null;
  $effect(() => {
    const now = live.jobs.map((j) => `${j.id}:${j.state}`).join(',');
    untrack(() => {
      if (now !== lastJobs) {
        const wasRunning = sum?.status?.running;
        loadSummary().then(() => {
          // A search just finished: show its results, unless something is open.
          if (wasRunning && !sum?.status?.running && groupOpen < 0 && !fileOpen) load(0);
        });
      }
      lastJobs = now;
    });
  });

  async function checkNow() {
    try {
      await api.post('/api/analyze');
      toast('Looking for duplicates…');
      loadSummary();
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
  const st = $derived(sum?.status);
  const tileText = $derived(
    sum
      ? {
          folders: [count(sum.folders.groups), sum.folders.groups === 1 ? 'folder in several places' : 'folders in several places'],
          photos: [count(sum.photos.near_photo.groups), sum.photos.near_photo.groups === 1 ? 'photo in several versions' : 'photos in several versions'],
          songs: [count(sum.music?.groups ?? 0), (sum.music?.groups ?? 0) === 1 ? 'song in several files' : 'songs in several files'],
          exact: [bytes(sum.exact.extra_bytes), `in ${plural(sum.exact.extra_copies, 'extra copy', 'extra copies')}`],
          libraries: [count(sum.libraries.items), sum.libraries.items === 1 ? 'library kept whole' : 'libraries kept whole'],
        }
      : null,
  );
  function kindCount(k) {
    return sum?.photos?.[k]?.groups ?? 0;
  }
</script>

<main class="page">
  <div class="stack" style="gap:6px">
    <h1>Duplicates</h1>
    <p class="muted small">
      What's stored more than once, across all your drives, and what's decided for each: the best copy is kept plus
      anything only the others have. Anything the rules aren't sure of is kept, with a suggestion on <a href="/review">Review</a>.
    </p>
    {#if st}
      <p class="small row" style="gap:8px">
        {#if st.running}
          <span class="badge info">Looking for duplicates…</span><span class="muted">{st.phase || ''}</span>
        {:else if st.failed}
          <span class="badge bad">The last search stopped with an error</span>
          <button class="btn small" onclick={checkNow}>Try again</button>
        {:else if !st.ever}
          <span class="muted">Not looked for yet. It runs by itself after each scan.</span>
          <button class="btn small" onclick={checkNow}>Look now</button>
        {:else}
          <span class="muted">{st.up_to_date ? 'Up to date' : 'Out of date'} · last looked {ago(st.finished_at)}</span>
          <button class="btn small quiet" onclick={checkNow}>Look again</button>
        {/if}
      </p>
    {/if}
  </div>
  {#if err}<p class="note bad">{err}</p>{/if}

  {#if tileText}
    <div class="tiles" role="tablist" aria-label="What kind of duplicates">
      {#each TABS as [id, name]}
        <button class="tile" role="tab" aria-selected={tab === id} onclick={() => { tab = id; }}>
          <span class="small">{name}</span>
          <span class="big num">{tileText[id][0]}</span>
          <span class="tiny">{tileText[id][1]}</span>
        </button>
      {/each}
    </div>
  {/if}

  {#if tab === 'photos'}
    <div class="chips" role="group" aria-label="Kind">
      {#each PHOTO_KINDS as [id, name]}
        <button class="chip" aria-pressed={photoKind === id} onclick={() => { photoKind = id; load(0); setQuery({ kind: id === 'near_photo' ? null : id }); }}>
          {name} {count(kindCount(id))}
        </button>
      {/each}
    </div>
    <p class="small muted">
      {#if photoKind === 'near_photo'}The same photo in different files: smaller, saved again at lower quality, or damaged. The best one is marked.
      {:else if photoKind === 'burst'}Shots taken moments apart. They're different photos, so they're all kept.
      {:else if photoKind === 'edit'}Edited versions next to their originals. Edits are always kept.
      {:else}The same video, re-encoded or shrunk for sharing.{/if}
    </p>
  {/if}

  {#if list}
    {#if !items.length && !loading}
      <p class="card muted">
        {tab === 'folders' ? 'No folders found in more than one place.' : tab === 'photos' ? 'Nothing found here.' :
          tab === 'songs' ? 'No song found in more than one file yet. Songs are matched by how they sound, so this needs drives scanned with health checks on.' :
          tab === 'exact' ? 'No exact copies found.' : 'No photo libraries, apps or repositories found.'}
        {#if st && !st.ever}They're looked for once a drive has been scanned.{/if}
      </p>
    {/if}

    {#if tab === 'folders'}
      <div class="stack">
        {#each items as g (g.id)}
          <article class="card stack" style="gap:10px">
            <div class="row between" style="align-items:flex-start">
              <p class="wrap" style="flex:1 1 300px"><strong>{g.explanation}</strong></p>
              <span class="badge {LABEL_TONE[g.label]}">{g.label_text}</span>
            </div>
            <ul class="members">
              {#each g.members as m}
                <li>
                  <span><strong>{m.label}</strong> · <span class="wrap">{m.display_path}</span></span>
                  <span class="tiny muted num">
                    {plural(m.files, 'file')} · {bytes(m.bytes)}
                    {#if m.only_here?.files}<span class="warn-text"> · {count(m.only_here.files)} only here</span>{/if}
                    {#if m.missing?.files}<span> · {count(m.missing.files)} missing</span>{/if}
                  </span>
                </li>
              {/each}
            </ul>
            {#if g.decision}<p class="small decision">{g.decision}</p>{/if}
            <div class="row">
              <a class="btn small" href="/duplicates/folders/{g.id}">Compare{g.decision ? ' or change' : ' the copies'}</a>
              {#if g.savings_bytes > 0}<span class="tiny muted">Keeping one copy plus what only the others have would save {bytes(g.savings_bytes)}</span>{/if}
            </div>
          </article>
        {/each}
      </div>
    {:else if tab === 'photos'}
      <div class="stack">
        {#each items as g, i (g.id)}
          <button class="card group" onclick={() => (groupOpen = i)}>
            <div class="strip">
              {#each g.members.slice(0, 6) as m}
                <div class="cell">
                  <Thumb hex={m.hex} has={m.thumb} kind={m.family === 'video' ? 'video' : 'photo'} grade={m.health === 'corrupt' || m.health === 'suspect' ? m.health : null} size={96} />
                  <span class="tiny role">{m.role_text}{#if m.decision === 'drop'}<span class="out"> · left out</span>{:else if m.suggested === 'drop'}<span class="sugg"> · suggested out</span>{/if}</span>
                  <span class="tiny muted num">{m.width ? `${m.width}×${m.height}` : m.duration_s ? '' : '\u00a0'}<br />{bytes(m.size)}</span>
                </div>
              {/each}
            </div>
            <div class="row between" style="width:100%">
              <span class="small">{g.explanation}</span>
              {#if photoKind === 'near_photo' || photoKind === 'near_video'}
                <span class="badge {CONF[g.confidence]?.[1] || 'neutral'}">{CONF[g.confidence]?.[0] || ''}</span>
              {/if}
            </div>
            <span class="tiny muted wrap">{g.members[0]?.places?.[0]?.label} · {g.members[0]?.places?.[0]?.path}</span>
            {#if g.decision}<span class="small decision">{g.status === 'review' ? 'Waiting for you: ' : ''}{g.decision}</span>{/if}
          </button>
        {/each}
      </div>
    {:else if tab === 'songs'}
      <p class="small muted">
        The same recording in several files: identical sound with other tags, another format, or lower quality. Matched
        by how they sound, so names and tags don't need to agree. Remasters, live versions and remixes are different
        recordings and aren't listed.
      </p>
      <div class="stack">
        {#each items as g (g.id)}
          <article class="card stack" style="gap:8px">
            <span class="small"><strong>{g.explanation}</strong></span>
            <ul class="members">
              {#each g.members as m}
                <li>
                  <span class="wrap">
                    <span class="tiny role">{m.role_text}</span>
                    {m.audio?.quality || bytes(m.size)}
                    {#if m.decision === 'drop'}<span class="out tiny"> · left out</span>{:else if m.suggested === 'drop'}<span class="sugg tiny"> · suggested out</span>{/if}
                    {#if m.health === 'corrupt' || m.health === 'suspect'}<GradeBadge grade={m.health} />{/if}
                  </span>
                  <span class="tiny muted wrap">{m.places?.[0]?.label} · {m.places?.[0]?.path}</span>
                </li>
              {/each}
            </ul>
            {#if g.decision}<span class="small decision">{g.status === 'review' ? 'Waiting for you: ' : ''}{g.decision}</span>{/if}
            <div class="row"><a class="btn small" href="/review?group={g.id}">{g.status === 'review' ? 'Decide' : 'See or change the decision'}</a></div>
          </article>
        {/each}
      </div>
    {:else if tab === 'exact'}
      <section class="card stack">
        <p class="small muted">The same bytes in more than one place, largest waste first. Tap one to see every copy.</p>
        <div class="table-box">
          <table>
            <tbody>
              {#each items as f (f.content_id)}
                <tr>
                  <td class="wrap">
                    <button class="fileline linklike" onclick={() => (fileOpen = f.file_id)}>
                      <Thumb hex={f.hex} has={f.thumb} kind="other" size={40} />
                      <span><strong>{f.name}</strong><br /><span class="tiny muted">{f.label} · {f.path}</span></span>
                    </button>
                  </td>
                  <td class="nowrap small">{f.copies} copies<br /><span class="tiny muted">{f.drives.join(', ')}</span></td>
                  <td class="num nowrap" style="text-align:right">{bytes(f.extra_bytes)}<br /><span class="tiny muted">{bytes(f.size)} each</span></td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </section>
    {:else}
      <section class="card stack">
        <p class="small muted">
          Folders that only make sense whole: photo libraries, Lightroom catalogs, apps, code repositories, virtual machines.
          They're archived as they are, never split up or reorganised.
        </p>
        <div class="table-box">
          <table>
            <tbody>
              {#each items as l (l.id)}
                <tr>
                  <td class="wrap">
                    <span class="badge neutral">{l.kind_text}</span> <strong>{l.name}</strong><br />
                    <a class="tiny" href="/browse?volume={l.volume_id}&dir={l.dir_id}">{l.label} · {l.path}</a>
                    {#if l.identical_copies.length}<br /><span class="tiny">Identical copy on {l.identical_copies.map((c) => `${c.label} (${c.path})`).join(', ')}</span>{/if}
                    {#if l.also_outside.files}<br /><span class="tiny muted">{plural(l.also_outside.files, 'file')} inside also exist outside it</span>{/if}
                  </td>
                  <td class="num nowrap" style="text-align:right">{bytes(l.bytes)}<br /><span class="tiny muted">{plural(l.files, 'file')}</span></td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </section>
    {/if}
    {#if list.total && items.length < list.total}
      <button class="btn" disabled={loading} onclick={() => load(items.length)}>Show more ({count(list.total - items.length)} left)</button>
    {/if}
  {:else if !err}
    <p class="muted">Loading…</p>
  {/if}

  {#if fileOpen}
    <FileSheet fileId={fileOpen} onclose={() => (fileOpen = null)} />
  {/if}
  {#if groupOpen >= 0 && items[groupOpen]}
    <PhotoCompare group={items[groupOpen]} onclose={() => (groupOpen = -1)} position="{groupOpen + 1} of {list.total}"
      decisionHref={items[groupOpen].status ? `/review?group=${items[groupOpen].id}` : null}
      onprev={groupOpen > 0 ? () => groupOpen-- : null}
      onnext={groupOpen < items.length - 1 ? () => groupOpen++ : items.length < list.total ? async () => { await load(items.length); groupOpen++; } : null} />
  {/if}
</main>

<style>
  .tiles {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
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
    font-size: 24px;
  }
  .tile[aria-selected='true'] {
    border: 2px solid var(--accent);
    background: var(--accent-bg);
    color: var(--accent-ink);
  }
  .members {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .members li {
    display: flex;
    flex-direction: column;
    gap: 1px;
    padding-left: 10px;
    border-left: 3px solid var(--border);
  }
  .warn-text {
    color: var(--warn);
    font-weight: 600;
  }
  .group {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 8px;
    font: inherit;
    color: var(--ink);
    text-align: left;
    cursor: pointer;
    width: 100%;
  }
  .group:hover {
    border-color: var(--border-strong);
  }
  .strip {
    display: flex;
    gap: 10px;
    overflow-x: auto;
    max-width: 100%;
  }
  .cell {
    display: flex;
    flex-direction: column;
    gap: 2px;
    width: 104px;
    flex: none;
  }
  .role {
    font-weight: 650;
  }
  .out {
    color: var(--warn);
  }
  .sugg {
    color: var(--muted);
    font-weight: 500;
  }
  .decision {
    border-left: 3px solid var(--good);
    padding-left: 10px;
  }
  .fileline {
    display: flex;
    gap: 10px;
    align-items: flex-start;
  }
  .linklike {
    background: none;
    border: none;
    padding: 0;
    font: inherit;
    color: inherit;
    cursor: pointer;
    text-align: left;
  }
  @media (max-width: 420px) {
    .tiles {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }
</style>
