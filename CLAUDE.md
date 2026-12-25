# Notes for working on Burrow

- Python standard library only (3.9+), in the app and in the tests.
- Tests: `python3 -m unittest discover tests`. They use throwaway folders, no network and no ffprobe.
- A scan deletes the progress and genres of files that are gone, and that can't be undone. Anything
  that can't be read must go through `Scanner.unreadable()`, so the cleanup keeps it.
- Hiding a duplicate makes a file unplayable in the UI. When unsure whether two files are the same
  thing, show both.
- `items.title` is the name from disk; the online title lives in `items.meta`.
