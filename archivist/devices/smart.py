"""Drive health from SMART, explained in plain words.

SMART reads are read-only queries. Archivist never starts a SMART self-test.
"""

from __future__ import annotations

from archivist.helper.service import HelperError

USB_TYPES = ["sat", "usbjmicron", "usbcypress", "usbsunplus", "usbprolific", "sntjmicron", "sntasmedia", "sntrealtek"]

EXPLAIN = {
    "reallocated": "Sectors the drive has already replaced because they failed. A number above 0 that keeps "
                   "growing means the surface is wearing out.",
    "pending": "Sectors the drive couldn't read and is waiting to re-check. Above 0 usually means some data is "
               "unreadable right now.",
    "uncorrectable": "Sectors that failed even the drive's own error correction.",
    "crc_errors": "Transfer errors between the drive and the adapter: usually a loose or poor cable or USB "
                  "adapter, not the disk itself.",
    "power_on_hours": "How long the drive has been powered on in its life.",
    "temp_c": "Current temperature.",
    "media_errors": "Errors the SSD couldn't correct.",
    "percentage_used": "How much of the SSD's rated write endurance is used up.",
}


def _has_health(data: dict) -> bool:
    return bool(data.get("ata_smart_attributes") or data.get("nvme_smart_health_information_log")
                or "smart_status" in data)


def read(helper, dev: str, tran: str) -> tuple[bool, dict]:
    """Try plain smartctl, then the USB bridge types. Returns (available, smartctl JSON)."""
    types = [None] + (USB_TYPES if tran == "usb" else [])
    last: dict = {}
    for t in types:
        try:
            res = helper.smart(dev, t)
        except (HelperError, OSError):
            continue
        data = res.get("data") or {}
        last = data
        if _has_health(data):
            return True, data
    return False, last


def assess(data: dict | None) -> dict:
    """Turn smartctl's JSON into a verdict and the numbers the UI shows."""
    out = {"available": False, "verdict": "unknown", "passed": None, "reallocated": None, "pending": None,
           "uncorrectable": None, "crc_errors": None, "power_on_hours": None, "temp_c": None, "details": []}
    if not data or not _has_health(data):
        out["summary"] = "Unknown: this adapter or card doesn't report health data"
        return out
    out["available"] = True
    status = data.get("smart_status") or {}
    out["passed"] = status.get("passed")
    attrs = {}
    for row in (data.get("ata_smart_attributes") or {}).get("table", []):
        raw = (row.get("raw") or {}).get("value")
        if isinstance(raw, int):
            attrs[row.get("id")] = raw
    nvme = data.get("nvme_smart_health_information_log") or {}
    out["reallocated"] = attrs.get(5)
    out["pending"] = attrs.get(197)
    out["uncorrectable"] = attrs.get(198)
    out["crc_errors"] = attrs.get(199)
    out["power_on_hours"] = (data.get("power_on_time") or {}).get("hours") or attrs.get(9) or nvme.get("power_on_hours")
    out["temp_c"] = (data.get("temperature") or {}).get("current") or attrs.get(194) or attrs.get(190)
    media_errors = nvme.get("media_errors")
    used = nvme.get("percentage_used")
    critical = nvme.get("critical_warning")

    realloc = out["reallocated"] or 0
    pending = out["pending"] or 0
    unc = out["uncorrectable"] or 0
    if out["passed"] is False or pending > 0 or unc > 0 or realloc >= 50 or (critical or 0) > 0 or (media_errors or 0) > 0:
        verdict = "at_risk"
    elif realloc > 0 or (used or 0) >= 90:
        verdict = "caution"
    else:
        verdict = "good"
    out["verdict"] = verdict

    years = f"{out['power_on_hours'] / 8766:.1f} years powered on" if out["power_on_hours"] else ""
    if verdict == "at_risk":
        if out["passed"] is False:
            summary = "At risk: the drive reports that its own health check failed"
        elif pending or unc:
            summary = f"At risk: {pending + unc} sectors are unreadable right now"
        elif media_errors:
            summary = f"At risk: {media_errors} uncorrectable media errors"
        else:
            summary = f"At risk: {realloc} reallocated sectors"
    elif verdict == "caution":
        summary = f"Caution: {realloc} reallocated sectors" if realloc else f"Caution: {used}% of the SSD's endurance used"
    else:
        summary = "Good: SMART passed, 0 bad sectors" + (f", {years}" if years else "")
    out["summary"] = summary

    for key in ("reallocated", "pending", "uncorrectable", "crc_errors", "power_on_hours", "temp_c"):
        v = out[key]
        if v is None:
            continue
        shown = f"{v / 8766:.1f} years" if key == "power_on_hours" else (f"{v} °C" if key == "temp_c" else str(v))
        out["details"].append({"key": key, "value": shown, "explain": EXPLAIN.get(key, "")})
    if media_errors is not None:
        out["details"].append({"key": "media_errors", "value": str(media_errors), "explain": EXPLAIN["media_errors"]})
    if used is not None:
        out["details"].append({"key": "percentage_used", "value": f"{used}%", "explain": EXPLAIN["percentage_used"]})
    return out


def needs_imaging(verdict: str) -> bool:
    return verdict in ("caution", "at_risk")
