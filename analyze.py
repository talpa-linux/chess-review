#!/usr/bin/env python3
"""Analyze a chess game (PGN) with Stockfish and classify every move.

Usage:  python analyze.py games/game.pgn [--depth 20] [--black]
        python analyze.py --rerender games/game_review.json   # rebuild page only
"""
import argparse, base64, io, json, math, os, shutil, sys
import chess, chess.engine, chess.pgn

VALUES = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}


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


def engine_path(args):
    return (args.engine or os.environ.get("STOCKFISH") or shutil.which("stockfish")
            or shutil.which("stockfish.exe") or "/usr/games/stockfish")


def write_review(data, out):
    """Render the graphical review page from analysis data (also saved as JSON for re-rendering)."""
    here = os.path.dirname(os.path.abspath(__file__))
    with open(out.rsplit(".", 1)[0] + ".json", "w") as jf:
        json.dump(data, jf)
    tpl = open(os.path.join(here, "review_template.html"), encoding="utf-8").read()
    pieces = {}
    for c in "wb":
        for pt in "KQRBNP":
            with open(os.path.join(here, "pieces", "staunty", f"{c}{pt}.svg"), "rb") as pf:
                pieces[c + pt] = "data:image/svg+xml;base64," + base64.b64encode(pf.read()).decode()
    tpl = tpl.replace("/*PIECES*/null", json.dumps(pieces))
    with open(out, "w", encoding="utf-8") as f:
        f.write(tpl.replace("/*GAME_DATA*/null", json.dumps(data).replace("</", "<\\/")))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pgn", nargs="?", help="PGN file (default: stdin)")
    ap.add_argument("--depth", type=int, default=20)
    ap.add_argument("--html", help="write a graphical review page here (default: <pgn>_review.html)")
    ap.add_argument("--black", action="store_true", help="show the board from Black's side")
    ap.add_argument("--engine", help="path to the Stockfish binary (default: $STOCKFISH or stockfish on PATH)")
    ap.add_argument("--rerender", metavar="JSON", help="rebuild a review page from saved JSON (no engine run)")
    args = ap.parse_args()
    if args.rerender:
        out = args.rerender.rsplit(".", 1)[0] + ".html"
        data = json.load(open(args.rerender))
        if backfill_explanations(data, engine_path(args)):
            print("Added move explanations to the saved analysis.")
        write_review(data, out)
        print(f"Review page: {out}"); return

    text = open(args.pgn, encoding="utf-8").read() if args.pgn else sys.stdin.read()
    game = chess.pgn.read_game(io.StringIO(text))
    if game is None or not list(game.mainline_moves()):
        sys.exit("Could not read any moves from that PGN.")

    engine = chess.engine.SimpleEngine.popen_uci(engine_path(args))
    engine.configure({"Threads": max(1, (shutil.os.cpu_count() or 2) - 2), "Hash": 1024})

    board = game.board()
    moves = list(game.mainline_moves())

    # Analyse every position once (multipv 2 to detect "only moves").
    infos = []
    for i in range(len(moves) + 1):
        if board.is_game_over():
            infos.append(None)
        else:
            infos.append(engine.analyse(board, chess.engine.Limit(depth=args.depth), multipv=2))
        if i < len(moves):
            board.push(moves[i])
    engine.quit()

    h = game.headers
    print(f"# {h.get('White','?')} ({h.get('WhiteElo','?')}) vs {h.get('Black','?')} ({h.get('BlackElo','?')})  "
          f"result {h.get('Result','?')}  {h.get('Termination','')}")
    print(f"# Stockfish depth {args.depth}. Loss = drop in mover's win chance (percentage points).\n")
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
            "date": h.get("Date", ""), "depth": args.depth, "flip": args.black,
            "startFen": game.board().fen(), "moves": records,
            "accuracy": [round(sum(acc[c]) / max(1, len(acc[c])), 1) for c in (chess.WHITE, chess.BLACK)],
            "counts": [counts[chess.WHITE], counts[chess.BLACK]],
        }
        write_review(data, out)
        print(f"\nReview page: {out}")


if __name__ == "__main__":
    main()
