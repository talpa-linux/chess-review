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
        attackers = board.attackers(not color, sq)
        if not attackers:
            continue
        cheapest = min(VALUES[board.piece_type_at(a)] for a in attackers)
        if not board.attackers(color, sq) or cheapest < VALUES[piece.piece_type]:
            total = max(total, VALUES[piece.piece_type] - (0 if not board.attackers(color, sq) else cheapest))
    return total


def classify(loss, is_best, sacrifice, only_move, wp_before, wp_after, prev_bad):
    if is_best and sacrifice and wp_after > 55:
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
        write_review(json.load(open(args.rerender)), out)
        print(f"Review page: {out}"); return

    text = open(args.pgn, encoding="utf-8").read() if args.pgn else sys.stdin.read()
    game = chess.pgn.read_game(io.StringIO(text))
    if game is None or not list(game.mainline_moves()):
        sys.exit("Could not read any moves from that PGN.")

    path = (args.engine or os.environ.get("STOCKFISH") or shutil.which("stockfish")
            or shutil.which("stockfish.exe") or "/usr/games/stockfish")
    engine = chess.engine.SimpleEngine.popen_uci(path)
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
        sacrifice = (not board.is_checkmate()
                     and hanging_value(board, color) - captured_val >= hang_before + 2)
        label = classify(loss, is_best, sacrifice, only_move, wp_before, wp_after, prev_bad)
        prev_bad = label.startswith(("Mistake", "Blunder"))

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
