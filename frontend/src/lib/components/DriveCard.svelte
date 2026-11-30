<script>
  import HealthBadge from './HealthBadge.svelte';
  import JobCard from './JobCard.svelte';
  import { live } from '../state.svelte.js';
  import { bytes, count, fsName } from '../format.js';

  let { drive, onscan = null } = $props();
  const job = $derived(live.jobs.find((j) => j.volume_id === drive.id && j.state === 'running') || drive.job);
  const risky = $derived(drive.health.verdict === 'caution' || drive.health.verdict === 'at_risk');
</script>

<article class="card stack" class:attention={drive.attention.length > 0}>
  <div class="row between" style="align-items:flex-start">
    <h3 class="wrap"><a href="/drives/{drive.id}" class="plain">{drive.label}</a></h3>
    <span class="badge {drive.connected ? 'info' : 'neutral'}">{drive.connected ? 'Connected' : 'Not connected'}</span>
  </div>
  <div class="small muted">
    <p>{[drive.disk.model, drive.link?.label].filter(Boolean).join(' · ') || 'Hardware not seen yet'}</p>
    <p>{fsName(drive.fs_type)} · {bytes(drive.size_bytes)}{#if drive.fs_label} · “{drive.fs_label}”{/if}</p>
  </div>
  {#if drive.connected && drive.link?.slow}
    <p class="note warn"><strong>Slow port.</strong> {drive.link.slow_reason}</p>
  {/if}
  <div><HealthBadge health={drive.health} /></div>
  {#if drive.profile_note}<p class="small muted">{drive.profile_note}</p>{/if}

  <div class="row between" style="border-top:1px solid var(--border);padding-top:10px;align-items:flex-end">
    <div class="small">
      <p>{drive.scan_label}</p>
      {#if drive.file_count !== null}<p class="muted">{count(drive.file_count)} files · {bytes(drive.total_bytes)}</p>{/if}
      {#if drive.checks?.corrupt || drive.checks?.suspect}
        <p><a href="/health?volume={drive.id}{drive.checks.corrupt ? '' : '&grade=suspect'}" class="checks">
          {#if drive.checks.corrupt}<span class="bad-text">{count(drive.checks.corrupt)} damaged</span>{/if}
          {#if drive.checks.suspect}<span>{drive.checks.corrupt ? '· ' : ''}{count(drive.checks.suspect)} worth a look</span>{/if}
        </a></p>
      {/if}
    </div>
    {#if drive.file_count !== null}
      <div style="text-align:right">
        <p class="tiny muted">Only on this drive{drive.unique_estimate ? ' (est.)' : ''}</p>
        <p class="only num" class:hot={drive.unique_bytes > 0}>{bytes(drive.unique_bytes)}</p>
      </div>
    {/if}
  </div>

  {#if job && ['running', 'paused', 'waiting_for_drive', 'queued'].includes(job.state)}
    <JobCard {job} showLabel={false} compact />
  {:else if drive.connected && onscan}
    <div class="row">
      {#if drive.scan_state !== 'scanned'}
        <button class="btn {risky ? '' : 'primary'}" onclick={() => onscan(drive)}>{risky ? 'Scan anyway…' : 'Scan this drive'}</button>
      {:else}
        <button class="btn" onclick={() => onscan(drive)}>Scan again</button>
      {/if}
      <a class="btn quiet" href="/drives/{drive.id}">Details</a>
    </div>
  {:else}
    <div><a class="btn quiet small" href="/drives/{drive.id}">Details</a></div>
  {/if}
</article>

<style>
  .plain {
    color: inherit;
    text-decoration: none;
  }
  .plain:hover {
    text-decoration: underline;
  }
  .only {
    font-size: 22px;
    font-weight: 650;
  }
  .only.hot {
    color: var(--warn);
  }
  .checks {
    color: var(--warn);
  }
  .bad-text {
    color: var(--bad);
    font-weight: 650;
  }
</style>
