#!/usr/bin/env python3
"""Analyze a chess game (PGN) with Stockfish and classify every move.

Usage:  python analyze.py games/game.pgn [--depth 20] [--black]
        python analyze.py --fetch USERNAME [--count 3]         # latest chess.com games
        python analyze.py --fetch USERNAME --skip 5 --count 100 --background   # older games, low CPU
        python analyze.py --rerender games/game_review.json   # rebuild page only
        python analyze.py --index                              # rebuild index.html only
"""
import argparse, base64, contextlib, glob, html, io, json, math, os, re, shutil, sys, time, urllib.request
import chess, chess.engine, chess.pgn

HERE = os.path.dirname(os.path.abspath(__file__))
GAMES = os.path.join(HERE, "games")

VALUES = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}


# Quick look: a shallow pass written within seconds so the game can be viewed while the full-depth
# review runs. Opening moves are also analysed less deeply in the full review (they rarely need it).
QUICK_DEPTH = 10
OPENING_PLIES, OPENING_DEPTH = 6, 12


def is_full_review(json_path):
    """True when a finished, full-depth review exists (a quick look alone doesn't count)."""
    try:
        return not json.load(open(json_path)).get("quick")
    except (OSError, ValueError):
        return False


def opening_name(headers):
    """Opening name from chess.com's ECOUrl header ('Sicilian-Defense-Smith-Morra-Gambit-2...d5'), else ''."""
    url = headers.get("ECOUrl", "")
    name = url.rstrip("/").rsplit("/", 1)[-1] if "/openings/" in url else ""
    name = re.split(r"-\d", name)[0].replace("-", " ").strip()
    eco = headers.get("ECO", "")
    return f"{name} ({eco})" if name and eco else name


def clock_info(game):
    """[(seconds left, seconds spent) or None, ...] per move from the PGN's [%clk] comments."""
    tc = game.headers.get("TimeControl", "")
    m = re.fullmatch(r"(\d+)(?:\+(\d+))?", tc)
    nodes = list(game.mainline())
    if not m or not nodes or nodes[0].clock() is None:
        return [None] * len(nodes)
    base, inc = int(m.group(1)), int(m.group(2) or 0)
    last, out = [base, base], []
    for i, node in enumerate(nodes):
        clk = node.clock()
        if clk is None:
            out.append(None); continue
        spent = max(0.0, last[i % 2] + (inc if i >= 2 else 0) - clk)
        last[i % 2] = clk
        out.append((round(clk, 1), round(spent, 1)))
    return out


def add_game_info(data, game):
    """Opening name and per-move clock times (also filled in for older saved reviews)."""
    data["opening"] = opening_name(game.headers)
    for rec, c in zip(data["moves"], clock_info(game)):
        if c:
            rec["clk"], rec["spent"] = c


def win_pct(score: chess.engine.PovScore, color: chess.Color) -> float:
    """Win chance (0-100) for `color`, lichess formula."""
    cp = score.pov(color).score(mate_score=10000)
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


def fmt_score(score: chess.engine.PovScore) -> str:
    s = score.white()
    if s.is_mate() and s.mate() == 0:
        return "#"
    if s.is_mate():
        return f"M{s.mate()}" if s.mate() > 0 else f"-M{-s.mate()}"
    return f"{s.score() / 100:+.2f}"


def hanging_value(board: chess.Board, color: chess.Color) -> int:
    """Rough material `color` has en prise: attacked and undefended, or attacked by a cheaper piece."""
    total = 0
    for sq, piece in board.piece_map().items():
        if piece.color != color or piece.piece_type in (chess.PAWN, chess.KING):
            continue
        # Drop attackers pinned to their king, unless the capture stays on the pin line.
        attackers = chess.SquareSet(a for a in board.attackers(not color, sq)
                                    if sq in board.pin(not color, a))
        defended = bool(board.attackers(color, sq))
        if defended:  # a king cannot capture a defended piece
            attackers.discard(board.king(not color))
        if board.turn != color:
            # Opponent to move: only count captures that are actually legal (e.g. not while in check
            # unless the capture answers it).
            attackers = chess.SquareSet(a for a in attackers if any(
                board.is_legal(chess.Move(a, sq, promotion=p)) for p in (None, chess.QUEEN)))
        if not attackers:
            continue
        cheapest = min(VALUES[board.piece_type_at(a)] for a in attackers)
        if not defended or cheapest < VALUES[piece.piece_type]:
            total = max(total, VALUES[piece.piece_type] - (cheapest if defended else 0))
    return total


def classify(loss, is_best, sacrifice, only_move, wp_before, wp_after, prev_bad):
    # Sacrifices rated Best or Excellent (loss <= 2) count: at normal depths
    # Stockfish often flips between near-equal moves from run to run.
    if (is_best or loss <= 2) and sacrifice and wp_after > 55:
        return "Brilliant !!"
    if is_best and only_move:
        return "Great !"
    if prev_bad and loss >= 10:
        return "Miss"
    if is_best or loss <= 0.5:
        return "Best"
    if loss <= 2:
        return "Excellent"
    if loss <= 5:
        return "Good"
    if loss <= 10:
        return "Inaccuracy ?!"
    if loss <= 20:
        return "Mistake ?"
    return "Blunder ??"


# ---------------------------------------------------------------------------
# "Explain" feature: plain-language reasons why a move was bad and why the
# engine's move was better. Rule-based (python-chess), no extra engine time.
# ---------------------------------------------------------------------------
NAMES = {chess.PAWN: "pawn", chess.KNIGHT: "knight", chess.BISHOP: "bishop",
         chess.ROOK: "rook", chess.QUEEN: "queen", chess.KING: "king"}
EXPLAIN_LABELS = ("Inaccuracy", "Mistake", "Miss", "Blunder")


def material(board, color):
    """Material of `color` minus the opponent's, in pawns."""
    s = 0
    for p in board.piece_map().values():
        s += VALUES[p.piece_type] * (1 if p.color == color else -1)
    return s


def line_gain(board, pv, color, plies=8):
    """Material `color` gains (negative = loses) along the first `plies` moves of `pv`."""
    b = board.copy(stack=False)
    start = material(b, color)
    for mv in pv[:plies]:
        if not b.is_legal(mv):
            break
        b.push(mv)
    return material(b, color) - start


def captured_piece(board, move):
    if board.is_en_passant(move):
        return chess.PAWN
    p = board.piece_at(move.to_square)
    return p.piece_type if p else None


def say_move(board, move, own):
    """'Nxe5 (your knight takes the pawn on e5)'. `own` = it's the user's side moving."""
    who, them = ("your", "their") if own else ("their", "your")
    san = board.san(move)
    if board.is_castling(move):
        return f"{san} ({'you castle' if own else 'they castle'})"
    pt = board.piece_type_at(move.from_square)
    sq = chess.square_name(move.to_square)
    cap = captured_piece(board, move)
    if cap:
        txt = f"{who} {NAMES[pt]} takes {them} {NAMES[cap]} on {sq}"
    else:
        txt = f"{who} {NAMES[pt]} goes to {sq}"
    if move.promotion:
        txt += f" and becomes a {NAMES[move.promotion]}"
    return f"{san} ({txt})"


def fork_targets(board, move):
    """After `move` is played on a copy, list the enemy pieces the moved piece attacks that are
    worth attacking (the king, anything more valuable, or anything undefended)."""
    b = board.copy(stack=False)
    mover = b.turn
    b.push(move)
    sq = move.to_square
    me = b.piece_at(sq)
    if me is None or b.is_attacked_by(not mover, sq) and not b.is_attacked_by(mover, sq):
        return []   # the forking piece can simply be taken
    out = []
    for t in b.attacks(sq):
        p = b.piece_at(t)
        if p and p.color != mover and p.piece_type != chess.PAWN:
            if (p.piece_type == chess.KING or VALUES[p.piece_type] > VALUES[me.piece_type]
                    or not b.is_attacked_by(not mover, t)):
                out.append((p.piece_type, t))
    return out if len(out) >= 2 else []


def piece_list(targets):
    names = [f"{NAMES[pt]}" + ("" if pt == chess.KING else f" on {chess.square_name(s)}") for pt, s in targets]
    return " and ".join(names) if len(names) < 3 else ", ".join(names[:-1]) + " and " + names[-1]


def worth(n):
    n = abs(n)
    if n >= 9: return "about a queen's worth of material"
    if n >= 5: return "about a rook's worth of material"
    if n >= 3: return "a piece (about 3 pawns' worth)"
    if n >= 2: return "about two pawns"
    return "a pawn"


def explain_bad(board, move, reply_pv, reply_score):
    """Why the played move is bad. `board` = position before the move."""
    color = board.turn
    after = board.copy(stack=False)
    after.push(move)
    if after.is_checkmate() or after.is_game_over() or not reply_pv:
        return []
    reply = reply_pv[0]
    s = reply_score.pov(color)
    if s.is_mate() and s.mate() < 0:
        n = -s.mate()
        if n == 1:
            return [f"This allows checkmate: {say_move(after, reply, False)} is mate."]
        return [f"This lets your opponent force checkmate in {n} moves, starting with {say_move(after, reply, False)}."]

    out = []
    # what the opponent wins, counted from before this move (so a fair trade counts as 0)
    gain = -line_gain(board, [move] + list(reply_pv), color, plies=9)
    cap = captured_piece(after, reply)
    forks = fork_targets(after, reply)
    if forks and gain >= 2:
        pt = NAMES[after.piece_type_at(reply.from_square)]
        out.append(f"This allows a fork: after {say_move(after, reply, False)}, their {pt} attacks your "
                   f"{piece_list(forks)} at the same time, and you can't save everything.")
    elif cap and cap != chess.PAWN and gain >= 2:
        sq = reply.to_square
        name = NAMES[cap]
        if sq == move.to_square:
            why = f"You moved your {name} to {chess.square_name(sq)}, where it can be taken"
        elif board.is_attacked_by(not color, sq) and not after.is_attacked_by(color, sq):
            why = f"Your {name} on {chess.square_name(sq)} was already under attack and this move didn't save it"
        elif board.is_attacked_by(color, sq) and not after.is_attacked_by(color, sq):
            why = f"This move stopped protecting your {name} on {chess.square_name(sq)}"
        else:
            why = f"After this move your {name} on {chess.square_name(sq)} can be taken"
        free = "" if after.is_attacked_by(color, sq) else " for free"
        out.append(f"{why}: {say_move(after, reply, False)} wins it{free}.")
    elif gain >= 1:
        hits = threatened(after, reply)
        att = (f", attacking your {piece_list(hits)}" if hits else "")
        out.append(f"After {say_move(after, reply, False)}{att}, you end up losing {worth(gain)} "
                   f"over the next few moves.")

    # Positional reasons a beginner can act on.
    king_sq = board.king(color)
    moved = board.piece_type_at(move.from_square)
    lost_k = board.has_kingside_castling_rights(color) and not after.has_kingside_castling_rights(color)
    lost_q = board.has_queenside_castling_rights(color) and not after.has_queenside_castling_rights(color)
    if not board.is_castling(move) and (lost_k or lost_q):
        side = "castle" if lost_k and lost_q else ("castle kingside" if lost_k else "castle queenside")
        out.append(f"Moving your {NAMES[moved]} also gives up your right to {side}, "
                   "so your king can get stuck in the middle of the board.")
    elif (moved == chess.PAWN and chess.square_file(move.from_square) in (5, 6) and king_sq is not None
          and chess.square_file(king_sq) >= 4 and board.fullmove_number <= 20
          and chess.square_rank(move.from_square) == (1 if color else 6)):
        out.append("Pushing a pawn in front of your king weakens its shelter and opens lines "
                   "your opponent can attack along.")
    if not out:
        out.append("You don't lose material right away, but this gives your opponent the better position. "
                   f"Their best reply is {say_move(after, reply, False)}.")
    return out


def threatened(board, move):
    """Pieces (not pawns/king) the moved piece attacks after `move` that are undefended or worth more."""
    b = board.copy(stack=False)
    mover = b.turn
    b.push(move)
    me = b.piece_at(move.to_square)
    out = []
    for t in b.attacks(move.to_square):
        p = b.piece_at(t)
        if (p and p.color != mover and p.piece_type not in (chess.PAWN, chess.KING)
                and (VALUES[p.piece_type] > VALUES[me.piece_type] or not b.is_attacked_by(not mover, t))):
            out.append((p.piece_type, t))
    return out


def explain_best(board, best_pv, best_score, played, played_reply_pv):
    """Why the engine's move is better. `board` = position before the move."""
    color = board.turn
    best = best_pv[0]
    s = best_score.pov(color)
    head = f"Better was {say_move(board, best, True)}"
    if s.is_mate() and s.mate() > 0:
        return [f"{head}: it's checkmate!" if s.mate() == 1 else
                f"{head}, which forces checkmate in {s.mate()} moves."]
    gain = line_gain(board, best_pv, color)
    forks = fork_targets(board, best)
    cap = captured_piece(board, best)
    pt = NAMES[board.piece_type_at(best.from_square)]
    if forks and gain >= 2:
        return [f"{head}. It's a fork: your {pt} attacks their {piece_list(forks)} at once, "
                f"so you win {worth(gain)}."]
    if cap and gain >= 2:
        to = best.to_square
        b = board.copy(stack=False); b.push(best)
        free = " It's free: nothing can take back." if not b.is_attacked_by(not color, to) else ""
        return [f"{head}, winning {worth(gain)}.{free}"]
    if gain >= 2:
        return [f"{head}. Following the engine's line, you'd win {worth(gain)} in a few moves."]
    # Did the best move save a piece that the played move lost?
    after_played = board.copy(stack=False); after_played.push(played)
    lost = -line_gain(after_played, played_reply_pv or [], color)
    if lost >= 2 and line_gain(board, best_pv, color) > -2:
        if (board.piece_at(best.from_square) and board.is_attacked_by(not color, best.from_square)):
            return [f"{head}, which moves your {pt} out of danger and keeps your material safe."]
        return [f"{head}, which keeps all your pieces safe."]
    if board.gives_check(best):
        return [f"{head}, putting their king in check and keeping the pressure on."]
    if board.is_castling(best):
        return [f"{head}. Castling tucks your king away safely and brings your rook into the game."]
    hits = threatened(board, best)
    if hits:
        return [f"{head}, attacking their {piece_list(hits)} so they have to react."]
    back = 0 if color else 7
    if (board.piece_type_at(best.from_square) in (chess.KNIGHT, chess.BISHOP)
            and chess.square_rank(best.from_square) == back and board.fullmove_number <= 15):
        return [f"{head}. It brings a new piece into the game, which matters most in the opening."]
    if (board.piece_type_at(best.from_square) == chess.PAWN and chess.square_file(best.to_square) in (3, 4)
            and board.fullmove_number <= 15):
        return [f"{head}. It grabs space in the centre and opens lines for your pieces."]
    if cap:
        return [f"{head}. Taking keeps the material balance in your favour."]
    return [f"{head}. There's no quick trick here: the engine simply rates your position clearly better "
            f"after it (try the engine line below to see the idea)."]


def explain(board, move, best_pv, best_score, reply_pv, reply_score, label, prev_label):
    if label not in EXPLAIN_LABELS or move == best_pv[0]:
        return []
    out = []
    if label == "Miss":
        out.append("Your opponent's last move was a mistake, but this move didn't take advantage of it.")
    out += explain_bad(board, move, reply_pv, reply_score)
    out += explain_best(board, best_pv, best_score, move, reply_pv)
    return out


def backfill_explanations(data, engine_path, depth=16):
    """Add 'explain' and 'reply_uci' to saved analysis that predates the Explain feature."""
    todo = [i for i, m in enumerate(data["moves"]) if m["label"] in EXPLAIN_LABELS and "explain" not in m]
    if not todo:
        return False
    engine = chess.engine.SimpleEngine.popen_uci(engine_path)
    for i in todo:
        m = data["moves"][i]
        board = chess.Board(data["moves"][i - 1]["fen"] if i else data["startFen"])
        move = chess.Move.from_uci(m["uci"])
        prev = data["moves"][i - 1]["label"] if i else ""
        bi = engine.analyse(board, chess.engine.Limit(depth=depth))
        board.push(move)
        if board.is_game_over():
            board.pop(); m["explain"] = []; continue
        ri = engine.analyse(board, chess.engine.Limit(depth=depth))
        board.pop()
        best_pv = [chess.Move.from_uci(m["best_uci"])] + (bi["pv"][1:] if bi["pv"][0].uci() == m["best_uci"] else [])
        m["explain"] = explain(board, move, best_pv, bi["score"], ri["pv"], ri["score"], m["label"], prev)
        m["reply_uci"] = ri["pv"][0].uci()
    engine.quit()
    return True


COMMENT_SCHEMA = {
    "type": "object", "required": ["comments"],
    "properties": {"comments": {"type": "array", "maxItems": 3, "items": {
        "type": "object", "required": ["ply", "text"],
        "properties": {"ply": {"type": "integer"}, "text": {"type": "string"}}}}},
}


def add_commentary(data, model="sonnet"):
    """Ask the Claude CLI (`claude -p`) for 0-3 short coach comments on key moves; store them in
    data["commentary"] as [{"ply", "text"}]. Silently skipped if the CLI is missing or fails."""
    import subprocess, tempfile
    exe = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
    if not os.path.exists(exe):
        print("Commentary skipped: the `claude` command was not found.")
        return False
    me = "Black" if data.get("flip") else "White"
    rows = []
    for i, m in enumerate(data["moves"]):
        no = f"{i // 2 + 1}{'.' if i % 2 == 0 else '...'}"
        mover = "White" if i % 2 == 0 else "Black"
        if mover != me:  # opponent's move: just enough context, no detail to explain
            rows.append(f"ply {i + 1} | {no}{m['san']} | {mover} (opponent) | eval {m['eval']}")
            continue
        row = f"ply {i + 1} | {no}{m['san']} | {mover} | {m['label']} | eval {m['eval']} | loss {m['loss']}"
        if m["loss"] > 2 and m["best_uci"] != m["uci"]:
            row += f" | best {m['best_san']} | line {m['line']}"
        if m.get("explain"):
            row += " | notes: " + " ".join(m["explain"])
        rows.append(row)
    prompt = f"""You are a friendly chess coach writing short comments for a game review page.
The player you are coaching played {me} in this game: {data['white']} ({data.get('whiteElo', '?')}) vs
{data['black']} ({data.get('blackElo', '?')}), result {data.get('result', '')} ({data.get('termination', '')}).
They are a beginner: use plain words, name pieces and squares ("your knight on d4"), avoid heavy notation.

Comment only on the player's own moves ({me}), never explain the opponent's moves. Pick the 0 to 3
of their moves that teach the most (turning points: blunders, missed wins, real sacrifices, clever tactics). Skip moments in positions that were already completely decided, and pick
none if nothing is worth saying. For each, write 1-3 sentences addressed to the player as "you": what
happened, the idea or tactic (fork, pin, hanging piece, back-rank mate...), and what to do instead.
Only use facts from the table below (labels, evals, engine best moves and lines, notes); don't invent lines.
"ply" is the number at the start of the row of the move you comment on.

Eval is from White's side (+ good for White). Loss = win chance the mover gave away (percentage points).
{chr(10).join(rows)}"""
    cmd = [exe, "-p", "--model", model, "--tools", "", "--no-session-persistence", "--strict-mcp-config",
           "--output-format", "json", "--json-schema", json.dumps(COMMENT_SCHEMA)]
    print("Writing coach's notes with the Claude CLI…", flush=True)
    try:
        # Run outside the repo so the CLI doesn't pick up this project's CLAUDE.md files.
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=300,
                           cwd=tempfile.gettempdir())
        out = json.loads(r.stdout)
        comments = (out.get("structured_output") or json.loads(out.get("result") or "{}"))["comments"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as e:
        print(f"Commentary skipped: {e}")
        return False
    n = len(data["moves"])
    data["commentary"] = sorted(({"ply": int(c["ply"]), "text": str(c["text"]).strip()}
                                 for c in comments[:3] if 1 <= int(c["ply"]) <= n and (int(c["ply"]) % 2 == 0) == (me == "Black")
                                 and str(c["text"]).strip()),
                                key=lambda c: c["ply"])
    print(f"Commentary: {len(data['commentary'])} comment(s).")
    return True


def engine_path(args):
    return (args.engine or os.environ.get("STOCKFISH") or shutil.which("stockfish")
            or shutil.which("stockfish.exe") or "/usr/games/stockfish")


def write_file(path, text):
    """Write a file atomically: a run that is stopped halfway (server.py stops background reviews when a
    new game needs the CPU) never leaves a half-written page or JSON behind."""
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def write_review(data, out):
    """Render the graphical review page from analysis data (also saved as JSON for re-rendering).
    The JSON is written last: its existence marks the game as reviewed."""
    here = os.path.dirname(os.path.abspath(__file__))
    tpl = open(os.path.join(here, "review_template.html"), encoding="utf-8").read()
    pieces = {}
    for c in "wb":
        for pt in "KQRBNP":
            with open(os.path.join(here, "pieces", "staunty", f"{c}{pt}.svg"), "rb") as pf:
                pieces[c + pt] = "data:image/svg+xml;base64," + base64.b64encode(pf.read()).decode()
    tpl = tpl.replace("/*PIECES*/null", json.dumps(pieces))
    write_file(out, tpl.replace("/*GAME_DATA*/null", json.dumps(data).replace("</", "<\\/")))
    write_file(out.rsplit(".", 1)[0] + ".json", json.dumps(data))
    write_index()


def write_index():
    """Write index.html (repo root): every review in games/, newest first."""
    rows = []
    for jpath in glob.glob(os.path.join(GAMES, "*_review.json")):
        if os.path.basename(jpath) == "sample_review.json":
            continue
        try:
            d = json.load(open(jpath))
        except (OSError, ValueError):
            continue
        me = 1 if d.get("flip") else 0
        names, elos = (d["white"], d["black"]), (d.get("whiteElo", ""), d.get("blackElo", ""))
        res = d.get("result", "")
        outcome = ("Draw" if res == "1/2-1/2" else "Win" if res == ("0-1" if me else "1-0")
                   else "Loss" if res in ("1-0", "0-1") else "?")
        counts = (d.get("counts") or [{}, {}])[me]
        acc = (d.get("accuracy") or [None, None])[me]
        # When the game was played: the PGN's UTC headers (older JSON files have no time),
        # else the date in the file name.
        date, time = d.get("date", ""), d.get("time", "")
        pgn = jpath[:-len("_review.json")] + ".pgn"
        if os.path.exists(pgn):
            ph = chess.pgn.read_headers(open(pgn, encoding="utf-8")) or {}
            date, time = ph.get("UTCDate", ph.get("Date", date)), ph.get("UTCTime", time)
        if not re.fullmatch(r"\d{4}\.\d\d\.\d\d", date):
            m = re.match(r"(\d{4})-(\d\d)-(\d\d)", os.path.basename(jpath))
            date = ".".join(m.groups()) if m else ""
        rows.append({
            "sort": (date, time, os.path.basename(jpath)),
            "href": "games/" + os.path.basename(jpath)[:-5] + ".html",
            "date": date.replace(".", "-"), "opp": names[1 - me], "oppElo": elos[1 - me],
            "colour": "Black" if me else "White", "outcome": outcome,
            "acc": "" if acc is None else f"{acc:.1f}", "term": d.get("termination", ""),
            "marks": " ".join(f'<span class="tag {k}">{counts[k]} {k}</span>'
                              for k in ("Brilliant", "Great", "Blunder", "Mistake", "Miss") if counts.get(k))
                     + (' <span class="tag quick">quick look · full review running</span>' if d.get("quick") else ""),
        })
    rows.sort(key=lambda r: r["sort"], reverse=True)
    e = html.escape
    body = "\n".join(
        f'<a class="row" href="{e(r["href"])}"><span class="res {r["outcome"]}">{r["outcome"]}</span>'
        f'<span class="who">vs <b>{e(r["opp"])}</b> <i>({e(r["oppElo"])})</i><small>{e(r["date"])} · '
        f'{r["colour"]} · {e(r["term"])}</small></span><span class="marks">{r["marks"]}</span>'
        f'<span class="acc">{r["acc"]}</span></a>' for r in rows) or "<p>No reviews yet.</p>"
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>My games</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body {{ margin: 0; background: #1f1e1c; color: #ecebe7; font: 15px/1.4 system-ui, sans-serif; }}
.wrap {{ max-width: 860px; margin: 0 auto; padding: 24px 16px; }}
h1 {{ font-size: 20px; margin: 0 0 4px; }} .sub {{ color: #a29e95; margin: 0 0 18px; font-size: 13px; }}
.row {{ display: flex; align-items: center; gap: 14px; padding: 12px 14px; margin-bottom: 8px; background: #2a2926;
  border-radius: 8px; color: inherit; text-decoration: none; }}
.row:hover {{ background: #34322e; }} .row:first-of-type {{ outline: 1px solid #45423c; }}
.res {{ width: 44px; text-align: center; font-weight: 700; font-size: 13px; padding: 3px 0; border-radius: 4px; }}
.Win {{ background: #7fb24a; color: #1f1e1c; }} .Loss {{ background: #e5432f; }} .Draw, .\\? {{ background: #45423c; }}
.who {{ flex: 1; min-width: 0; }} .who i {{ color: #a29e95; font-style: normal; }}
.who small {{ display: block; color: #a29e95; font-size: 12px; }}
.marks {{ display: flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }}
.tag {{ font-size: 11px; padding: 2px 6px; border-radius: 4px; background: #34322e; white-space: nowrap; }}
.tag.Brilliant {{ color: #22bfa6; }} .tag.Great {{ color: #6f9cc9; }} .tag.Blunder {{ color: #e5432f; }}
.tag.Mistake {{ color: #f59a45; }} .tag.Miss {{ color: #f0705a; }} .tag.quick {{ color: #a29e95; font-style: italic; }}
.acc {{ width: 52px; text-align: right; font-weight: 700; }}
.acc::after {{ content: "%"; color: #a29e95; font-weight: 400; font-size: 12px; }} .acc:empty::after {{ content: ""; }}
.top {{ display: flex; align-items: flex-start; gap: 12px; }} .top > div {{ flex: 1; }}
#check {{ background: #34322e; color: #ecebe7; border: 1px solid #45423c; border-radius: 6px; padding: 7px 12px;
  font: 13px system-ui, sans-serif; cursor: pointer; }} #check:hover {{ background: #3f3c37; }} #check:disabled {{ opacity: .6; }}
#status {{ margin: -8px 0 14px; font-size: 13px; color: #a29e95; min-height: 1.4em; }}
#status.busy::before {{ content: ""; display: inline-block; width: 10px; height: 10px; margin-right: 8px;
  border: 2px solid #a29e95; border-top-color: transparent; border-radius: 50%; animation: spin 1s linear infinite; }}
@keyframes spin {{ to {{ transform: rotate(360deg); }} }}
</style></head><body><div class="wrap">
<div class="top"><div><h1>My games</h1><p class="sub">Newest first. Your accuracy on the right. Click a game to open its review.</p></div>
<button id="check" hidden>Check for new games</button></div>
<p id="status"></p>
{body}
</div>
<script>
// With server.py running, opening this page looks for new chess.com games and reviews them in the background.
const st = document.getElementById("status"), btn = document.getElementById("check");
let wasRunning = false, seenReady = null;
async function poll() {{
  let s;
  try {{ s = await (await fetch("/api/status")).json(); }} catch {{ return; }}
  btn.hidden = !s.user;
  btn.disabled = s.running;
  st.className = s.running ? "busy" : "";
  st.textContent = [s.error || s.message, s.running ? "" : s.background].filter(Boolean).join(" · ");
  if (seenReady === null) seenReady = s.ready || 0;
  else if ((s.ready || 0) > seenReady) return location.reload();  // a quick look is ready to open
  if (s.running) {{ wasRunning = true; setTimeout(poll, 2000); }}
  else if (wasRunning && s.finished) location.reload();
  else if (s.background) setTimeout(poll, 10000);  // older games being reviewed slowly in the background
}}
async function check(force) {{
  try {{ await fetch("/api/check" + (force ? "?force=1" : ""), {{method: "POST"}}); }} catch {{ return; }}
  poll();
}}
btn.onclick = () => check(true);
if (location.protocol.startsWith("http")) check(false);
</script>
</body></html>
"""
    write_file(os.path.join(HERE, "index.html"), page)


def game_id(text):
    """chess.com game id from a PGN's Link header (pasted or fetched): the part after /game/live/,
    either an old numeric id (.../live/123456789) or a newer UUID (.../live/3cba5ccd-f4f4-...)."""
    m = re.search(r'\[Link "[^"]*?/game/(?:(?:live|daily)/)?([0-9A-Za-z-]{6,})', text)
    return m.group(1).lower() if m else None


def fetch_games(user, count, skip=0):
    """The user's chess.com standard games that still need a review, newest first: of their latest
    `skip + count` games, the `count` after the newest `skip`. Nothing is saved yet (save_game does that
    just before the analysis). Returns [(saved_path_or_None, game_json, user_is_black), ...]."""
    def get(url):
        req = urllib.request.Request(url, headers={"User-Agent": "chess-review/1.0 (personal game analysis script)"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    archives = get(f"https://api.chess.com/pub/player/{user.lower()}/games/archives")["archives"]
    recent = []  # newest first
    for url in reversed(archives):  # newest month first
        games = [g for g in get(url)["games"] if g.get("rules") == "chess" and g.get("pgn")]
        recent += sorted(games, key=lambda g: g["end_time"], reverse=True)
        if len(recent) >= skip + count:
            break
    recent = recent[skip:skip + count]

    # Games already saved: reviewed ones are skipped; a PGN without a review (an analysis that was
    # interrupted) is analysed again from the saved file.
    reviewed, unfinished = set(), {}
    for p in glob.glob(os.path.join(GAMES, "*.pgn")):
        gid = game_id(open(p, encoding="utf-8").read())
        if gid and is_full_review(p[:-4] + "_review.json"):
            reviewed.add(gid)
        elif gid:
            unfinished[gid] = p
    todo = []
    for g in recent:
        ids = api_ids(g)
        black = g["black"]["username"].lower() == user.lower()
        if ids & reviewed:
            print(f"Already reviewed: {g['url']}")
            continue
        gid = next((i for i in ids if i in unfinished), None)
        opp = g["white" if black else "black"]["username"]
        print(f"Queued: vs {opp} ({time.strftime('%Y-%m-%d', time.gmtime(g['end_time']))}, "
              f"{'Black' if black else 'White'}{', not finished last time' if gid in unfinished else ''})")
        todo.append((unfinished.get(gid), g, black))
    return todo


def api_ids(g):
    """Every id a chess.com API game is known by: its PGN's Link (now a UUID), its number from the game
    URL and its UUID. Older saved PGNs have the number in their Link, newer ones the UUID."""
    return {i for i in (game_id(g.get("pgn", "")), g.get("url", "").rstrip("/").rsplit("/", 1)[-1],
                        (g.get("uuid") or "").lower()) if i}


def save_game(g, black):
    """Save a fetched game as games/<date>-vs-<opponent>.pgn and return the path."""
    opp = re.sub(r"[^A-Za-z0-9_-]", "", g["white" if black else "black"]["username"])
    date = re.search(r'\[Date "([\d.]+)"', g["pgn"]).group(1).replace(".", "-")
    path, n = os.path.join(GAMES, f"{date}-vs-{opp}.pgn"), 2
    while os.path.exists(path):
        path, n = os.path.join(GAMES, f"{date}-vs-{opp}-{n}.pgn"), n + 1
    write_file(path, g["pgn"].rstrip() + "\n")
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pgn", nargs="?", help="PGN file (default: stdin)")
    ap.add_argument("--depth", type=int, default=20)
    ap.add_argument("--html", help="write a graphical review page here (default: <pgn>_review.html)")
    ap.add_argument("--black", action="store_true", help="show the board from Black's side")
    ap.add_argument("--engine", help="path to the Stockfish binary (default: $STOCKFISH or stockfish on PATH)")
    ap.add_argument("--rerender", metavar="JSON", help="rebuild a review page from saved JSON (no engine run)")
    ap.add_argument("--fetch", metavar="USERNAME",
                    help="download and review USERNAME's latest chess.com games (skips ones already in games/)")
    ap.add_argument("--count", type=int, default=1, help="with --fetch: how many recent games to check (default 1)")
    ap.add_argument("--skip", type=int, default=0,
                    help="with --fetch: leave out the newest N games (e.g. --skip 5 --count 100 for older games)")
    ap.add_argument("--threads", type=int, help="Stockfish threads (default: all CPU cores but two)")
    ap.add_argument("--background", action="store_true",
                    help="run politely: lowest CPU priority and 2 Stockfish threads (unless --threads is given)")
    ap.add_argument("--index", action="store_true", help="only rebuild index.html (the list of all reviews)")
    ap.add_argument("--progress", action="store_true", help="print PROGRESS i/n lines while analysing (for server.py)")
    ap.add_argument("--no-quick", action="store_true",
                    help=f"skip the quick look (a depth-{QUICK_DEPTH} page written first, in seconds)")
    ap.add_argument("--comment", action="store_true",
                    help="add 0-3 coach comments to the page via the Claude CLI (`claude -p`); with --rerender, "
                         "only if the saved data has none yet")
    args = ap.parse_args()
    if args.index:
        write_index()
        print("Index: index.html"); return
    if args.background:
        try:
            os.nice(19)  # Stockfish inherits this: other programs always get the CPU first
        except (AttributeError, OSError):
            pass
        args.threads = args.threads or 2
    if args.fetch:
        todo = fetch_games(args.fetch, args.count, args.skip)
        if not todo:
            print("No new games to review.")
        jobs = []
        for path, g, black in todo:
            path = path or save_game(g, black)
            print(f"\nSaved {os.path.relpath(path, HERE)} ({'Black' if black else 'White'})", flush=True)
            jobs.append(argparse.Namespace(pgn=path, html=None, black=black, depth=args.depth, engine=args.engine,
                                           comment=args.comment, progress=args.progress, threads=args.threads))
        if not (args.no_quick or args.background):
            for job in jobs:  # every game viewable within seconds, then the full reviews, newest first
                quick_look(job)
        for job in jobs:
            analyze_game(job)
        return
    if args.rerender:
        out = args.rerender.rsplit(".", 1)[0] + ".html"
        data = json.load(open(args.rerender))
        pgn = args.rerender[:-len("_review.json")] + ".pgn" if args.rerender.endswith("_review.json") else ""
        if "opening" not in data and os.path.exists(pgn):
            game = chess.pgn.read_game(open(pgn, encoding="utf-8"))
            if game and len(list(game.mainline_moves())) == len(data["moves"]):
                add_game_info(data, game)
        if backfill_explanations(data, engine_path(args)):
            print("Added move explanations to the saved analysis.")
        if args.comment and "commentary" not in data:
            add_commentary(data)
        write_review(data, out)
        print(f"Review page: {out}"); return
    if args.pgn and not (args.no_quick or args.background):
        quick_look(args)
    analyze_game(args)


def quick_look(args):
    """Write a shallow (depth QUICK_DEPTH) review page right away, quietly; the full review replaces it."""
    t = time.time()
    q = argparse.Namespace(**vars(args))
    q.quick, q.comment, q.progress = True, False, False
    with contextlib.redirect_stdout(io.StringIO()):
        out = analyze_game(q)
    if out:
        print(f"Quick review ready ({time.time() - t:.0f}s): {out}", flush=True)


def analyze_game(args):
    text = open(args.pgn, encoding="utf-8").read() if args.pgn else sys.stdin.read()
    game = chess.pgn.read_game(io.StringIO(text))
    if game is None or not list(game.mainline_moves()):
        sys.exit("Could not read any moves from that PGN.")

    engine = chess.engine.SimpleEngine.popen_uci(engine_path(args))
    threads = getattr(args, "threads", None) or max(1, (os.cpu_count() or 2) - 2)
    engine.configure({"Threads": threads, "Hash": 1024 if threads > 2 else 256})

    board = game.board()
    moves = list(game.mainline_moves())

    # Analyse every position once (multipv 2 to detect "only moves"); the opening less deeply.
    quick = getattr(args, "quick", False)
    depth = min(args.depth, QUICK_DEPTH) if quick else args.depth
    infos = []
    for i in range(len(moves) + 1):
        if board.is_game_over():
            infos.append(None)
        else:
            d = min(depth, OPENING_DEPTH) if i < OPENING_PLIES else depth
            infos.append(engine.analyse(board, chess.engine.Limit(depth=d), multipv=2))
        if getattr(args, "progress", False):
            print(f"PROGRESS {i + 1}/{len(moves) + 1}", flush=True)
        if i < len(moves):
            board.push(moves[i])
    engine.quit()

    h = game.headers
    print(f"# {h.get('White','?')} ({h.get('WhiteElo','?')}) vs {h.get('Black','?')} ({h.get('BlackElo','?')})  "
          f"result {h.get('Result','?')}  {h.get('Termination','')}")
    print(f"# Stockfish depth {depth} (opening {min(depth, OPENING_DEPTH)}). Loss = drop in mover's win chance (percentage points).\n")
    print(f"{'move':<12}{'class':<15}{'eval':>8}{'loss':>7}   best / line")

    board = game.board()
    acc = {chess.WHITE: [], chess.BLACK: []}
    counts = {chess.WHITE: {}, chess.BLACK: {}}
    prev_bad = False
    records = []
    for i, move in enumerate(moves):
        color = board.turn
        info = infos[i]
        best_move = info[0]["pv"][0]
        wp_before = win_pct(info[0]["score"], color)
        san = board.san(move)
        hang_before = hanging_value(board, color)
        captured = board.piece_at(move.to_square)
        captured_val = VALUES[captured.piece_type] if captured else 0
        recapture = board.move_stack and board.peek().to_square == move.to_square
        was_check = board.is_check()
        board.push(move)

        nxt = infos[i + 1]
        if nxt is None:  # game over after this move
            if board.is_checkmate():
                wp_after = 100.0
                after_score = chess.engine.PovScore(chess.engine.Mate(0), not color)
            else:
                wp_after = 50.0
                after_score = chess.engine.PovScore(chess.engine.Cp(0), color)
        else:
            after_score = nxt[0]["score"]
            wp_after = win_pct(after_score, color)

        is_best = move == best_move
        loss = max(0.0, wp_before - wp_after)
        only_move = (not recapture and len(info) > 1
                     and wp_before - win_pct(info[1]["score"], color) >= 20)
        # A sacrifice either puts new material en prise, or leaves an already
        # attacked piece hanging instead of saving it (not forced by check).
        hang_after = hanging_value(board, color) - captured_val
        sacrifice = (not board.is_checkmate()
                     and (hang_after >= hang_before + 2
                          or (not was_check and hang_before >= 2 and hang_after >= hang_before)))
        label = classify(loss, is_best, sacrifice, only_move, wp_before, wp_after, prev_bad)
        prev_bad = label.startswith(("Mistake", "Blunder"))
        board.pop()
        reply_pv = nxt[0]["pv"] if nxt else []
        why = explain(board, move, info[0]["pv"], info[0]["score"], reply_pv,
                      after_score, label.split()[0], records[-1]["label"] if records else "")
        board.push(move)

        acc[color].append(max(0, min(100, 103.1668 * math.exp(-0.04354 * loss) - 3.1669)))
        key = label.split()[0]
        counts[color][key] = counts[color].get(key, 0) + 1

        num = f"{i // 2 + 1}{'.' if color else '...'}"
        extra = ""
        if not is_best and loss > 2:
            tmp = board.copy(); tmp.pop()
            extra = f"best {tmp.san(best_move)}  line: {tmp.variation_san(info[0]['pv'][:6])}"
        print(f"{num + ' ' + san:<12}{label:<15}{fmt_score(after_score):>8}{loss:>7.1f}   {extra}")
        tmp = board.copy(); tmp.pop()
        records.append({
            "san": san, "uci": move.uci(), "fen": board.fen(), "label": key,
            "eval": fmt_score(after_score), "wp": round(win_pct(after_score, chess.WHITE), 1),
            "loss": round(loss, 1), "best_san": tmp.san(best_move), "best_uci": best_move.uci(),
            "line": tmp.variation_san(info[0]["pv"][:8]),
            "check": board.is_check(),
            "explain": why, "reply_uci": reply_pv[0].uci() if reply_pv else "",
        })

    print()
    for color, name in ((chess.WHITE, "White"), (chess.BLACK, "Black")):
        a = sum(acc[color]) / len(acc[color]) if acc[color] else 0
        c = ", ".join(f"{k}: {v}" for k, v in sorted(counts[color].items()))
        print(f"{name}: accuracy ~{a:.1f}%  |  {c}")

    out = args.html or (args.pgn.rsplit(".", 1)[0] + "_review.html" if args.pgn else None)
    if out:
        data = {
            "white": h.get("White", "White"), "black": h.get("Black", "Black"),
            "whiteElo": h.get("WhiteElo", ""), "blackElo": h.get("BlackElo", ""),
            "result": h.get("Result", ""), "termination": h.get("Termination", ""),
            "date": h.get("Date", ""), "time": h.get("UTCTime", ""), "depth": depth, "flip": args.black,
            "startFen": game.board().fen(), "moves": records,
            "accuracy": [round(sum(acc[c]) / max(1, len(acc[c])), 1) for c in (chess.WHITE, chess.BLACK)],
            "counts": [counts[chess.WHITE], counts[chess.BLACK]],
        }
        add_game_info(data, game)
        if quick:
            data["quick"] = True
        if args.comment:
            add_commentary(data)
        write_review(data, out)
        print(f"\nReview page: {out}")
    return out


if __name__ == "__main__":
    main()
