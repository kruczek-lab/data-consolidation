<script>
  // A file's details in a sheet: where it is, every copy, and how its check came out.
  import { onMount } from 'svelte';
  import { api, toast } from '../state.svelte.js';
  import { bytes, mtime, previewUrl, seconds, datetime } from '../format.js';
  import GradeBadge from './GradeBadge.svelte';

  let { fileId, onclose, onprev = null, onnext = null, position = '' } = $props();
  let d = $state(null);
  let err = $state('');
  let closeBtn = $state();

  function fetchFile(id) {
    return api.get(`/api/files/${id}`).then(
      (r) => {
        if (id === fileId) d = r;
      },
      (e) => (err = e.message),
    );
  }
  $effect(() => {
    d = null;
    fetchFile(fileId);
  });
  const DECISION = {
    keep: ['Archived', 'good'], drop: ['Left out', 'warn'], quarantine: ['To quarantine', 'bad'],
    keep_flagged: ['Archived, flagged', 'warn'], library: ['Archived whole', 'good'], skipped: ['Not archived', 'neutral'],
    pending: ['Not decided yet', 'neutral'], unreadable: ["Can't be archived", 'bad'],
  };
  let choosing = $state(false);
  async function archiveThis() {
    choosing = true;
    try {
      const r = await api.post(`/api/review/exact/${d.decision.content_id}`, { keep: [d.id] });
      toast(r.choice?.summary || 'This copy will be archived instead.');
      await fetchFile(d.id);
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      choosing = false;
    }
  }
  onMount(() => closeBtn?.focus());

  function key(e) {
    if (e.key === 'Escape') onclose();
    else if (e.key === 'ArrowLeft' && onprev) onprev();
    else if (e.key === 'ArrowRight' && onnext) onnext();
  }
  // Swipe left or right on a phone to move through the list.
  let touchX = null;
  function touchstart(e) {
    touchX = e.touches.length === 1 ? e.touches[0].clientX : null;
  }
  function touchend(e) {
    if (touchX === null) return;
    const dx = e.changedTouches[0].clientX - touchX;
    touchX = null;
    if (Math.abs(dx) < 60) return;
    if (dx < 0 && onnext) onnext();
    if (dx > 0 && onprev) onprev();
  }
  const h = $derived(d?.health);
  const m = $derived(h?.meta || {});
  const facts = $derived.by(() => {
    const out = [];
    if (!h) return out;
    if (m.width && m.height) out.push(['Size', `${m.width} × ${m.height}`]);
    if (m.make || m.model) out.push(['Camera', [m.make, m.model?.startsWith(m.make) ? m.model.slice(m.make.length).trim() : m.model].filter(Boolean).join(' ')]);
    if (m.taken_at) out.push(['Taken', new Date(m.taken_at).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })]);
    if (m.creation_time) out.push(['Recorded', datetime(m.creation_time)]);
    if (m.duration_s) out.push(['Length', seconds(m.duration_s)]);
    if (m.artist || m.album_artist) out.push(['Artist', m.artist || m.album_artist]);
    if (m.album) out.push(['Album', m.album]);
    if (m.title) out.push(['Title', m.title]);
    if (m.codec) out.push(['Format', `${m.codec}${m.lossless ? ' (lossless)' : ''}${m.bitrate ? `, ${Math.round(m.bitrate / 1000)} kbps` : ''}`]);
    if (m.jpeg_quality) out.push(['JPEG quality', `about ${m.jpeg_quality}`]);
    if (m.software) out.push(['Saved by', m.software]);
    if (m.drm) out.push(['Copy protection', 'Yes (iTunes)']);
    if (m.live_photo_id) out.push(['Live Photo', 'The moving part of an iPhone Live Photo']);
    return out;
  });
  const SURE = { medium: ' (probably)', low: ' (maybe)' };
  const findings = $derived((h?.reasons || []).filter((r) => r.code !== 'OK'));
</script>

<svelte:window onkeydown={key} />

<div class="sheet" role="dialog" aria-modal="true" aria-labelledby="sheet-h" tabindex="-1"
  onclick={(e) => e.target === e.currentTarget && onclose()} onkeydown={() => {}} ontouchstart={touchstart} ontouchend={touchend}>
  <div class="card stack sheet-body">
    <div class="row between">
      <h2 id="sheet-h" class="wrap">{d ? d.name : 'Loading…'}</h2>
      <div class="row" style="gap:6px">
        {#if onprev || onnext}
          <button class="btn small" disabled={!onprev} onclick={() => onprev?.()} aria-label="Previous" title="Previous (←)">‹</button>
          {#if position}<span class="tiny muted num">{position}</span>{/if}
          <button class="btn small" disabled={!onnext} onclick={() => onnext?.()} aria-label="Next" title="Next (→)">›</button>
        {/if}
        <button class="btn small" bind:this={closeBtn} onclick={onclose}>Close</button>
      </div>
    </div>
    {#if err}<p class="note bad">{err}</p>{/if}
    {#if d}
      {#if h && (h.preview || h.thumb)}
        <figure class="preview {h.grade}">
          <img src={previewUrl(h.hex, h.preview ? 'preview' : 'thumb')} alt="Preview of {d.name}" />
          {#if h.grade === 'corrupt' && h.group === 'photos'}
            <figcaption class="tiny muted">As it decodes now. Missing parts show as flat gray or garbled stripes.</figcaption>
          {/if}
        </figure>
      {/if}
      {#if h?.clip}
        <audio controls preload="none" src={previewUrl(h.hex, 'clip')}>Your browser can't play this clip.</audio>
        <p class="tiny muted">A 30-second clip, made while checking.</p>
      {/if}

      {#if h}
        <div class="stack health" style="gap:6px">
          <div class="row">
            <GradeBadge grade={h.grade} />
            {#if h.level_label}<span class="tiny muted">{h.level_label}</span>{/if}
          </div>
          {#if h.grade !== 'healthy'}<p class="small">{h.summary}</p>{/if}
          {#each findings as r}
            {#if r.text !== h.summary || h.grade === 'healthy'}
              <p class="small {r.grade === 'healthy' ? 'muted' : ''}">{r.grade === 'healthy' ? '' : '• '}{r.text}</p>
            {/if}
          {/each}
          {#if h.grade === 'corrupt'}
            <p class="tiny muted">Nothing is ever deleted. When no healthy copy turns up, damaged files go to a quarantine folder in the archive.</p>
          {/if}
        </div>
      {/if}

      {#if d.decision}
        {@const dc = d.decision}
        {@const w = DECISION[dc.kind] || ['', 'neutral']}
        <div class="decision stack" style="gap:6px">
          <p class="small"><span class="badge {w[1]}">{w[0]}</span> {dc.text}</p>
          <div class="row" style="gap:6px">
            {#if dc.content_id && !dc.this_is_archived && dc.kind !== 'drop'}
              <button class="btn small" disabled={choosing} onclick={archiveThis}>Archive this copy instead</button>
            {/if}
            {#if dc.group_id}<a class="btn small quiet" href="/review?group={dc.group_id}">See the decision</a>{/if}
          </div>
        </div>
      {/if}

      <p class="small"><strong>{d.label}</strong> · <span class="wrap">{d.path}</span></p>
      <p class="small muted">{bytes(d.size)} · modified {mtime(d.mtime_ns)}{d.flag_labels.length ? ` · ${d.flag_labels.join(', ')}` : ''}</p>
      {#if facts.length}
        <dl class="facts small">
          {#each facts as [k, v]}<dt class="muted">{k}</dt><dd class="wrap">{v}</dd>{/each}
        </dl>
      {/if}
      {#if d.read_error}<p class="note bad">Couldn't be read: {d.read_error}</p>{/if}
      {#if d.blake3}<p class="tiny muted wrap">Fingerprint (BLAKE3): <span class="mono">{d.blake3}</span></p>{/if}
      <h3>{d.copies.length ? `${d.copies.length} other ${d.copies.length === 1 ? 'copy' : 'copies'}, byte for byte identical` : d.blake3 ? 'No other copies anywhere' : 'Not fingerprinted yet'}</h3>
      {#if d.copies.length && h && h.grade !== 'healthy'}
        <p class="tiny muted">Identical copies are identical damage. A healthy version of this {h.group === 'photos' ? 'photo' : 'file'} would have different bytes: any that turned up are listed below under other versions.</p>
      {/if}
      {#each d.copies as c}
        <p class="small"><strong>{c.label}</strong>{c.connected ? ' (connected)' : ''} · <a class="wrap" href="/browse?volume={c.volume_id}&dir={c.dir_id}">{c.path}</a></p>
      {/each}
      {#if d.possible_copies.length}
        <p class="small muted">Files with the same size that may be copies (confirmed once they're fingerprinted):</p>
        {#each d.possible_copies as c}
          <p class="small"><strong>{c.label}</strong> · <span class="wrap">{c.path}</span></p>
        {/each}
      {/if}
      {#if d.unit}
        <h3>Part of a {d.unit.kind_text}</h3>
        <p class="small">These files belong together and are always kept together:
          {#each d.unit.members as u, i}{i ? ', ' : ' '}<span class={u.file_id === d.id ? 'strong' : ''}>{u.name}</span>{/each}.</p>
      {/if}
      {#if d.similar?.length}
        <h3>Other versions of this {h?.group === 'videos' || d.similar[0].kind === 'reencode' ? 'video' : 'picture'}</h3>
        {#each d.similar as s}
          <p class="small">
            {s.text[0].toUpperCase() + s.text.slice(1)}{s.better === 'this' ? '; this one is better' : s.better === 'other' ? '; the other one is better' : ''}{SURE[s.confidence] || ''}.
            <br /><strong>{s.label}</strong> · <a class="wrap" href="/browse?volume={s.volume_id}&dir={s.dir_id}">{s.path}</a>
          </p>
        {/each}
      {/if}
      {#if d.library}
        <p class="note neutral small">Inside a {d.library.kind_text.toLowerCase()}, “{d.library.name}”. It's archived whole, exactly as it is, never split up.</p>
      {/if}
      <p><a href="/browse?volume={d.volume_id}&dir={d.dir_id}">Open its folder</a></p>
    {/if}
  </div>
</div>

<style>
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
    max-width: 760px;
    max-height: 86vh;
    overflow: auto;
    margin-bottom: 64px;
  }
  .preview {
    margin: 0;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .preview img {
    width: 100%;
    max-height: 52vh;
    object-fit: contain;
    background: var(--surface-2);
    border-radius: 10px;
  }
  .preview.corrupt img {
    outline: 2px solid var(--bad);
  }
  .preview.suspect img {
    outline: 2px solid var(--warn);
  }
  audio {
    width: 100%;
  }
  .facts {
    display: grid;
    grid-template-columns: max-content 1fr;
    gap: 2px 14px;
    margin: 0;
  }
  .facts dd {
    margin: 0;
  }
  .strong {
    font-weight: 700;
  }
  .decision {
    border-left: 3px solid var(--border-strong);
    padding-left: 12px;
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
