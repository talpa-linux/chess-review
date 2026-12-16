#!/usr/bin/env python3
"""Local chess review app: serves the review pages and adds a small API for them.

    .venv/bin/python server.py --user <chess.com username> [--port 8765]

Open http://localhost:8765/ : the list of reviewed games. Opening it checks chess.com for new games and
analyses them in the background (Stockfish + optional Claude CLI commentary), newest first. When that is done,
older games (up to --backfill of them) are reviewed slowly at the lowest CPU priority, for statistics later;
a check for new games stops that background work first and it resumes afterwards. On a review page you can move
the pieces to try other moves; this server checks the moves and evaluates the positions with Stockfish.

API (all JSON):
  GET  /api/legal?fen=...          legal moves in the position (UCI)
  GET  /api/move?fen=...&uci=...   play a move: new FEN, SAN, check (pawns promote to a queen)
  GET  /api/eval?fen=...           Stockfish evaluation: eval text, White win %, best move and line
  POST /api/check[?force=1]        look for new chess.com games and review them (background job)
  GET  /api/status                 state of that job
"""
import argparse, http.server, json, os, re, shutil, signal, subprocess, sys, threading, time, urllib.parse
import chess, chess.engine

import analyze

HERE = os.path.dirname(os.path.abspath(__file__))


class App:
    def __init__(self, args):
        self.args = args
        self.engine_lock = threading.Lock()
        self.engine = None
        self.cache = {}
        self.job_lock = threading.Lock()
        self.job = {"running": False, "message": "", "new": 0, "ready": 0, "finished": 0, "last_check": 0, "error": ""}
        # Background reviews of older games: one low-priority analyze.py process at a time.
        self.bg_lock = threading.Lock()
        self.bg_proc = None
        self.bg = {"running": False, "message": "", "done": 0, "last_run": 0}

    # --- engine -------------------------------------------------------------------------------------------
    def evaluate(self, fen):
        board = chess.Board(fen)
        if board.is_game_over():
            res = board.result()
            reason = ("Checkmate" if board.is_checkmate() else "Stalemate" if board.is_stalemate() else "Draw")
            return {"eval": {"1-0": "1-0", "0-1": "0-1"}.get(res, "½-½"), "over": reason,
                    "wp": {"1-0": 100, "0-1": 0}.get(res, 50), "best_uci": "", "best_san": "", "line": ""}
        if fen in self.cache:
            return self.cache[fen]
        with self.engine_lock:
            if self.engine is None:
                self.engine = chess.engine.SimpleEngine.popen_uci(analyze.engine_path(self.args))
                self.engine.configure({"Threads": max(1, (os.cpu_count() or 2) // 2), "Hash": 256})
            try:
                info = self.engine.analyse(board, chess.engine.Limit(depth=self.args.eval_depth, time=3))
            except chess.engine.EngineError:
                self.engine = None
                raise
        pv = info.get("pv") or []
        out = {"eval": analyze.fmt_score(info["score"]), "wp": round(analyze.win_pct(info["score"], chess.WHITE), 1),
               "best_uci": pv[0].uci() if pv else "", "best_san": board.san(pv[0]) if pv else "",
               "line": board.variation_san(pv[:8]) if pv else "", "over": ""}
        if len(self.cache) > 5000:
            self.cache.clear()
        self.cache[fen] = out
        return out

    # --- background chess.com check --------------------------------------------------------------------------
    def start_check(self, force):
        with self.job_lock:
            if not self.args.user:
                return {"started": False, "reason": "no chess.com username configured (server.py --user NAME)"}
            if self.job["running"]:
                return {"started": False, "reason": "already running"}
            if not force and time.time() - self.job["last_check"] < self.args.min_interval:
                return {"started": False, "reason": "checked recently"}
            self.job.update(running=True, message="Checking chess.com for new games…", new=0, ready=0, finished=0,
                            error="", last_check=time.time())
        self.stop_backfill()  # the newest games get the whole CPU
        threading.Thread(target=self._run_check, daemon=True).start()
        return {"started": True}

    def _run_check(self):
        cmd = [sys.executable, os.path.join(HERE, "analyze.py"), "--fetch", self.args.user,
               "--count", str(self.args.count), "--depth", str(self.args.depth), "--progress"]
        if self.args.engine:
            cmd += ["--engine", self.args.engine]
        if not self.args.no_comment:
            cmd.append("--comment")
        try:
            p = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 env=dict(os.environ, PYTHONUNBUFFERED="1"))
            opponents = []   # games are listed first ("Queued: vs X"), then analysed one by one, newest first

            def label():
                i, n = self.job["finished"], len(opponents)
                who = f"your game vs {opponents[i]}" if i < n else "the next game"
                return who + (f" ({i + 1} of {n})" if n > 1 else "")

            for line in p.stdout:
                line = line.strip()
                if line.startswith("Queued: vs "):
                    self.job["new"] += 1
                    opponents.append(line.split()[2])
                    self.job["message"] = f"Found {len(opponents)} new game{'s' if len(opponents) > 1 else ''}…"
                elif line.startswith("Quick review ready"):
                    self.job["ready"] += 1
                    self.job["message"] = "Quick look ready, you can open the game. Full review starting…"
                elif line.startswith("PROGRESS "):
                    done, total = map(int, line.split()[1].split("/"))
                    self.job["message"] = (f"Full review of {label()}: {round(100 * done / total)}% "
                                           f"(the quick look is already open-able)")
                elif line.startswith("Writing coach"):
                    self.job["message"] = f"Writing coach's notes for {label()}…"
                elif line.startswith("Review page:"):
                    self.job["finished"] += 1
            p.wait()
            if p.returncode:
                self.job["error"] = "The game check failed; see the server log."
            n = self.job["finished"]
            self.job["message"] = (f"Reviewed {n} new game{'s' if n != 1 else ''}." if n else "No new games.")
        except Exception as e:  # keep the server alive whatever happens
            self.job.update(error=str(e), message="")
        finally:
            self.job["running"] = False
            self.job["last_check"] = time.time()
            self.start_backfill()

    # --- background reviews of older games -------------------------------------------------------------------
    def start_backfill(self, force=True):
        """Start reviewing older games at low priority, unless that is off, already running, or a new-game
        check is busy. force=False (the timer) only starts it once --backfill-interval has passed."""
        with self.bg_lock:
            if (not self.args.user or self.args.backfill <= 0 or self.bg_proc or self.job["running"]
                    or (not force and time.time() - self.bg["last_run"] < self.args.backfill_interval)):
                return
            cmd = [sys.executable, os.path.join(HERE, "analyze.py"), "--fetch", self.args.user,
                   "--skip", str(self.args.count), "--count", str(self.args.backfill), "--depth", str(self.args.depth),
                   "--background", "--threads", str(self.args.backfill_threads), "--progress"]
            if self.args.engine:
                cmd += ["--engine", self.args.engine]
            # Own process group, so stopping it also stops its Stockfish.
            self.bg_proc = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                            text=True, start_new_session=True,
                                            env=dict(os.environ, PYTHONUNBUFFERED="1"))
            self.bg.update(running=True, message="Looking for older games to review in the background…", done=0)
        threading.Thread(target=self._watch_backfill, args=(self.bg_proc,), daemon=True).start()

    def _watch_backfill(self, p):
        queued, opp = 0, "?"
        try:
            for line in p.stdout:
                line = line.strip()
                if line.startswith("Queued: vs "):
                    queued += 1
                elif line.startswith("Saved "):
                    m = re.search(r"-vs-(.+?)(?:-\d+)?\.pgn", line)
                    opp = m.group(1) if m else "?"
                elif line.startswith("PROGRESS "):
                    done, total = map(int, line.split()[1].split("/"))
                    self.bg["message"] = (f"Background: older game vs {opp} ({self.bg['done'] + 1} of {queued}), "
                                          f"{round(100 * done / total)}%")
                elif line.startswith("Review page:"):
                    self.bg["done"] += 1
        finally:
            code = p.wait()
            with self.bg_lock:
                if self.bg_proc is p:
                    self.bg_proc = None
                stopped = code < 0   # killed by stop_backfill (SIGTERM) or the system
                self.bg["running"] = False
                if stopped:
                    self.bg["message"] = ""   # resumes after the new-game check
                else:
                    self.bg["last_run"] = time.time()
                    n = self.bg["done"]
                    self.bg["message"] = (f"Background: reviewed {n} older game{'s' if n != 1 else ''}." if n else "")
                    if code:
                        print(f"Background review exited with code {code}", file=sys.stderr)

    def stop_backfill(self):
        with self.bg_lock:
            p = self.bg_proc
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(timeout=10)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def backfill_timer(self):
        """Runs forever: start the background reviews shortly after launch, then every --backfill-interval
        (older games keep coming as new ones push them past the newest --count)."""
        time.sleep(60)
        while True:
            self.start_backfill(force=False)
            time.sleep(600)


def make_handler(app):
    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=HERE, **kw)

        def log_message(self, fmt, *a):  # quiet: only log errors
            if not (len(a) > 1 and str(a[1]).startswith(("2", "3"))):
                super().log_message(fmt, *a)

        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def send_json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            if not url.path.startswith("/api/"):
                return super().do_GET()
            q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            try:
                if url.path == "/api/status":
                    return self.send_json(dict(app.job, user=bool(app.args.user), background=app.bg["message"]))
                board = chess.Board(q["fen"])
                if url.path == "/api/legal":
                    return self.send_json({"moves": [m.uci() for m in board.legal_moves]})
                if url.path == "/api/move":
                    move = chess.Move.from_uci(q["uci"])
                    if move not in board.legal_moves and chess.Move.from_uci(q["uci"] + "q") in board.legal_moves:
                        move = chess.Move.from_uci(q["uci"] + "q")
                    if move not in board.legal_moves:
                        return self.send_json({"error": "illegal move"}, 400)
                    san = board.san(move)
                    board.push(move)
                    return self.send_json({"uci": move.uci(), "san": san, "fen": board.fen(),
                                           "check": board.is_check()})
                if url.path == "/api/eval":
                    return self.send_json(app.evaluate(board.fen()))
            except (KeyError, ValueError) as e:
                return self.send_json({"error": f"bad request: {e}"}, 400)
            except Exception as e:
                return self.send_json({"error": str(e)}, 500)
            self.send_json({"error": "not found"}, 404)

        def do_POST(self):
            url = urllib.parse.urlparse(self.path)
            if url.path == "/api/check":
                force = "force=1" in (url.query or "")
                return self.send_json(app.start_check(force))
            self.send_json({"error": "not found"}, 404)

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--user", default=os.environ.get("CHESS_USER", ""), help="chess.com username (or $CHESS_USER)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--depth", type=int, default=18, help="Stockfish depth for full game reviews (default 18)")
    ap.add_argument("--eval-depth", type=int, default=20, help="max depth for live evals (also capped at 3 s)")
    ap.add_argument("--count", type=int, default=5,
                    help="how many of the newest chess.com games to review at full speed, newest first (default 5)")
    ap.add_argument("--backfill", type=int, default=100,
                    help="then review up to this many older games in the background (default 100, 0 = off)")
    ap.add_argument("--backfill-threads", type=int, default=2,
                    help="Stockfish threads for background reviews, at the lowest CPU priority (default 2)")
    ap.add_argument("--backfill-interval", type=int, default=6 * 3600,
                    help="seconds between background runs once one has finished (default 6 h)")
    ap.add_argument("--min-interval", type=int, default=120,
                    help="seconds between automatic checks when pages are reloaded (default 120)")
    ap.add_argument("--no-comment", action="store_true", help="don't ask the Claude CLI for page commentary")
    ap.add_argument("--engine", help="path to the Stockfish binary")
    args = ap.parse_args()
    if not shutil.which(analyze.engine_path(args)) and not os.path.exists(analyze.engine_path(args)):
        sys.exit(f"Stockfish not found at {analyze.engine_path(args)}; pass --engine.")
    analyze.write_index()
    app = App(args)
    threading.Thread(target=app.backfill_timer, daemon=True).start()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(app))
    print(f"Chess review on http://localhost:{args.port}/" + (f"  (chess.com user: {args.user})" if args.user else ""))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop_backfill()
        if app.engine:
            app.engine.quit()


if __name__ == "__main__":
    main()
