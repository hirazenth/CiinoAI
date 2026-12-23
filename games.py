"""Chess: a real board per channel, legal-move checking, a small engine and PGN.

The text model is hopeless at remembering a position, so the board lives here.
Every move is validated against python-chess, the full PGN is handed back to the
prompt, and the bot's own move is chosen by the engine at the requested Elo.
"""
from __future__ import annotations

import io
import json
import os
import random
import re
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import chess
import chess.pgn

import chess_engine

MAX_HALF_MOVES = 300
MATE = 100000
MAX_LEGAL_SHOWN = 18

# how long the engine may think, per move
TIME_LIMIT = float(os.getenv("CHESS_TIME", "1.5"))
# default strength; the owner can change it per channel
DEFAULT_ELO = int(os.getenv("CHESS_ELO", "3000"))
ELO_MIN, ELO_MAX = 250, 3190

WHITE, BLACK = chess.WHITE, chess.BLACK
SIDE_NAMES = {WHITE: "White", BLACK: "Black"}

# ── piece-square tables (white's view; mirrored for black) ───────────
PST = {
    chess.PAWN: (
        0, 0, 0, 0, 0, 0, 0, 0,
        50, 50, 50, 50, 50, 50, 50, 50,
        10, 10, 20, 30, 30, 20, 10, 10,
        5, 5, 10, 25, 25, 10, 5, 5,
        0, 0, 0, 20, 20, 0, 0, 0,
        5, -5, -10, 0, 0, -10, -5, 5,
        5, 10, 10, -20, -20, 10, 10, 5,
        0, 0, 0, 0, 0, 0, 0, 0,
    ),
    chess.KNIGHT: (
        -50, -40, -30, -30, -30, -30, -40, -50,
        -40, -20, 0, 0, 0, 0, -20, -40,
        -30, 0, 10, 15, 15, 10, 0, -30,
        -30, 5, 15, 20, 20, 15, 5, -30,
        -30, 0, 15, 20, 20, 15, 0, -30,
        -30, 5, 10, 15, 15, 10, 5, -30,
        -40, -20, 0, 5, 5, 0, -20, -40,
        -50, -40, -30, -30, -30, -30, -40, -50,
    ),
    chess.BISHOP: (
        -20, -10, -10, -10, -10, -10, -10, -20,
        -10, 0, 0, 0, 0, 0, 0, -10,
        -10, 0, 5, 10, 10, 5, 0, -10,
        -10, 5, 5, 10, 10, 5, 5, -10,
        -10, 0, 10, 10, 10, 10, 0, -10,
        -10, 10, 10, 10, 10, 10, 10, -10,
        -10, 5, 0, 0, 0, 0, 5, -10,
        -20, -10, -10, -10, -10, -10, -10, -20,
    ),
    chess.ROOK: (
        0, 0, 0, 0, 0, 0, 0, 0,
        5, 10, 10, 10, 10, 10, 10, 5,
        -5, 0, 0, 0, 0, 0, 0, -5,
        -5, 0, 0, 0, 0, 0, 0, -5,
        -5, 0, 0, 0, 0, 0, 0, -5,
        -5, 0, 0, 0, 0, 0, 0, -5,
        -5, 0, 0, 0, 0, 0, 0, -5,
        0, 0, 0, 5, 5, 0, 0, 0,
    ),
    chess.QUEEN: (
        -20, -10, -10, -5, -5, -10, -10, -20,
        -10, 0, 0, 0, 0, 0, 0, -10,
        -10, 0, 5, 5, 5, 5, 0, -10,
        -5, 0, 5, 5, 5, 5, 0, -5,
        0, 0, 5, 5, 5, 5, 0, -5,
        -10, 5, 5, 5, 5, 5, 0, -10,
        -10, 0, 5, 0, 0, 0, 0, -10,
        -20, -10, -10, -5, -5, -10, -10, -20,
    ),
    chess.KING: (
        -30, -40, -40, -50, -50, -40, -40, -30,
        -30, -40, -40, -50, -50, -40, -40, -30,
        -30, -40, -40, -50, -50, -40, -40, -30,
        -30, -40, -40, -50, -50, -40, -40, -30,
        -20, -30, -30, -40, -40, -30, -30, -20,
        -10, -20, -20, -20, -20, -20, -20, -10,
        20, 20, 0, 0, 0, 0, 20, 20,
        20, 30, 10, 0, 0, 10, 30, 20,
    ),
}
KING_ENDGAME = (
    -50, -40, -30, -20, -20, -30, -40, -50,
    -30, -20, -10, 0, 0, -10, -20, -30,
    -30, -10, 20, 30, 30, 20, -10, -30,
    -30, -10, 30, 40, 40, 30, -10, -30,
    -30, -10, 30, 40, 40, 30, -10, -30,
    -30, -10, 20, 30, 30, 20, -10, -30,
    -30, -30, 0, 0, 0, 0, -30, -30,
    -50, -30, -30, -30, -30, -30, -30, -50,
)

PIECE_VALUE = {
    chess.PAWN: 100,
    chess.KNIGHT: 320,
    chess.BISHOP: 335,
    chess.ROOK: 500,
    chess.QUEEN: 950,
    chess.KING: 0,
}

CHESS_WORDS = (
    "chess", "checkmate", "check", "castl", "en passant", "gambit",
    "opening", "endgame", "your move", "my move", "board", "knight",
    "bishop", "rook", "pawn", "queen", "stalemate", "promot", "pgn", "elo",
)

SAN_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    r"O-O-O|O-O|0-0-0|0-0"
    r"|[KQRBN][a-h]?[1-8]?x?[a-h][1-8](?:=[QRBN])?[+#]?"
    r"|[a-h](?:x[a-h])?[1-8](?:=[QRBN])?[+#]?"
    r")(?![A-Za-z0-9])"
)
UCI_RE = re.compile(r"(?<![a-z0-9])([a-h][1-8][a-h][1-8][qrbn]?)(?![a-z0-9])")
PGN_TAG_RE = re.compile(r'\[[A-Za-z]+\s+"[^"]*"\]')
PGN_MOVES_RE = re.compile(r"(?:^|\s)\d+\.\s*[a-hO][^\s]*")


def looks_like_chess(text: str) -> bool:
    """True if the text is plausibly about a chess game."""
    low = (text or "").lower()
    if "pgn" in low or PGN_TAG_RE.search(text or "") or PGN_MOVES_RE.search(text or ""):
        return True
    if any(w in low for w in CHESS_WORDS):
        return True
    return bool(SAN_RE.search(text or "")) or bool(UCI_RE.search(low))


def looks_like_pgn(text: str) -> bool:
    if not text:
        return False
    if PGN_TAG_RE.search(text):
        return True
    return bool(re.search(r"(?:^|\s)1\.\s*[a-hNBO]", text))


def parse_move(board: chess.Board, text: str) -> Optional[chess.Move]:
    """Find the first legal move mentioned in the text, if any."""
    if not text:
        return None
    for raw in SAN_RE.findall(text):
        san = raw.replace("0-0-0", "O-O-O").replace("0-0", "O-O")
        try:
            move = board.parse_san(san)
        except ValueError:
            continue
        if move in board.legal_moves:
            return move
    for raw in UCI_RE.findall(text.lower()):
        try:
            move = chess.Move.from_uci(raw)
        except ValueError:
            continue
        if move in board.legal_moves:
            return move
    return None


def evaluate(board: chess.Board) -> int:
    """Static score in centipawns, positive = the side to move is better."""
    if board.is_checkmate():
        return -MATE + board.fullmove_number
    if board.is_game_over():
        return 0
    score = 0
    count = len(board.piece_map())
    endgame = count <= 10
    for square, piece in board.piece_map().items():
        val = PIECE_VALUE.get(piece.piece_type, 0)
        if piece.piece_type == chess.KING:
            table = KING_ENDGAME if endgame else PST[chess.KING]
        else:
            table = PST.get(piece.piece_type)
        if table:
            idx = square if piece.color == chess.WHITE else chess.square_mirror(square)
            val += table[idx]
        score += val if piece.color == chess.WHITE else -val
    # castling rights are worth a bit, and only while the king is uncastled
    for color, back in ((chess.WHITE, chess.BB_RANK_1), (chess.BLACK, chess.BB_RANK_8)):
        if board.king(color) is not None and board.king(color) & back:
            bonus = 18 * bin(board.castling_rights & back).count("1")
            score += bonus if color == chess.WHITE else -bonus
    score += (board.legal_moves.count() - 20) * 2 if board.turn == chess.WHITE else -(board.legal_moves.count() - 20) * 2
    return score if board.turn == chess.WHITE else -score


def _order(moves: Iterable[chess.Move], board: chess.Board) -> List[chess.Move]:
    """Captures/promotions first, cheapest attacker on the most valuable victim."""
    def key(move: chess.Move) -> int:
        score = 0
        victim = board.piece_at(move.to_square)
        if victim:
            score += 100 + PIECE_VALUE.get(victim.piece_type, 0) // 10
            attacker = board.piece_at(move.from_square)
            if attacker:
                score -= PIECE_VALUE.get(attacker.piece_type, 0) // 40
        if move.promotion:
            score += 200
        if board.gives_check(move):
            score += 40
        return -score
    return sorted(moves, key=key)


class _Cutoff(Exception):
    pass


def _quiesce(board: chess.Board, alpha: int, beta: int, deadline: float) -> int:
    """Search only captures until the position is quiet — this is what stops
    the bot from hanging pieces it cannot see the refutation of."""
    if time.monotonic() > deadline:
        raise _Cutoff
    stand = evaluate(board)
    if stand >= beta:
        return beta
    if stand > alpha:
        alpha = stand
    if board.is_game_over():
        return evaluate(board)
    captures = [m for m in board.legal_moves if board.is_capture(m) or m.promotion]
    for move in _order(captures, board):
        board.push(move)
        try:
            val = -_quiesce(board, -beta, -alpha, deadline)
        finally:
            board.pop()
        if val >= beta:
            return beta
        if val > alpha:
            alpha = val
    return alpha


def _search(board: chess.Board, depth: int, alpha: int, beta: int, deadline: float) -> int:
    """Negamax with alpha-beta, scored from the side to move."""
    if time.monotonic() > deadline:
        raise _Cutoff
    if board.is_checkmate():
        return -MATE + (MAX_HALF_MOVES - depth)
    if board.is_game_over():
        return 0
    if depth <= 0:
        return _quiesce(board, alpha, beta, deadline)
    best = -MATE * 2
    for move in _order(board.legal_moves, board):
        board.push(move)
        try:
            val = -_search(board, depth - 1, -beta, -alpha, deadline)
        finally:
            board.pop()
        if val > best:
            best = val
        if best > alpha:
            alpha = best
        if alpha >= beta:
            break
    return best


def _depth_for_elo(elo: int) -> int:
    if elo < 600:
        return 1
    if elo < 1000:
        return 2
    if elo < 1400:
        return 3
    if elo < 2000:
        return 4
    return 5


def _rank_at_depth(board: chess.Board, depth: int, deadline: float) -> List[tuple]:
    """Score every legal move at a fixed depth. Raises _Cutoff if out of time."""
    ranked = []
    for move in _order(board.legal_moves, board):
        san = board.san(move)
        board.push(move)
        try:
            val = -_search(board, depth - 1, -MATE * 2, MATE * 2, deadline)
        finally:
            board.pop()
        ranked.append((val, san))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return ranked


def rank_moves(board: chess.Board, elo: int = DEFAULT_ELO, deadline: Optional[float] = None) -> List[tuple]:
    """All legal moves scored at the given strength, best first.

    Iterative deepening: if the clock runs out mid-iteration the previous
    (shallower) result is kept, so the bot always has a move to play.
    """
    if board.is_game_over():
        return []
    elo = max(ELO_MIN, min(ELO_MAX, int(elo or DEFAULT_ELO)))
    max_depth = _depth_for_elo(elo)
    if deadline is None:
        deadline = time.monotonic() + TIME_LIMIT
    best: List[tuple] = []
    for depth in range(1, max_depth + 1):
        try:
            best = _rank_at_depth(board, depth, deadline)
        except _Cutoff:
            break
    return best


def analyse(
    board: chess.Board,
    elo: int = DEFAULT_ELO,
    movetime_ms: Optional[int] = None,
    multipv: int = 3,
) -> Optional[dict]:
    """Stockfish analysis (best move, top lines, White's-pov score). None if no engine."""
    if board.is_game_over():
        return None
    ms = int(movetime_ms if movetime_ms is not None else TIME_LIMIT * 1000)
    return chess_engine.analyse(
        board, elo=int(elo or DEFAULT_ELO), movetime_ms=ms, multipv=multipv
    )


def engine_name() -> str:
    """Human-readable engine, for logs and the prompt."""
    if chess_engine.available():
        return f"{chess_engine.engine().name} ({chess_engine.path()})"
    return "built-in search (no Stockfish binary)"


def best_move(board: chess.Board, depth: int = 0, elo: int = DEFAULT_ELO) -> Optional[str]:
    """Best move found, in SAN, played at roughly the requested Elo."""
    if board.is_game_over():
        return None
    elo = int(elo or DEFAULT_ELO)
    if depth <= 0:
        info = analyse(board, elo=elo)
        if info and info.get("best_san"):
            chosen = info["best_san"]
            lines = info.get("lines") or []
            # Below ~1000 Elo the bot sometimes prefers the second-best line,
            # which is what actually looks like a weak human instead of a fish.
            if elo < 1000 and len(lines) > 1 and random.random() < 0.35:
                alternative = lines[1].get("san")
                if alternative:
                    chosen = alternative
            return chosen

    # No Stockfish binary (or an explicit depth, used by tests): built-in search.
    if depth > 0:
        try:
            ranked = _rank_at_depth(board, depth, time.monotonic() + TIME_LIMIT * 3)
        except _Cutoff:
            ranked = []
        return ranked[0][1] if ranked else None

    ranked = rank_moves(board, elo)
    if not ranked:
        return None
    if elo < 1300 and len(ranked) > 1:
        top = ranked[0][0]
        slack = (1300 - elo) // 3
        pool = [pair for pair in ranked if pair[0] >= top - slack][:4]
        return random.choice(pool)[1]
    return ranked[0][1]


def best_blunder_check(board: chess.Board, move: chess.Move) -> int:
    """Score of the position after `move`, for explaining/verifying moves."""
    board.push(move)
    val = -evaluate(board)
    board.pop()
    return val


# ── who plays which colour ───────────────────────────────────────────
BOT_WORDS = ("bot", "opponent", "stockfish", "engine", "computer", "ai")

_YOU_COLOUR_RE = re.compile(
    r"\byou(?:'re|\s+are|\s+were|\s+will\s+(?:be|play)|\s+shall\s+(?:be|play)"
    r"|\s+play(?:s|ing)?|\s+take|\s+get|\s+have|\s+start|\s+go)\s+"
    r"(?:as\s+|the\s+|on\s+)?(white|black)\b",
    re.IGNORECASE,
)
_ME_COLOUR_RE = re.compile(
    r"\bI(?:'m|\s+am|\s+was|\s+will\s+(?:be|play)|\s+shall\s+(?:be|play)"
    r"|\s+play(?:ing)?|\s+take|\s+get|\s+have|\s+start|\s+go)\s+"
    r"(?:as\s+|the\s+|on\s+)?(white|black)\b",
    re.IGNORECASE,
)
_FOR_YOU_RE = re.compile(
    r"\b(white|black)\s+(?:for\s+you|is\s+yours?|is\s+you|belongs\s+to\s+you)\b",
    re.IGNORECASE,
)
_YOU_FIRST_RE = re.compile(
    r"\b(?:you|bot)\b[^.!?]{0,16}\b(?:go|move|start)s?\s+first\b|\byou\s+first\b",
    re.IGNORECASE,
)
_ME_FIRST_RE = re.compile(
    r"\b(?:i|me)\b[^.!?]{0,16}\b(?:go|move|start)s?\s+first\b"
    r"|\bmy\s+move\s+first\b|\bme\s+first\b|\bi'?ll\s+start\b",
    re.IGNORECASE,
)


def _colour_of(word: str) -> int:
    return WHITE if word.lower().startswith("w") else BLACK


def stated_bot_colour(text: str) -> Optional[int]:
    """Read "you are white" / "I'm black" / "you go first" out of a message.

    Returns the side the BOT plays (chess.WHITE / chess.BLACK) or None.
    """
    if not text:
        return None
    match = _YOU_COLOUR_RE.search(text) or _FOR_YOU_RE.search(text)
    if match:
        return _colour_of(match.group(1))
    if _YOU_FIRST_RE.search(text):
        return WHITE  # the bot moves first → it has White
    match = _ME_COLOUR_RE.search(text)
    if match:
        return not _colour_of(match.group(1))  # they are X → the bot is the other
    if _ME_FIRST_RE.search(text):
        return BLACK  # they move first → White is theirs
    return None


def colour_from_headers(
    headers: dict,
    user_names: Iterable[str] = (),
    bot_names: Iterable[str] = (),
) -> Optional[int]:
    """Which colour is the bot in a pasted PGN? None when it cannot be told."""
    white = str(headers.get("White") or "").strip().lower()
    black = str(headers.get("Black") or "").strip().lower()
    users = {str(name).strip().lower() for name in user_names if str(name or "").strip()}
    bots = {str(name).strip().lower() for name in bot_names if str(name or "").strip()}

    def looks_like_bot(value: str) -> bool:
        if not value:
            return False
        if value in bots:
            return True
        return any(word == value or word in value for word in BOT_WORDS)

    if looks_like_bot(white) and not looks_like_bot(black):
        return WHITE
    if looks_like_bot(black) and not looks_like_bot(white):
        return BLACK
    # The human's own name on one side → the bot has the other one.
    if white in users and black not in users:
        return BLACK
    if black in users and white not in users:
        return WHITE
    return None


def _pgn_headers(game_pgn: Optional[dict] = None) -> dict:
    headers = {
        "Event": "Discord",
        "Site": "Discord",
        "Date": time.strftime("%Y.%m.%d"),
        "White": "Player",
        "Black": "Bot",
        "Result": "*",
        "TimeControl": "-",
    }
    if game_pgn:
        headers.update({k: v for k, v in game_pgn.items() if isinstance(v, str)})
    return headers


class ChessGame:
    """One board, persisted as FEN + move list + PGN headers."""

    def __init__(
        self,
        fen: Optional[str] = None,
        started: float = 0.0,
        moves: Optional[list] = None,
        headers: Optional[dict] = None,
        elo: int = DEFAULT_ELO,
        bot_color: Optional[int] = None,
    ) -> None:
        self.board = chess.Board(fen) if fen else chess.Board()
        self.started = started
        self.moves: list = list(moves or [])
        self.headers: dict = _pgn_headers(headers)
        self.elo = max(ELO_MIN, min(ELO_MAX, int(elo or DEFAULT_ELO)))
        # The bot's own side. Defaults to Black (the human opens as White)
        # and is then set from what the user says, the PGN headers, or the
        # colour of the moves the user actually plays.
        self.bot_color: int = BLACK if bot_color is None else bot_color

    # ── position ─────────────────────────────────────────────────────
    @property
    def fen(self) -> str:
        return self.board.fen()

    def turn_name(self) -> str:
        return SIDE_NAMES[self.board.turn]

    # ── colours ──────────────────────────────────────────────────────
    @property
    def bot_side(self) -> str:
        return SIDE_NAMES[self.bot_color]

    @property
    def human_color(self) -> int:
        return not self.bot_color

    @property
    def human_side(self) -> str:
        return SIDE_NAMES[self.human_color]

    def bot_to_move(self) -> bool:
        return self.board.turn == self.bot_color

    def human_to_move(self) -> bool:
        return self.board.turn != self.bot_color

    def set_bot_color(self, color: int) -> None:
        """Assign the bot's side and mirror it into the PGN headers."""
        self.bot_color = WHITE if color == WHITE else BLACK
        for side, default in ((self.bot_color, "Bot"), (not self.bot_color, "Player")):
            key = "White" if side == WHITE else "Black"
            if self.headers.get(key) in (None, "", "Player", "Bot"):
                self.headers[key] = default

    @classmethod
    def from_pgn(
        cls,
        text: str,
        elo: int = DEFAULT_ELO,
        user_names: Iterable[str] = (),
        bot_names: Iterable[str] = (),
    ) -> Optional["ChessGame"]:
        """Load a PGN pasted by the user — position, moves, headers and colours."""
        if not text:
            return None
        cleaned = text.strip()
        try:
            parsed = chess.pgn.read_game(io.StringIO(cleaned))
        except Exception:  # noqa: BLE001
            parsed = None
        if parsed is None:
            return None
        board = parsed.board()
        moves = []
        for move in parsed.mainline_moves():
            if move not in board.legal_moves:
                break
            moves.append(board.san(move))
            board.push(move)
        headers = {k: v for k, v in parsed.headers.items() if isinstance(v, str)}
        colour = colour_from_headers(headers, user_names, bot_names)
        if colour is None:
            colour = BLACK
        game = cls(board.fen(), time.time(), moves, headers, elo, bot_color=colour)
        game.set_bot_color(colour)
        return game

    def play(self, text: str) -> Optional[str]:
        """Apply a move the model or the user named. Returns SAN or None."""
        move = parse_move(self.board, text)
        if move is None:
            return None
        san = self.board.san(move)
        self.board.push(move)
        self.moves.append(san)
        return san

    def play_uci(self, uci: str) -> Optional[str]:
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            return None
        if move not in self.board.legal_moves:
            return None
        san = self.board.san(move)
        self.board.push(move)
        self.moves.append(san)
        return san

    def legal_san(self, limit: int = 24) -> list:
        out = [self.board.san(m) for m in self.board.legal_moves]
        return out[:limit]

    def status_line(self) -> str:
        board = self.board
        if board.is_checkmate():
            loser = "White" if board.turn == chess.WHITE else "Black"
            return f"CHECKMATE - {loser} is mated, the game is over."
        if board.is_stalemate():
            return "STALEMATE - drawn."
        if board.is_insufficient_material():
            return "DRAWN - not enough material to mate."
        if board.can_claim_threefold_repetition():
            return "Draw can be claimed by repetition."
        state = "in check" if board.is_check() else "not in check"
        return f"{self.turn_name()} to move, {state}."

    # ── PGN ──────────────────────────────────────────────────────────
    def pgn(self) -> str:
        """Full PGN: headers + numbered moves, ending in `*`."""
        tags = "".join(f'[{key} "{value}"]\n' for key, value in self.headers.items())
        body = _moves_text(self.moves)
        result = self.headers.get("Result", "*")
        if self.board.is_checkmate():
            result = "0-1" if self.board.turn == chess.WHITE else "1-0"
        elif self.board.is_stalemate() or self.board.is_insufficient_material():
            result = "1/2-1/2"
        return f"{tags}\n{body} {result}".rstrip()

    def pgn_line(self) -> str:
        """Just the move text, e.g. `1. e4 e5 2. Nf3 Nc6`."""
        return _moves_text(self.moves)

    # ── prompt ───────────────────────────────────────────────────────
    @staticmethod
    def _eval_text(score_cp: Optional[int], mate: Optional[int], who: str) -> str:
        """`+0.35 for you` / `mate in 4 for them`."""
        if mate is not None:
            side = who if mate > 0 else ("them" if who == "you" else "you")
            return f"forced mate in {abs(mate)} for {side}"
        if score_cp is None:
            return "unclear"
        sign = "+" if score_cp >= 0 else "-"
        side = who if score_cp >= 0 else ("them" if who == "you" else "you")
        return f"{sign}{abs(score_cp) / 100:.2f} for {side}"

    def prompt_block(
        self, engine_move: Optional[str] = None, analysis: Optional[dict] = None
    ) -> str:
        """Compact position summary + the truth about the game so far."""
        board = self.board
        ascii_board = str(board)
        info = analysis if analysis is not None else analyse(board, elo=self.elo)
        suggestion = engine_move or (info or {}).get("best_san") or best_move(board, elo=self.elo)
        recent = " ".join(self.moves[-8:]) or "(none yet)"
        full_pgn = self.pgn()
        bot_side, human_side = self.bot_side, self.human_side

        if board.is_game_over():
            turn_line = "The game is over."
        elif self.bot_to_move():
            turn_line = f"It is YOUR move ({bot_side}) — play now."
        else:
            turn_line = f"It is {human_side}'s move (the other player) — wait, do not move."

        if info:
            flip = 1 if self.bot_color == WHITE else -1
            my_cp = None if info.get("score_cp") is None else info["score_cp"] * flip
            my_mate = None if info.get("mate") is None else info["mate"] * flip
            eval_line = (
                f"Stockfish {info.get('depth', 0)} plies deep: "
                f"{self._eval_text(my_cp, my_mate, 'you')}."
            )
            alternatives = [
                f"{entry['san']} "
                f"({self._eval_text(
                    None if entry.get('score_cp') is None else entry['score_cp'] * flip,
                    None if entry.get('mate') is None else entry['mate'] * flip,
                    'you')})"
                for entry in (info.get("lines") or [])[1:3]
                if entry.get("san")
            ]
            pv = (info.get("lines") or [{}])[0].get("pv") or []
            analysis_lines = (
                f"Engine best move for you: {info.get('best_san') or suggestion or 'game over'}\n"
                + (f"Other strong moves: {', '.join(alternatives)}\n" if alternatives else "")
                + (f"Expected continuation: {' '.join(pv[:6])}\n" if pv else "")
            )
        else:
            score = evaluate(board)  # built-in eval, side-to-move point of view
            my_score = score if self.bot_to_move() else -score
            eval_line = f"Built-in eval: {self._eval_text(my_score, None, 'you')}."
            analysis_lines = f"Engine best move for you: {suggestion or 'game over'}\n"

        return (
            "CHESS GAME IN THIS CHANNEL (the board and PGN below are the ONLY truth)\n"
            f"You are playing {bot_side}; the person you are talking to is {human_side} "
            f"(they play {human_side}). Your side's pieces are "
            f"{'white' if self.bot_color == WHITE else 'black'}.\n"
            f"{turn_line}\n"
            f"Strength: ~{self.elo} Elo — {engine_name()}.\n"
            f"{eval_line}\n"
            f"{analysis_lines}"
            f"FEN: {board.fen()}\n"
            f"{ascii_board}\n"
            f"{self.status_line()}\n"
            f"Full PGN so far:\n{full_pgn}\n"
            f"Your legal moves: {', '.join(self.legal_san())}\n"
            f"Recent moves: {recent}\n"
            "PLAYING RULES:\n"
            "- The position, material and move list above are the truth. Never invent pieces, "
            "captures, checks or moves that are not in the PGN.\n"
            "- You only ever move your own pieces, and only on your own turn.\n"
            "- Reply with exactly one legal move from the list, in SAN (e.g. Nf6, exd5, O-O), "
            "plus at most one short sentence of chat.\n"
            "- Play the engine's best move. If you ever disagree, the engine's move is what "
            "gets played, so just state it.\n"
            "- Never say 'wait', never self-correct mid-message, never describe a move you "
            "did not play. Commit to one move.\n"
            "- You may add real chess insight from the engine line (threats, tactics, plans).\n"
            "- This channel's game continues game to game: if asked for the moves or the PGN, "
            "quote the PGN above verbatim.\n"
        )

    def to_dict(self) -> dict:
        return {
            "fen": self.fen,
            "started": self.started,
            "moves": self.moves[-MAX_HALF_MOVES:],
            "headers": self.headers,
            "elo": self.elo,
            "bot_color": "white" if self.bot_color == WHITE else "black",
        }


def _moves_text(moves: List[str]) -> str:
    parts: List[str] = []
    number = 1
    index = 0
    while index < len(moves):
        white = moves[index]
        black = moves[index + 1] if index + 1 < len(moves) else ""
        inline = f"{number}. {white}" + (f" {black}" if black else "")
        parts.append(inline)
        number += 1
        index += 2
    return " ".join(parts)


class GameStore:
    """One chess game per channel, persisted so a restart keeps the position."""

    def __init__(self, path: Path, max_games: int = 50) -> None:
        self.path = path
        self.max_games = max_games
        self._games: Dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._games = {
                        str(k): v for k, v in raw.items() if isinstance(v, dict)
                    }
        except (OSError, ValueError):
            self._games = {}

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            trimmed = dict(list(self._games.items())[-self.max_games:])
            self.path.write_text(json.dumps(trimmed, indent=2), encoding="utf-8")
        except OSError:
            pass

    def get(self, channel_id: int) -> Optional[ChessGame]:
        entry = self._games.get(str(channel_id))
        if not entry:
            return None
        colour = entry.get("bot_color")
        bot_color = None
        if isinstance(colour, str) and colour:
            bot_color = WHITE if colour.lower().startswith("w") else BLACK
        game = ChessGame(
            entry.get("fen"),
            float(entry.get("started") or 0.0),
            entry.get("moves"),
            entry.get("headers"),
            int(entry.get("elo") or DEFAULT_ELO),
            bot_color=bot_color,
        )
        if game.board.is_game_over():
            return None
        return game

    def set_elo(self, channel_id: int, elo: int) -> int:
        """Change the bot's strength for a channel (keeps the game if any)."""
        elo = max(ELO_MIN, min(ELO_MAX, int(elo)))
        entry = self._games.get(str(channel_id))
        if entry is not None:
            entry["elo"] = elo
            self.save()
        return elo

    def start(
        self, channel_id: int, elo: int = DEFAULT_ELO, bot_color: Optional[int] = None
    ) -> ChessGame:
        game = ChessGame(elo=elo, bot_color=bot_color)
        game.set_bot_color(game.bot_color)
        self.put(channel_id, game)
        return game

    def put(self, channel_id: int, game: ChessGame) -> None:
        self._games[str(channel_id)] = game.to_dict()
        self.save()

    def drop(self, channel_id: int) -> None:
        self._games.pop(str(channel_id), None)
