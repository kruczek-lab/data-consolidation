<script>
  // One folder that's in several places: what every copy shares, and what only some have.
  import { api, toast } from '../lib/state.svelte.js';
  import { bytes, count, plural } from '../lib/format.js';
  import Thumb from '../lib/components/Thumb.svelte';
  import FileSheet from '../lib/components/FileSheet.svelte';

  let { id } = $props();
  let g = $state(null);
  let err = $state('');
  let fileOpen = $state(null);
  const LETTERS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ';
  const TONE = { identical: 'good', renamed: 'info', near: 'warn', contained: 'info' };

  // What's decided for this folder, and one-click changes.
  let dec = $state(null);
  let busy = $state(false);
  function loadDecision(gid) {
    api.get(`/api/review/groups/${gid}`).then(
      (r) => {
        if (gid === id) dec = r;
      },
      () => (dec = null),
    );
  }
  const decOf = $derived(Object.fromEntries((dec?.members || []).map((m) => [m.dir_id, m])));
  function letterOf(dirId) {
    const i = g ? g.members.findIndex((m) => m.dir_id === dirId) : -1;
    return i >= 0 ? LETTERS[i] : '?';
  }
  async function choose(action, keep = []) {
    busy = true;
    try {
      const r = await api.post(`/api/review/groups/${id}`, { action, keep });
      dec = r.group;
      const cid = r.choice.id;
      toast(r.choice.summary, 'neutral', 6000, { label: 'Undo', run: () => undoChoice(cid) });
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
    }
  }
  async function undoChoice(cid) {
    try {
      await api.post(`/api/review/choices/${cid}/undo`);
      loadDecision(id);
      toast('Back to the automatic choice.');
    } catch (e) {
      toast(e.message, 'bad');
    }
  }

  $effect(() => {
    const gid = id;
    g = null;
    dec = null;
    err = '';
    loadDecision(gid);
    api.get(`/api/duplicates/folders/${gid}`).then(
      (r) => {
        if (gid === id) g = r;
      },
      (e) => (err = e.message),
    );
  });
  function base(p) {
    return p ? p.split('/').pop() : '';
  }
  function dirOf(p) {
    const i = p ? p.lastIndexOf('/') : -1;
    return i > 0 ? p.slice(0, i) : '';
  }
  let showAllRenamed = $state(false);
  // Each distinct name once, with the copies that use it: "Notes.txt in A and C, Notes old.txt in B".
  function names(row) {
    const by = new Map();
    row.in.forEach((p, i) => {
      if (p) by.set(p, [...(by.get(p) || []), LETTERS[i]]);
    });
    return [...by.entries()];
  }
  function first(row) {
    return row.in.find((x) => x) || '';
  }
</script>

<main class="page">
  <p class="small"><a href="/duplicates">← Duplicates</a></p>
  {#if err}
    <p class="note bad">{err}</p>
  {:else if !g}
    <p class="muted">Loading…</p>
  {:else}
    <div class="stack" style="gap:6px">
      <div class="row" style="gap:10px">
        <h1 class="wrap">{g.name || g.members[0]?.name || 'Folder'}</h1>
        <span class="badge {TONE[g.label]}">{g.label_text}</span>
      </div>
      <p class="small">{g.explanation}</p>
    </div>

    {#if dec}
      <section class="card stack decision" aria-labelledby="dec-h">
        <div class="row between">
          <h2 id="dec-h">What happens</h2>
          <span class="badge {dec.status === 'user' ? 'info' : 'good'}">{dec.status === 'user' ? 'Your choice' : 'Decided automatically'}</span>
        </div>
        <p class="small">{dec.decision}</p>
        <div class="row">
          {#if dec.members.some((m) => m.decision === 'drop')}
            <button class="btn small" disabled={busy} onclick={() => choose('keep_all')}>Keep all copies separately</button>
          {/if}
          {#if dec.choice}
            <button class="btn small quiet" disabled={busy} onclick={() => undoChoice(dec.choice.id)}>Back to the automatic choice</button>
          {/if}
        </div>
        <p class="tiny muted">Nothing is lost either way: the files only the other copies have are added to the kept one. Pick a different copy to keep below.</p>
      </section>
    {/if}

    <div class="members">
      {#each g.members as m, i (m.dir_id)}
        <section class="card stack" style="gap:4px">
          <div class="row" style="gap:8px">
            <span class="letter">{LETTERS[i]}</span>
            <strong>{m.label}</strong>
            {#if m.connected}<span class="badge good">connected</span>{/if}
          </div>
          <span class="small wrap">{m.display_path}</span>
          <span class="tiny muted num">{plural(m.files, 'file')} · {bytes(m.bytes)}</span>
          {#if m.only_here?.files}
            <span class="tiny warn-text">{plural(m.only_here.files, 'file')} ({bytes(m.only_here.bytes)}) only here</span>
          {/if}
          {#if m.missing?.files}
            <span class="tiny muted">Lacks {plural(m.missing.files, 'file')} the others have</span>
          {/if}
          <a class="small" href="/browse?volume={m.volume_id}&dir={m.dir_id}">Browse this copy</a>
          {#if decOf[m.dir_id]}
            {@const dm = decOf[m.dir_id]}
            <div class="row" style="gap:8px;margin-top:6px">
              {#if dm.decision === 'drop'}
                <span class="badge warn">{!dm.merge_into ? 'Left out' : m.only_here?.files
                  ? `Not copied; its ${plural(m.only_here.files, 'extra file')} join ${letterOf(dm.merge_into)}`
                  : `Not copied: ${letterOf(dm.merge_into)} has everything`}</span>
              {:else}
                <span class="badge good">Kept</span>
              {/if}
              {#if dm.decision === 'drop' || dec.members.filter((x) => x.decision !== 'drop').length > 1}
                <button class="btn small" disabled={busy} onclick={() => choose('keep', [dm.ref])}>Keep this copy</button>
              {/if}
            </div>
          {/if}
        </section>
      {/each}
    </div>

    <section class="card stack">
      <h2>In every copy</h2>
      <p class="small">
        {plural(g.same.files, 'file')} ({bytes(g.same.bytes)}) {g.same.files === 1 ? 'is' : 'are'} in {g.members.length === 2 ? 'both' : `all ${g.members.length}`} copies.
        {#if g.renamed_total}{plural(g.renamed_total, 'file is', 'files are')} named or placed differently in some of them.{/if}
      </p>
      {#if !g.differences_total && !g.renamed_total}
        <p class="note good">Every copy has exactly the same files, with the same names, in the same places.</p>
      {/if}
    </section>

    {#if g.differences_total}
      <section class="card stack">
        <h2>Not in every copy ({plural(g.differences_total, 'file')})</h2>
        <p class="small muted">✓ means that copy has it. A folder is shown once when all of it is in the same copies.</p>
        <div class="table-box">
          <table>
            <thead>
              <tr>
                <th>File</th>
                {#each g.members as m, i}<th class="mark" title="{m.label} · {m.display_path}">{LETTERS[i]}</th>{/each}
                <th style="text-align:right">Size</th>
              </tr>
            </thead>
            <tbody>
              {#each g.differences as row, k (k)}
                <tr>
                  <td class="wrap">
                    {#if row.folder}
                      <a class="fileline" href={row.dir_id ? `/browse?volume=${row.volume_id}&dir=${row.dir_id}` : null}>
                        <span class="foldericon" aria-hidden="true">
                          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"><path d="M3 6h6l2 2h10v11H3z" /></svg>
                        </span>
                        <span><strong>{base(row.folder)}/</strong><br /><span class="tiny muted">{dirOf(row.folder) ? `${dirOf(row.folder)} · ` : ''}a folder of {plural(row.files, 'file')}</span></span>
                      </a>
                    {:else}
                      <button class="fileline linklike" onclick={() => (fileOpen = row.file_id)}>
                        <Thumb hex={row.hex} has={row.thumb} kind="other" size={36} />
                        <span><strong>{base(first(row))}</strong>{#if dirOf(first(row))}<br /><span class="tiny muted">{dirOf(first(row))}</span>{/if}</span>
                      </button>
                    {/if}
                  </td>
                  {#each row.in as p, i}
                    <td class="mark" title={p ? `${LETTERS[i]}: ${p}` : `Not in ${LETTERS[i]}`}>
                      {#if p}<span class="yes" aria-label="in {LETTERS[i]}">✓</span>{:else}<span class="no" aria-label="not in {LETTERS[i]}">–</span>{/if}
                    </td>
                  {/each}
                  <td class="num nowrap" style="text-align:right">{bytes(row.size)}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
        {#if g.difference_rows > g.differences.length}
          <p class="tiny muted">Showing the first {count(g.differences.length)} rows. Browse each copy to see the rest.</p>
        {/if}
      </section>
    {/if}

    {#if g.renamed_total}
      <section class="card stack">
        <h2>Same file, different name or place ({count(g.renamed_total)})</h2>
        <ul class="renamed small">
          {#each g.renamed.slice(0, showAllRenamed ? undefined : 15) as row, k (k)}
            <li>
              {#each names(row) as [p, letters]}
                <span class="wrap">{#each letters as l}<span class="letter sm">{l}</span>{/each} {p}</span>
              {/each}
            </li>
          {/each}
        </ul>
        {#if !showAllRenamed && g.renamed.length > 15}
          <button class="btn small" onclick={() => (showAllRenamed = true)}>Show all {count(g.renamed.length)}</button>
        {:else if g.renamed_total > g.renamed.length}
          <p class="tiny muted">Showing the first {count(g.renamed.length)}.</p>
        {/if}
      </section>
    {/if}
  {/if}

  {#if fileOpen}
    <FileSheet fileId={fileOpen} onclose={() => (fileOpen = null)} />
  {/if}
</main>

<style>
  .members {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 10px;
  }
  .letter {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 24px;
    height: 24px;
    border-radius: 6px;
    background: var(--surface-2);
    border: 1px solid var(--border-strong);
    font-size: 13px;
    font-weight: 700;
    flex: none;
  }
  .letter.sm {
    margin-right: 3px;
    width: 20px;
    height: 20px;
    font-size: 11px;
  }
  .warn-text {
    color: var(--warn);
    font-weight: 600;
  }
  .mark {
    text-align: center;
    width: 32px;
  }
  .yes {
    color: var(--good);
    font-weight: 700;
  }
  .no {
    color: var(--muted);
  }
  .fileline {
    display: flex;
    gap: 10px;
    align-items: flex-start;
  }
  a.fileline {
    color: inherit;
    text-decoration: none;
  }
  a.fileline strong {
    color: var(--accent);
  }
  .foldericon {
    width: 36px;
    height: 36px;
    flex: none;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    border-radius: 8px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    color: var(--muted);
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
  .renamed {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .renamed li {
    display: flex;
    flex-direction: column;
    gap: 3px;
    padding-bottom: 8px;
    border-bottom: 1px solid var(--border);
  }
</style>
