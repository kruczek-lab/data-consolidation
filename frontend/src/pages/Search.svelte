<script>
  import { onMount } from 'svelte';
  import { api, query, setQuery } from '../lib/state.svelte.js';
  import { bytes, mtime } from '../lib/format.js';

  const q0 = query();
  let q = $state(q0.get('q') || '');
  let type = $state(q0.get('type') || 'all');
  let volume = $state(q0.get('volume') || '');
  let res = $state(null);
  let drives = $state([]);
  let detail = $state(null);
  let err = $state('');
  let timer;

  onMount(async () => {
    try {
      drives = (await api.get('/api/drives')).drives.filter((d) => d.role === 'source');
    } catch {
      drives = [];
    }
    if (q) run();
  });

  async function run() {
    setQuery({ q, type: type === 'all' ? null : type, volume: volume || null });
    if (!q.trim()) {
      res = null;
      return;
    }
    try {
      const p = new URLSearchParams({ q, type, limit: '100' });
      if (volume) p.set('volume_id', volume);
      res = await api.get(`/api/search?${p}`);
      err = '';
    } catch (e) {
      err = e.message;
    }
  }
  function typed() {
    clearTimeout(timer);
    timer = setTimeout(run, 250);
  }
  async function open(f) {
    try {
      detail = await api.get(`/api/files/${f.id}`);
    } catch (e) {
      err = e.message;
    }
  }
</script>

<main class="page">
  <h1>Search the catalog</h1>
  <p class="muted small">
    Find a file or folder by name on every drive, including the ones that aren't plugged in. Pick a file to see every copy.
  </p>
  <form class="stack" onsubmit={(e) => { e.preventDefault(); run(); }}>
    <label class="sr-only" for="q">Search</label>
    <input id="q" type="search" bind:value={q} oninput={typed} placeholder="e.g. Christmas 2009, IMG_0412, Thesis" autocomplete="off" />
    <div class="row">
      <div class="chips" role="group" aria-label="What to find">
        {#each [['all', 'Everything'], ['files', 'Files'], ['folders', 'Folders']] as [id, text]}
          <button type="button" class="chip" aria-pressed={type === id} onclick={() => { type = id; run(); }}>{text}</button>
        {/each}
      </div>
      <select bind:value={volume} onchange={run} aria-label="Drive" style="max-width:280px">
        <option value="">All drives</option>
        {#each drives as d}<option value={String(d.id)}>{d.label}</option>{/each}
      </select>
    </div>
  </form>
  {#if err}<p class="note bad">{err}</p>{/if}

  {#if res}
    {#if res.folders.length}
      <section class="card stack" aria-labelledby="fold-h">
        <h2 id="fold-h">Folders ({res.folders.length}{res.folders.length >= 100 ? '+' : ''})</h2>
        <div class="table-box">
          <table>
            <tbody>
              {#each res.folders as f (f.id)}
                <tr>
                  <td class="wrap"><a href="/browse?volume={f.volume_id}&dir={f.id}">{f.path || '/'}</a>
                    {#if f.flag_labels.length}<br /><span class="tiny muted">{f.flag_labels.join(', ')}</span>{/if}</td>
                  <td class="nowrap">{f.label}</td>
                  <td class="num nowrap" style="text-align:right">{f.n_bytes !== null ? bytes(f.n_bytes) : ''}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </section>
    {/if}
    {#if res.files.length}
      <section class="card stack" aria-labelledby="file-h">
        <h2 id="file-h">Files ({res.files.length}{res.files.length >= 100 ? '+' : ''})</h2>
        <div class="table-box">
          <table>
            <tbody>
              {#each res.files as f (f.id)}
                <tr>
                  <td class="wrap">
                    <button class="linklike" onclick={() => open(f)}>{f.name}</button><br />
                    <span class="tiny muted">{f.dir_path || '/'}</span>
                    {#if f.flag_labels.length}<br /><span class="tiny muted">{f.flag_labels.join(', ')}</span>{/if}
                  </td>
                  <td class="nowrap">{f.label}</td>
                  <td class="nowrap">
                    {#if f.other_drives > 0}<span class="badge info">also on {f.other_drives} other drive{f.other_drives > 1 ? 's' : ''}</span>
                    {:else if f.hash_state === 'full'}<span class="badge warn">only here</span>{/if}
                  </td>
                  <td class="num nowrap" style="text-align:right">{bytes(f.size)}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </section>
    {/if}
    {#if !res.files.length && !res.folders.length}
      <p class="muted">Nothing called “{res.query}” on any scanned drive.</p>
    {/if}
  {/if}

  {#if detail}
    <div class="sheet" role="dialog" aria-modal="true" aria-labelledby="det-h">
      <div class="card stack sheet-body">
        <div class="row between">
          <h2 id="det-h" class="wrap">{detail.name}</h2>
          <button class="btn small" onclick={() => (detail = null)}>Close</button>
        </div>
        <p class="small"><strong>{detail.label}</strong> · <span class="wrap">{detail.path}</span></p>
        <p class="small muted">{bytes(detail.size)} · modified {mtime(detail.mtime_ns)}{detail.flag_labels.length ? ` · ${detail.flag_labels.join(', ')}` : ''}</p>
        {#if detail.read_error}<p class="note bad">Couldn't be read: {detail.read_error}</p>{/if}
        {#if detail.blake3}<p class="tiny muted wrap">Fingerprint (BLAKE3): <span class="mono">{detail.blake3}</span></p>{/if}
        <h3>{detail.copies.length ? `${detail.copies.length} other ${detail.copies.length === 1 ? 'copy' : 'copies'}, byte for byte identical` : detail.blake3 ? 'No other copies anywhere' : 'Not fingerprinted yet'}</h3>
        {#each detail.copies as c}
          <p class="small"><strong>{c.label}</strong>{c.connected ? ' (connected)' : ''} · <a class="wrap" href="/browse?volume={c.volume_id}&dir={c.dir_id}">{c.path}</a></p>
        {/each}
        {#if detail.possible_copies.length}
          <p class="small muted">Files with the same size that may be copies (confirmed once they're fingerprinted):</p>
          {#each detail.possible_copies as c}
            <p class="small"><strong>{c.label}</strong> · <span class="wrap">{c.path}</span></p>
          {/each}
        {/if}
        <p><a href="/browse?volume={detail.volume_id}&dir={detail.dir_id}">Open its folder</a></p>
      </div>
    </div>
  {/if}
</main>

<style>
  .linklike {
    background: none;
    border: none;
    padding: 0;
    font: inherit;
    font-weight: 600;
    color: var(--accent);
    cursor: pointer;
    text-align: left;
    min-height: 32px;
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
    max-width: 720px;
    max-height: 80vh;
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
