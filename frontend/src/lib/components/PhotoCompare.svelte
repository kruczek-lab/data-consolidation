<script>
  // A group of similar photos (or videos) side by side, or one at a time so small differences jump out.
  import { onMount } from 'svelte';
  import { bytes, plural, previewUrl, seconds } from '../format.js';
  import GradeBadge from './GradeBadge.svelte';
  import Thumb from './Thumb.svelte';

  let { group, onclose, onprev = null, onnext = null, position = '', decisionHref = null } = $props();
  const narrow = typeof matchMedia === 'function' && matchMedia('(max-width: 760px)').matches;
  let mode = $state(narrow ? 'flip' : 'side');
  let cur = $state(0);
  let closeBtn = $state();
  const LETTERS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ';
  const WORDS = {
    resave: 'the same picture, saved again', downscaled: 'the same picture at another size',
    damaged_copy: 'the same picture, one copy damaged', edit: 'one is an edited version', burst: 'burst shots',
    similar: 'similar pictures', reencode: 'the same video, re-encoded',
  };
  const CONF = { high: 'clear', medium: 'probable', low: 'possible' };

  $effect(() => {
    group.id;
    cur = 0;
  });
  onMount(() => closeBtn?.focus());

  const members = $derived(group.members);
  const m = $derived(members[Math.min(cur, members.length - 1)]);
  const letter = $derived(Object.fromEntries(members.map((x, i) => [x.content_id, LETTERS[i] || '?'])));
  const why = $derived(
    (group.relations || []).map((r) => ({
      pair: `${letter[r.a] || '?'} and ${letter[r.b] || '?'}`,
      text: WORDS[r.kind] || r.kind,
      conf: CONF[r.confidence] || '',
      signals: (r.signals || []).filter(Boolean),
    })),
  );

  function flip() {
    cur = (cur + 1) % members.length;
  }
  function key(e) {
    if (e.key === 'Escape') onclose();
    else if (e.key === 'ArrowLeft' && onprev) onprev();
    else if (e.key === 'ArrowRight' && onnext) onnext();
    else if (e.key === ' ' && mode === 'flip') {
      e.preventDefault();
      flip();
    } else if (/^[1-9]$/.test(e.key) && Number(e.key) <= members.length) {
      mode = 'flip';
      cur = Number(e.key) - 1;
    }
  }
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
  function src(x) {
    return x.preview ? previewUrl(x.hex, 'preview') : x.thumb ? previewUrl(x.hex, 'thumb') : null;
  }
  function facts(x) {
    const out = [];
    if (x.width) out.push(`${x.width} × ${x.height}`);
    out.push(bytes(x.size));
    if (x.jpeg_quality) out.push(`JPEG quality ${x.jpeg_quality}`);
    if (x.duration_s) out.push(seconds(x.duration_s));
    return out.join(' · ');
  }
  function taken(x) {
    if (!x.taken_at) return x.family === 'video' ? '' : 'No camera details';
    const t = new Date(x.taken_at).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'medium' });
    return x.camera ? `${x.camera}, ${t}` : t;
  }
</script>

<svelte:window onkeydown={key} />

<div class="sheet" role="dialog" aria-modal="true" aria-labelledby="pc-h" tabindex="-1"
  onclick={(e) => e.target === e.currentTarget && onclose()} onkeydown={() => {}} ontouchstart={touchstart} ontouchend={touchend}>
  <div class="card stack sheet-body">
    <div class="row between" style="align-items:flex-start">
      <h2 id="pc-h" class="wrap title" style="flex:1 1 260px">{group.explanation}</h2>
      <div class="row" style="gap:6px">
        {#if onprev || onnext}
          <button class="btn small" disabled={!onprev} onclick={() => onprev?.()} aria-label="Previous group" title="Previous (←)">‹</button>
          {#if position}<span class="tiny muted num">{position}</span>{/if}
          <button class="btn small" disabled={!onnext} onclick={() => onnext?.()} aria-label="Next group" title="Next (→)">›</button>
        {/if}
        <button class="btn small" bind:this={closeBtn} onclick={onclose}>Close</button>
      </div>
    </div>

    <div class="row between">
      <div class="chips" role="group" aria-label="How to show them">
        <button class="chip" aria-pressed={mode === 'side'} onclick={() => (mode = 'side')}>Side by side</button>
        <button class="chip" aria-pressed={mode === 'flip'} onclick={() => (mode = 'flip')}>One at a time</button>
      </div>
      {#if decisionHref}<a class="small" href={decisionHref}>See or change the decision</a>{/if}
    </div>

    {#if mode === 'side'}
      <div class="grid" style="--n:{Math.min(members.length, 4)}">
        {#each members as x, i (x.content_id)}
          <figure>
            <button class="imgbtn" onclick={() => { mode = 'flip'; cur = i; }} title="Show on its own">
              {#if src(x)}
                <img src={src(x)} alt="Version {LETTERS[i]}: {x.role_text}" class={x.health || ''} />
              {:else}
                <Thumb kind={x.family === 'video' ? 'video' : 'photo'} size={120} />
              {/if}
            </button>
            {@render caption(x, i)}
          </figure>
        {/each}
      </div>
    {:else}
      <div class="pick chips" role="group" aria-label="Version">
        {#each members as x, i (x.content_id)}
          <button class="chip" aria-pressed={cur === i} onclick={() => (cur = i)}>
            {LETTERS[i]} · {x.role_text}
          </button>
        {/each}
      </div>
      <figure class="one">
        <button class="imgbtn" onclick={flip} title="Next version (space)">
          {#if src(m)}
            <img src={src(m)} alt="Version {LETTERS[cur]}: {m.role_text}" class={m.health || ''} />
          {:else}
            <Thumb kind={m.family === 'video' ? 'video' : 'photo'} size={160} />
          {/if}
        </button>
        <p class="tiny muted">Tap the picture to flip to the next version. Differences jump out when you flip.</p>
        {@render caption(m, cur)}
      </figure>
    {/if}

    {#if why.length}
      <details>
        <summary class="small">Why these were matched</summary>
        <ul class="why small">
          {#each why as w}
            <li>
              <strong>{w.pair}</strong>: {w.text}{w.conf ? ` (${w.conf})` : ''}.
              {#if w.signals.length}<span class="muted">{w.signals.join('; ')}.</span>{/if}
            </li>
          {/each}
        </ul>
      </details>
    {/if}
  </div>
</div>

{#snippet caption(x, i)}
  <div class="stack" style="gap:3px">
    <span class="row" style="gap:6px">
      <span class="letter">{LETTERS[i]}</span>
      <strong class="small">{x.role_text}</strong>
      {#if (x.health === 'corrupt' && x.role !== 'damaged') || x.health === 'suspect'}<GradeBadge grade={x.health} />{/if}
    </span>
    <span class="tiny num">{facts(x)}</span>
    {#if taken(x)}<span class="tiny muted">{taken(x)}</span>{/if}
    {#each x.places.slice(0, 3) as p}
      <a class="tiny wrap" href="/browse?volume={p.volume_id}&dir={p.dir_id}"><strong>{p.label}</strong> · {p.path}</a>
    {/each}
    {#if x.copies > 3}<span class="tiny muted">and {plural(x.copies - 3, 'more place')}</span>{/if}
  </div>
{/snippet}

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
    max-width: 1100px;
    max-height: min(90vh, calc(100dvh - 100px));
    overflow: auto;
    margin-bottom: 64px;
  }
  .title {
    font-size: 18px;
  }
  .grid {
    display: grid;
    grid-template-columns: repeat(var(--n), minmax(0, 1fr));
    gap: 14px;
  }
  figure {
    margin: 0;
    display: flex;
    flex-direction: column;
    gap: 8px;
    min-width: 0;
  }
  .imgbtn {
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 0;
    border: none;
    background: var(--surface-2);
    border-radius: 10px;
    cursor: pointer;
    overflow: hidden;
  }
  .grid img {
    width: 100%;
    height: 260px;
    object-fit: contain;
  }
  .one img {
    width: 100%;
    max-height: 56vh;
    object-fit: contain;
  }
  img.corrupt {
    outline: 2px solid var(--bad);
  }
  img.suspect {
    outline: 2px solid var(--warn);
  }
  .letter {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 22px;
    height: 22px;
    border-radius: 6px;
    background: var(--surface-2);
    border: 1px solid var(--border-strong);
    font-size: 12px;
    font-weight: 700;
  }
  .pick {
    flex-wrap: nowrap;
    overflow-x: auto;
  }
  .pick .chip {
    flex: none;
  }
  .why {
    margin: 6px 0 0;
    padding-left: 18px;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  summary {
    cursor: pointer;
    font-weight: 600;
  }
  @media (max-width: 760px) {
    .grid {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .grid img {
      height: 150px;
    }
    .one img {
      max-height: 44vh;
    }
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
