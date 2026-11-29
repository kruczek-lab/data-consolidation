"""The small root helper: the only privileged part of Archivist.

It mounts source volumes read-only, unmounts them, reads SMART data and the first
sectors of a device (to spot encryption), and manages the destination allowlist.
It accepts a fixed set of commands over a Unix socket and nothing else.
"""
