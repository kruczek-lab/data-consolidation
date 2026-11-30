<script>
  import { GRADE } from '../format.js';
  let { grade, title = '' } = $props();
  const g = $derived(GRADE[grade] || GRADE.pending);
</script>

{#if grade}
  <span class="badge {g.tone}" {title}><span aria-hidden="true">{g.icon}</span> {g.word}</span>
{/if}
