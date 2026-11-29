import { api, toast } from './state.svelte.js';

// Start a scan. A drive with health warnings asks for confirmation first, with the reason.
export async function startScan(drive, kind = 'full') {
  try {
    await api.post(`/api/drives/${drive.id}/scan`, { kind });
  } catch (e) {
    if (e.status === 409 && e.data?.needs_confirmation) {
      if (!window.confirm(e.message)) return false;
      await api.post(`/api/drives/${drive.id}/scan`, { kind, confirm_unhealthy: true });
    } else {
      toast(e.message, 'bad');
      return false;
    }
  }
  toast(kind === 'inventory' ? `Listing everything on “${drive.label}”…` : `Scanning “${drive.label}”…`);
  return true;
}
