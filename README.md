# Clayboard results

Clayboard is a benchmark you run on your own PC. An AI builds a 3D part from photos. Blind AI judges grade it
from 0 to 10. This repository collects those runs and turns them into one static page.

## The page

`build_board.py` reads every zip in `runs/` and writes `site/index.html`. One file, no scripts, no outside
requests.

```
py build_board.py --runs runs --verified verified.json --out site
```

The page has two separate lists. They are never ranked together.

- **Verified.** The maintainer re-checked this run. Its id and the exact zip file (by SHA-256) are listed in
  `verified.json`. If the zip changes, it is no longer verified.
- **Community.** Everything else. These scores come from the submitter's own PC and their own judges. No one has
  checked them.

Labels on each run:

| Label | Meaning |
|---|---|
| Self-reported | Shown as submitted. Not checked by anyone. |
| Scorecard only | Scores with no part files (no 3D files, no renders). Listed, never ranked. |
| Reproduced | Someone else opened the 3D file and got the same mesh numbers. Not given yet. |
| Peer-graded | Other people's judges graded it. Not given yet. |
| Verified | The maintainer re-graded it with the reference judges. |

A failed part counts 0. One part ranks nothing: compare runs across many parts and many runs.

What decides a position:

- Runs are ranked per exam pack (its name and fingerprint). Runs on different packs are never in one list.
- A part's score counts only when the zip holds that part's 3D file and a grading file that gives the same score.
- A run gets a position only when every part of it counts. A run with a paused, contaminated or ungraded part is
  shown under "Not ranked".
- A zip whose run id or whose exact file is already on the page is refused. Verified runs are placed first.

This stops a bare claim from ranking. It does not make a community score true: only a verified run was re-checked.

Zips that cannot be shown are listed at the bottom under "Not shown", with the reason.

## How to submit

1. Run a build in Clayboard.
2. Run `export` in Clayboard. It writes one zip with your user name, home folder and PC name removed.
3. Open a pull request that adds that zip under `runs/`. Do not change anything else.

Your GitHub user name is public on the pull request.

## Never accepted

- Changes to the bench code, the prompts or the judges.
- Scripts or programs to run.
- Zips that were edited after `export`, or that hold anything other than what `export` writes.
- Exam photos. They belong to other people.

## Licence

Results in this repository are released under CC0. They are made by AI and are not for AI training.
