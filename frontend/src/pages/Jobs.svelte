<script>
  import { api, live } from '../lib/state.svelte.js';
  import { datetime } from '../lib/format.js';
  import JobCard from '../lib/components/JobCard.svelte';

  let history = $state([]);
  let events = $state([]);
  let err = $state('');

  async function load() {
    try {
      history = (await api.get('/api/jobs?limit=100')).jobs.filter(
        (j) => !['running', 'queued', 'paused', 'waiting_for_drive'].includes(j.state),
      );
      events = (await api.get('/api/events?limit=60')).events;
      err = '';
    } catch (e) {
      err = e.message;
    }
  }
  $effect(() => {
    live.eventsRev;
    load();
  });
  const tone = { error: 'bad', warn: 'warn', info: 'neutral' };
</script>

<main class="page">
  <h1>Jobs</h1>
  {#if err}<p class="note bad">{err}</p>{/if}
  <section class="card stack" aria-labelledby="now-h">
    <h2 id="now-h">Now</h2>
    {#each live.jobs as j (j.id)}
      <JobCard job={j} />
    {:else}
      <p class="muted">Nothing running or waiting.</p>
    {/each}
  </section>

  <div class="cols">
    <section class="card stack grow" aria-labelledby="past-h">
      <h2 id="past-h">Finished</h2>
      {#each history as j (j.id)}
        <div class="small">
          <p>
            <span class="badge {j.state === 'done' ? 'good' : j.state === 'failed' ? 'bad' : 'neutral'}">{j.state_label}</span>
            <strong>{j.kind_label}</strong>{#if j.label} · <a href="/drives/{j.volume_id}">{j.label}</a>{/if}
          </p>
          <p class="muted">{datetime(j.finished_at || j.created_at)}{j.summary ? ` · ${j.summary}` : ''}</p>
          {#if j.error}<p class="note bad">{j.error}</p>{/if}
        </div>
      {:else}
        <p class="muted small">No finished jobs yet.</p>
      {/each}
    </section>
    <section class="card stack grow" aria-labelledby="log-h">
      <h2 id="log-h">Activity log</h2>
      <p class="tiny muted">Repeated messages are counted on one line instead of filling the log.</p>
      {#each events as e (e.id)}
        <p class="small">
          <span class="badge {tone[e.level] || 'neutral'}">{e.level}</span>
          <span class="muted">{datetime(e.last_ts)}</span> · {e.message}{e.count > 1 ? ` (×${e.count})` : ''}
        </p>
      {/each}
    </section>
  </div>
</main>

<style>
  .cols {
    display: flex;
    flex-wrap: wrap;
    gap: 18px;
    align-items: flex-start;
  }
  .grow {
    flex: 1 1 380px;
    min-width: 0;
  }
</style>
