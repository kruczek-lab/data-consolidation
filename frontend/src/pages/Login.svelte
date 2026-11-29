<script>
  import { api, session, checkSession } from '../lib/state.svelte.js';

  let password = $state('');
  let err = $state('');
  let busy = $state(false);

  async function submit(e) {
    e.preventDefault();
    busy = true;
    err = '';
    try {
      await api.post('/api/auth/login', { password });
      await checkSession();
    } catch (ex) {
      err = ex.message;
    } finally {
      busy = false;
    }
  }
</script>

<main class="wrapper">
  <div class="card stack box">
    <div class="row" style="gap:10px">
      <svg width="30" height="30" viewBox="0 0 28 28" aria-hidden="true" style="color:var(--accent)"
        ><rect x="3" y="4" width="22" height="7" rx="2" fill="none" stroke="currentColor" stroke-width="2" /><rect
          x="3" y="13" width="22" height="7" rx="2" fill="none" stroke="currentColor" stroke-width="2"
        /><path d="M8 24h12" stroke="currentColor" stroke-width="2" stroke-linecap="round" /></svg
      >
      <h1>Archivist</h1>
    </div>
    {#if !session.passwordSet}
      <p>No password has been set yet. On the server, run:</p>
      <p><code>sudo archivist set-password</code></p>
      <p class="small muted">Then reload this page.</p>
    {:else}
      <form class="stack" onsubmit={submit}>
        <label class="stack" style="gap:6px">
          <span>Password</span>
          <!-- svelte-ignore a11y_autofocus -->
          <input type="password" bind:value={password} autocomplete="current-password" autofocus required />
        </label>
        <button class="btn primary" disabled={busy || !password}>{busy ? 'Checking…' : 'Log in'}</button>
        {#if err}<p class="note bad" role="alert">{err}</p>{/if}
      </form>
      <p class="tiny muted">Only devices on your home network can reach this page.</p>
    {/if}
  </div>
</main>

<style>
  .wrapper {
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 16px;
  }
  .box {
    width: 100%;
    max-width: 400px;
    gap: 18px;
  }
</style>
