# Chess Game Review

A free, local alternative to a paid "Game Review": paste a chess game (PGN) and get a Stockfish analysis with
move classifications (Brilliant, Great, Best, … Mistake, Miss, Blunder), accuracy scores, best-move suggestions
and a graphical review page with a wood board, animated moves, an eval bar and an evaluation graph.

## Easiest way: let Claude do it

Clone this repo, open it with Claude Code and say:

> Set up this repo.

Claude follows the instructions in [`CLAUDE.md`](CLAUDE.md) to install Stockfish and the Python dependency.
After that, copy a game's PGN (on chess.com: game → Share → PGN → copy), paste it into the chat, and Claude
runs the analysis, opens the review page and explains your key mistakes and what you should have played.

## Manual use

```bash
# 1. install Stockfish (e.g. sudo apt install stockfish / brew install stockfish)
# 2. Python dependency
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
# 3. analyze (add --black if you played Black)
.venv/bin/python analyze.py games/mygame.pgn --depth 18
```

Or skip copying the PGN and fetch your latest chess.com game(s) directly (public API, no login):

```bash
.venv/bin/python analyze.py --fetch your_username --depth 18 --count 3
```

This prints a move-by-move table and writes `games/mygame_review.html`. Open it in a browser and use
← → (or the buttons) to step through the game; F flips the board. `index.html` in the repo root lists all
your reviewed games, newest first, with links to each review.

## The local app: no pasting, movable pieces

```bash
.venv/bin/python server.py --user your_chess_com_username
```

Open http://localhost:8765/. The page lists all your reviewed games and checks chess.com for new ones,
reviewing the newest ones first at full speed. After that it slowly reviews up to 100 older games at the lowest
CPU priority (2 Stockfish threads), so you can still use your computer; a new game always jumps the queue.
On a review page you can drag pieces to try other moves and see the
evaluation and best line update live. If the [Claude Code](https://claude.com/claude-code) CLI is installed,
new reviews also get up to three short coach's notes.

## Credits

- Analysis by [Stockfish](https://stockfishchess.org/) (installed separately, GPLv3).
- PGN handling by [python-chess](https://github.com/niklasf/python-chess).
- "Staunty" pieces by sadsnake1, from [Lichess](https://github.com/lichess-org/lila), CC BY-NC-SA 4.0.
