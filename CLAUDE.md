# Chess game review: instructions for Claude

This repo turns a pasted chess game (PGN) into a Stockfish analysis: a text breakdown in chat plus a
graphical review page (wood board, move animations, move classifications, eval graph, best-move arrows).

## One-time setup (do this when the user first installs the repo)

1. **Install Stockfish** (the chess engine; not included in this repo):
   - Debian/Ubuntu: `sudo apt install stockfish` (binary lands in `/usr/games/stockfish`).
     sudo needs the user's password: run it in a terminal the user can type into, don't try to bypass it.
   - Fedora: `sudo dnf install stockfish` · Arch: `sudo pacman -S stockfish`
   - macOS: `brew install stockfish`
   - Windows: download from https://stockfishchess.org/download/ (or try `winget search stockfish`).
     If it is not on PATH afterwards, set the `STOCKFISH` environment variable or pass `--engine <path>`.
2. **Python environment** (Python 3.9+):
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt        # Windows: .venv\Scripts\pip install -r requirements.txt
   ```
3. **Smoke test:** `.venv/bin/python analyze.py games/sample.pgn --depth 14`
   It should print a move table (16. Qb8+ marked "Brilliant") and write `games/sample_review.html`.

## Reviewing the latest chess.com game (no pasting needed)

When the user asks to review their latest game(s) and you know their chess.com username:
```bash
.venv/bin/python analyze.py --fetch <username> --depth 18 [--count 3]
```
This downloads their most recent standard games from the public chess.com API (no login), skips games already
in `games/` (matched by chess.com game id: the old number or the newer UUID in the PGN's Link, both are checked),
saves each as `games/<date>-vs-<opponent>.pgn`, works out `--black` from the username and runs the analysis,
newest game first. `--count N` checks the last N games (default 1); `--skip N` leaves out the newest N;
`--background` runs at the lowest CPU priority with 2 Stockfish threads. It prints
"No new games to review." when there is nothing new. Then open the page and explain as in steps 4-5 below.

## The index page

Every analysis (and `--rerender`) also rewrites `index.html` in the repo root (git-ignored): all reviewed games,
newest first, with result, the user's accuracy and Brilliant/Blunder counts. Each review page has an
"← All games" link back to it. With the folder served on port 8765 it is simply `http://localhost:8765/`,
one bookmark for every game. `--index` rebuilds it alone.

## The local app (works without Claude Code)

`server.py` serves this folder on `http://localhost:8765/` and adds a small JSON API (legal moves, playing a
move, Stockfish eval of any position, background chess.com check). Run it with
`.venv/bin/python server.py --user <chess.com username>` (or set it up as a login service, e.g. a systemd
user unit, so it is always on). With it running:
- Opening the index page checks chess.com for new games (the newest 5, `--count N` to change; at most every
  2 minutes; the "Check for new games" button forces it) and reviews them at full speed, newest first, with
  `analyze.py --fetch ... --comment`. The page reloads when they're done.
- Older games are reviewed slowly in the background, for statistics later: up to `--backfill 100` games past the
  newest 5, at the lowest CPU priority with 2 Stockfish threads (`--backfill-threads`), no coach's notes. It starts
  a minute after the server and again every 6 hours (`--backfill-interval`); a new-game check stops it first and it
  resumes afterwards (an interrupted game is redone from its saved PGN). The index page shows its progress.
- On a review page you can click or drag pieces (either side) to try other moves. The eval bar,
  best-move arrow and engine line update live; ← takes a move back, Esc returns to the game.
- **Practice my mistakes** (P, like Lichess's "Learn from your mistakes"): steps through the user's own
  Mistakes/Misses/Blunders; they play a move, the server checks it (best or within 5 win-% points counts).
- **Show threat** (T): red dashed arrow for what the opponent would play if it were their move again.
- The page also shows the opening name (from chess.com's ECOUrl) and time spent per move (from `[%clk]`);
  `--rerender` fills both in for older reviews from their saved PGN.
  Opened as a plain file (no server), the pages still work but pieces can't be moved.

## Coach's notes on the page (`--comment`)

`--comment` (on an analysis, `--fetch` or `--rerender`) asks the Claude CLI (`claude -p`, Sonnet, no tools,
structured JSON output) for 0-3 short beginner-friendly comments on the key moves, based only on the
engine table. They're stored as `commentary` in the JSON and shown under the board. If the CLI is missing
or fails, the page just has no notes. With `--rerender`, it only adds notes when the JSON has none yet.

## Reviewing a pasted game (every time the user pastes a PGN)

1. Save the PGN exactly as pasted to `games/<short-name>.pgn` (e.g. `games/2026-11-21-vs-opponent.pgn`).
2. Ask yourself which side the user played (match their username to the `[White]`/`[Black]` headers, or ask
   once and remember it). Add `--black` if they were Black so the board is shown from their side.
3. Run (takes ~1-3 minutes; run it in the background if your tool times out sooner):
   ```bash
   .venv/bin/python analyze.py games/<name>.pgn --depth 18 [--black]
   ```
   It first writes a **quick look** (depth 10, about a second) and prints `Quick review ready: <page>`; open
   that page straight away (run the command in the background). The full review then overwrites it, and an open
   page switches over by itself, staying on the same move. `--no-quick` skips the quick look (`--background`
   never does one). In both passes the first 3 moves each are analysed at depth 12 at most.
   Output: a text table in the terminal, `games/<name>_review.html` (the graphical review) and
   `games/<name>_review.json` (saved analysis data).
4. Open the review page for the user (built-in browser/preview if available, otherwise `xdg-open` / `open` /
   `start` on the HTML file). If a browser refuses `file://` URLs, serve the folder:
   `python3 -m http.server 8765 --bind 127.0.0.1` and open `http://localhost:8765/games/<name>_review.html`.
5. Explain the game in chat like a coach, using the table:
   - Focus on the 3-5 **turning points** (Blunder, Mistake, Miss, big swings in eval), not every move.
   - For each: what was played, what the best move was and *why* (the tactic or idea, e.g. fork, pin, hanging
     piece, perpetual check), using the engine line from the table.
   - Point out recurring patterns and give one or two concrete lessons.
   - Mention Brilliant/Great moves if there are any.
   - Ignore inflated accuracy when the game ended with a long, already-decided endgame.

## How moves are classified

"Loss" = drop in the mover's win chance (percentage points, Lichess win% formula).
Best (engine's move, or ≤0.5) · Excellent ≤2 · Good ≤5 · Inaccuracy ≤10 · Mistake ≤20 · Blunder >20.
**Miss** = the opponent just made a mistake/blunder and this move failed to punish it (loss ≥10).
**Great** = best move, and every alternative was ≥20 points worse (excluding simple recaptures).
**Brilliant** = a Best or Excellent move (loss ≤2) that sacrifices material and keeps a good position. A sacrifice
either puts new material en prise or leaves an already attacked piece hanging instead of saving it (e.g. ignoring
...h6 against a bishop on g5).
These are approximations; chess.com does not publish its exact rules.

**Explain button:** for Inaccuracy/Mistake/Miss/Blunder, `analyze.py` writes plain-language reasons
(`explain` in the JSON, from rule-based checks: allowed mate, hanging piece, fork, material lost over the
engine line, lost castling rights, king-side pawn pushes; plus why the best move is better). The page shows
them behind an "Explain" button with a red arrow for the opponent's best reply. `--rerender` fills in
explanations for older JSON files (a short Stockfish run on the bad moves only).

## Files

- `analyze.py`: runs Stockfish, classifies moves, prints the table, writes the review page.
  `--rerender games/x_review.json` rebuilds a page from saved data without re-running the engine
  (use this after changing `review_template.html`).
- `review_template.html`: the review page; game data and piece images are injected by `analyze.py`.
- `server.py`: the local app (file server + move/eval/fetch API), see above.
- `pieces/staunty/`: piece artwork (CC BY-NC-SA 4.0, see the LICENSE.md there).
- `games/`: the user's games and generated reviews (git-ignored except the sample).
