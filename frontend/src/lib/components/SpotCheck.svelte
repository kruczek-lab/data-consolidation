<script>
  // Spot-checks: a random automatic decision, one rule at a time. Say whether it's right; fix it if not.
  import { api, toast } from '../state.svelte.js';
  import { count } from '../format.js';
  import ReviewCard from './ReviewCard.svelte';
  import ExactCard from './ExactCard.svelte';

  let data = $state(null);
  let rule = $state(null);
  let busy = $state(false);
  let wrong = $state(false);
  let err = $state('');

  async function load() {
    try {
      data = await api.get('/api/review/spotcheck' + (rule ? `?rule=${encodeURIComponent(rule)}` : ''));
      wrong = false;
      err = '';
    } catch (e) {
      err = e.message;
    }
  }
  load();

  const item = $derived(data?.item);
  const title = $derived(item?.group?.title || item?.exact?.copies?.[0]?.name || '');

  async function answer(verdict) {
    busy = true;
    try {
      const r = await api.post('/api/review/spotcheck', { rule: item.rule, target: item.target, id: item.id, verdict, title });
      data = { ...data, stats: r.stats };
      if (verdict === 'wrong') wrong = true;
      else await load();
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
    }
  }
  async function toggle(s) {
    try {
      const r = await api.post('/api/review/spotcheck', { rule: s.key, on: !s.on });
      data = { ...data, stats: r.stats };
      if (rule === s.key && s.on) rule = null;
    } catch (e) {
      toast(e.message, 'bad');
    }
  }
  async function fixGroup(action, keep) {
    busy = true;
    try {
      const r = await api.post(`/api/review/groups/${item.group.id}`, { action, keep });
      toast(`Changed: ${r.choice.summary}`);
      await load();
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
    }
  }
  async function fixExact(keep) {
    busy = true;
    try {
      const r = await api.post(`/api/review/exact/${item.exact.content.content_id}`, { keep });
      toast(`Changed: ${r.choice.summary}`);
      await load();
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      busy = false;
    }
  }
  function pick(key) {
    rule = rule === key ? null : key;
    load();
  }
</script>

<div class="stack">
  <p class="small muted">
    A random decision the rules made by themselves, a different rule each time. Say whether it's right. If one rule keeps
    getting it right, switch its checks off; if it gets something wrong, fix it here and change the rule in
    <a href="/settings#rules">Settings</a>.
  </p>
  {#if err}<p class="note bad">{err}</p>{/if}

  {#if data && !item}
    <p class="card muted">Nothing to check{rule ? ' for this rule' : ''}: no automatic decisions{rule ? ' of this kind' : ''} yet, or their checks are off.</p>
  {:else if item}
    <div class="row between small">
      <span><span class="label">Checking</span> {item.label}</span>
      <span class="tiny muted num">{count(item.progress.checked)} of {count(item.progress.decisions)} checked</span>
    </div>
    {#if item.group}
      <ReviewCard group={item.group} {busy} onchoose={fixGroup} heading="h3" />
    {:else if item.exact}
      <ExactCard exact={item.exact} {busy} onchoose={wrong ? fixExact : null} />
    {/if}
    {#if wrong}
      <div class="note warn row between">
        <span>Noted. {item.group ? 'Change it above with the switches and save,' : 'Choose the right copy above,'} or go on to the next one.</span>
        <button class="btn small" onclick={load}>Next</button>
      </div>
    {:else}
      <div class="row">
        <span class="small"><strong>Is this right?</strong></span>
        <button class="btn primary" disabled={busy} onclick={() => answer('correct')}>Looks right</button>
        <button class="btn danger" disabled={busy} onclick={() => answer('wrong')}>Not right</button>
        <button class="btn quiet" disabled={busy} onclick={() => answer('unsure')}>Not sure</button>
      </div>
    {/if}
  {/if}

  {#if data?.stats?.length}
    <section class="card stack" aria-labelledby="sc-h">
      <h3 id="sc-h">Rules checked so far</h3>
      <div class="table-box">
        <table>
          <thead><tr><th>Rule</th><th class="num">Decisions</th><th class="num">Checked</th><th>Result</th><th>Checks</th></tr></thead>
          <tbody>
            {#each data.stats as s (s.key)}
              <tr class:sel={rule === s.key}>
                <td><button class="linklike" onclick={() => pick(s.key)} disabled={!s.on || !s.decisions} title="Check only this rule">{s.label}</button></td>
                <td class="num">{count(s.decisions)}</td>
                <td class="num">{count(s.checked)}</td>
                <td class="small nowrap">
                  {#if s.checked}
                    <span class="good-text">{s.correct} right</span>{#if s.wrong} · <span class="bad-text">{s.wrong} wrong</span>{/if}{#if s.unsure} · {s.unsure} unsure{/if}
                  {:else}<span class="muted">–</span>{/if}
                </td>
                <td><label class="sw-label"><input type="checkbox" checked={s.on} onchange={() => toggle(s)} /> {s.on ? 'On' : 'Off'}</label></td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
      {#if rule}<button class="btn small quiet" onclick={() => pick(rule)}>Check all rules again</button>{/if}
    </section>
  {/if}
</div>

<style>
  .linklike {
    background: none;
    border: none;
    padding: 0;
    font: inherit;
    color: var(--accent);
    cursor: pointer;
    text-align: left;
  }
  .linklike:disabled {
    color: var(--muted);
    cursor: default;
  }
  tr.sel td {
    background: var(--accent-bg);
  }
  .good-text {
    color: var(--good);
    font-weight: 600;
  }
  .bad-text {
    color: var(--bad);
    font-weight: 600;
  }
  .sw-label {
    display: inline-flex;
    gap: 6px;
    align-items: center;
    cursor: pointer;
    min-height: 32px;
  }
</style>
