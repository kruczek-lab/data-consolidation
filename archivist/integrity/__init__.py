"""File health: is each photo, video, song and document intact?

Every check returns a :class:`~archivist.integrity.grades.Result` with a grade
(healthy, suspect, corrupt or unchecked), plain-language reasons, metadata, and
small previews. Health belongs to the *content* (the bytes), so each distinct file is
checked once however many copies exist.
"""
