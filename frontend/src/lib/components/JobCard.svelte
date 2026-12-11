<script>
  import Progress from './Progress.svelte';
  import { api, toast } from '../state.svelte.js';
  import { bytes, count, duration, rate } from '../format.js';

  let { job, showLabel = true, compact = false } = $props();
  const p = $derived(job.progress || {});
  let busy = $state(false);

  async function act(action) {
    busy = true;
    try {
      await api.post(`/api/jobs/${job.id}/${action}`);
      toast(action === 'pause' ? 'Pausing at the next safe point…' : action === 'resume' ? 'Resuming…' : 'Cancelling…');
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
    }
  }
</script>

<div class="job stack">
  <div class="row between">
    <p class="title">
      {job.kind_label}{#if showLabel && job.label}{' · '}<a href="/drives/{job.volume_id}">{job.label}</a>{/if}
    </p>
    <p class="pct num">{job.percent !== null && job.percent !== undefined ? `${Math.floor(job.percent)}%` : ''}</p>
  </div>
  {#if job.state === 'running' || job.state === 'paused' || job.state === 'waiting_for_drive'}
    <Progress value={job.percent ?? null} paused={job.state !== 'running'} />
  {/if}
  <div class="row small muted">
    {#if job.state !== 'running'}<span class="badge {job.state === 'failed' ? 'bad' : job.state === 'done' ? 'good' : 'neutral'}"
        >{job.state_label}</span
      >{/if}
    {#if p.phase && job.state === 'running'}<span>{p.phase}</span>{/if}
    {#if p.rate_bps && job.state === 'running'}<span class="num">{rate(p.rate_bps)}</span>{/if}
    {#if p.files_total}<span class="num">{count(p.files_done)} of {count(p.files_total)} files</span>
    {:else if p.files_seen !== undefined}<span class="num">{count(p.files_seen)} files · {bytes(p.bytes_seen)} found</span>{/if}
    {#if p.bytes_total}<span class="num">{bytes(p.bytes_done)} of {bytes(p.bytes_total)}</span>{/if}
    {#if p.eta_seconds && job.state === 'running'}<span>{duration(p.eta_seconds)} left</span>{/if}
    {#if p.errors}<span class="badge warn">{p.errors} read errors</span>{/if}
    {#if p.checks && (p.checks_done || p.found_corrupt || p.found_suspect)}
      <span class="num">checked {count(p.checks_done)}{p.checks_waiting ? ` (${count(p.checks_waiting)} waiting)` : ''}</span>
      {#if p.found_corrupt}<a class="badge bad" href="/health">{count(p.found_corrupt)} damaged</a>{/if}
      {#if p.found_suspect}<a class="badge warn" href="/health?grade=suspect">{count(p.found_suspect)} worth a look</a>{/if}
    {/if}
  </div>
  {#if !compact && p.current && job.state === 'running'}
    <p class="tiny muted wrap">Now: {p.current}</p>
  {/if}
  {#if job.explanation}<p class="note {job.pause_reason === 'io_errors' ? 'bad' : 'neutral'}">{job.explanation}</p>{/if}
  {#if job.summary && job.state === 'done'}<p class="small">{job.summary}</p>{/if}
  {#if job.error}<p class="note bad">{job.error}</p>{/if}
  {#if ['running', 'queued', 'paused', 'waiting_for_drive', 'failed'].includes(job.state)}
    <div class="row">
      {#if job.state === 'running' || job.state === 'queued'}
        <button class="btn small" disabled={busy || job.requested === 'pause'} onclick={() => act('pause')}>
          {job.requested === 'pause' ? 'Pausing…' : 'Pause'}
        </button>
      {/if}
      {#if job.state === 'paused' || job.state === 'failed' || job.state === 'waiting_for_drive'}
        <button class="btn small primary" disabled={busy} onclick={() => act('resume')}>
          {job.state === 'failed' ? 'Try again' : 'Resume'}
        </button>
      {/if}
      <button class="btn small quiet" disabled={busy} onclick={() => act('cancel')}>Cancel</button>
      {#if job.state === 'running' && p.limited_by}<span class="tiny muted">Limited by: {p.limited_by}</span>{/if}
    </div>
  {/if}
</div>

<style>
  .title {
    font-weight: 650;
  }
  .pct {
    font-size: 20px;
    font-weight: 650;
  }
</style>
