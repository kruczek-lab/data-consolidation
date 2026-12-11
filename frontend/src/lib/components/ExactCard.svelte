<script>
  // Identical copies of one file: which one is archived, why, and a button to archive another instead.
  import { bytes, plural } from '../format.js';
  import Thumb from './Thumb.svelte';

  let { exact, busy = false, onchoose = null, heading = 'h3' } = $props();
  const c = $derived(exact.content);
  const OUT = {
    drop: ['Left out', 'warn', 'A better version of this file is archived instead.'],
    quarantine: ['Quarantine', 'bad', "It's damaged and no healthy copy exists, so it's archived in the quarantine folder."],
    keep_flagged: ['Kept, flagged', 'warn', "It's archived and listed in the report as worth a look."],
  };
  const name = $derived(exact.copies[0]?.name || 'File');
</script>

<article class="card stack" style="gap:12px">
  <div class="row" style="gap:12px;align-items:flex-start;flex-wrap:nowrap">
    <Thumb hex={c.hex} has={c.thumb} kind={c.family === 'video' ? 'video' : c.family === 'photo' ? 'photo' : 'other'} size={64} grade={c.health === 'corrupt' || c.health === 'suspect' ? c.health : null} />
    <div class="stack" style="gap:2px;min-width:0">
      <span class="label">Identical files</span>
      <svelte:element this={heading} class="wrap">{name}</svelte:element>
      <span class="tiny muted num">{bytes(c.size)} · {plural(exact.copies.length, 'copy', 'copies')}, the same bytes</span>
    </div>
  </div>
  {#if exact.outcome && OUT[exact.outcome.action]}
    <p class="note {OUT[exact.outcome.action][1]}"><strong>{OUT[exact.outcome.action][0]}.</strong> {exact.outcome.reason || OUT[exact.outcome.action][2]}</p>
  {/if}
  <p class="small">{exact.explanation?.text}</p>
  <ul class="copies">
    {#each exact.copies as p (p.file_id)}
      <li class:archived={p.archived}>
        <span class="wrap small"><strong>{p.label}</strong> · {p.path}</span>
        <span class="row" style="gap:8px">
          {#if p.archived}
            <span class="badge good">{p.main ? 'Archived' : 'Also archived'}</span>
          {:else}
            {@const o = exact.explanation?.others?.find((x) => x.file_id === p.file_id)}
            {#if o?.why && o.rule !== 'tiebreak'}<span class="tiny muted">Not chosen: {o.why}</span>{/if}
            {#if onchoose}
              <button class="btn small" disabled={busy} onclick={() => onchoose([p.file_id])}>Archive this one instead</button>
            {/if}
          {/if}
        </span>
      </li>
    {/each}
  </ul>
  {#if exact.choice}<p class="tiny muted">You chose this copy.</p>{/if}
</article>

<style>
  .copies {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .copies li {
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding: 6px 0 6px 12px;
    border-left: 3px solid var(--border);
  }
  .copies li.archived {
    border-left-color: var(--good);
  }
</style>
