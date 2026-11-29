<script>
  import { HEALTH } from '../format.js';
  let { health } = $props();
  const h = $derived(HEALTH[health?.verdict] || HEALTH.unknown);
</script>

<span class="badge {h.tone}"><span aria-hidden="true">{h.icon}</span> {health?.summary || h.word}</span>
