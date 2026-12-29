"""Which files in Songs/ belong to one entry of the song list."""

import os

SONGS_DIR = "Songs"
SHEET_TYPES = (".musicxml", ".xml", ".mxl", ".abc")
GROUP_SUFFIX = "_main.mid"


def song_stem(name):
    """The part of a file name that a rename replaces."""
    if name.endswith(GROUP_SUFFIX):
        return name[:-len(GROUP_SUFFIX)]
    return os.path.splitext(name)[0]


def song_files(name, folder=SONGS_DIR):
    """Existing files that belong to the song list entry `name`.

    A recording with separate color tracks is listed as <song>_main.mid and
    keeps the other tracks in <song>_#<color>.mid. Names are matched exactly, so
    deleting "love" leaves "glove" and "lovely_day" alone.
    """
    # sheet music and the download zip are named after the listed file
    base = os.path.splitext(name)[0]
    wanted = {name} | {base + ext for ext in SHEET_TYPES}
    grouped = name.endswith(GROUP_SUFFIX)
    track_prefix = song_stem(name) + "_#"
    if grouped:
        wanted.add(base + ".zip")

    return sorted(
        f for f in os.listdir(folder)
        if f in wanted or (grouped and f.startswith(track_prefix) and f.endswith(".mid"))
    )


def rename_plan(name, new_name, folder=SONGS_DIR):
    """(old, new) file name pairs for renaming the entry `name` to `new_name`."""
    old_stem = song_stem(name)
    # only a grouped song adds _main back on; a single file takes the name as typed
    new_stem = song_stem(new_name) if name.endswith(GROUP_SUFFIX) else os.path.splitext(new_name)[0]
    return [(f, new_stem + f[len(old_stem):]) for f in song_files(name, folder)]
