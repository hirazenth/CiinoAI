"""Stockfish UCI driver: one long-lived process, Elo-limited strength, analysis.

Stockfish is what makes the chess bot actually strong (~3000 Elo instead of the
hand-written alpha-beta that played like 600). The binary lives in
`bin/stockfish` (built from source) or is found via $STOCKFISH_PATH / $PATH.

`analyse()` is the only entry point the rest of the bot needs: it returns the
best move plus the top lines, converted to SAN, with scores normalised to
White's point of view.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import chess

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent

SF_ELO_MIN = 1320  # Stockfish's UCI_Elo floor; below that we use Skill Level
SF_ELO_MAX = 3190
DEFAULT_MOVETIME_MS = int(float(os.getenv("CHESS_TIME", "1.5")) * 1000)
THREADS = int(os.getenv("CHESS_THREADS", "4"))
HASH_MB = int(os.getenv("CHESS_HASH", "128"))


def path() -> Optional[str]:
    """Where the Stockfish binary is, or None when it is not installed."""
    for candidate in (
        os.getenv("STOCKFISH_PATH"),
        shutil.which("stockfish"),
        str(BASE_DIR / "bin" / "stockfish"),
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def available() -> bool:
    return path() is not None


def _san_pv(board: chess.Board, uci_moves: List[str], limit: int = 8) -> List[str]:
    """UCI principal variation → SAN, stopping at anything illegal."""
    copy = board.copy(stack=False)
    out: List[str] = []
    for uci in uci_moves[:limit]:
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            break
        if move not in copy.legal_moves:
            break
        out.append(copy.san(move))
        copy.push(move)
    return out


def _parse_info(line: str) -> Optional[Dict[str, Any]]:
    """`info depth 14 ... multipv 1 score cp 34 nodes 12 pv e2e4 e7e5` → dict."""
    parts = line.split()
    if " pv " not in f" {line} " or " multipv " not in f" {line} ":
        return None
    if "lowerbound" in parts or "upperbound" in parts:
        return None  # provisional aspiration fail — not a real score yet
    try:
        index = parts.index("multipv") + 1
        multipv = int(parts[index])
    except (ValueError, IndexError):
        multipv = 1
    depth = 0
    if "depth" in parts:
        try:
            depth = int(parts[parts.index("depth") + 1])
        except (ValueError, IndexError):
            depth = 0
    score_cp: Optional[int] = None
    mate: Optional[int] = None
    if "score" in parts:
        kind = parts[parts.index("score") + 1] if "score" in parts else ""
        try:
            value = int(parts[parts.index("score") + 2])
        except (ValueError, IndexError):
            value = 0
        if kind == "cp":
            score_cp = value
        elif kind == "mate":
            mate = value
    pv = parts[parts.index("pv") + 1 :] if "pv" in parts else []
    return {
        "multipv": multipv,
        "depth": depth,
        "score_cp": score_cp,
        "mate": mate,
        "pv_uci": pv,
    }


class Engine:
    """A persistent Stockfish process, safe to call from any thread."""

    def __init__(self, binary: Optional[str] = None) -> None:
        self.binary = binary or path() or ""
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._options: Dict[str, str] = {}
        self._cache: Dict[tuple, Dict[str, Any]] = {}
        self._name = "Stockfish"

    # ── process ──────────────────────────────────────────────────────
    @property
    def name(self) -> str:
        return self._name

    def _send(self, line: str) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(line + "\n")
        self._proc.stdin.flush()

    def _set(self, name: str, value: str) -> None:
        if self._options.get(name) == value:
            return
        self._options[name] = value
        self._send(f"setoption name {name} value {value}")

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        self._options.clear()
        if proc is not None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def _start(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        if not self.binary:
            return False
        self._proc = None
        self._options.clear()
        try:
            self._proc = subprocess.Popen(  # noqa: S603
                [self.binary],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            log.warning("stockfish could not start: %s", exc)
            return False
        self._send("uci")
        for raw in self._proc.stdout or []:
            line = raw.strip()
            if line.startswith("id name"):
                self._name = line[7:].strip() or self._name
            if line == "uciok":
                break
        else:
            self._kill()
            return False
        self._set("Threads", str(THREADS))
        self._set("Hash", str(HASH_MB))
        self._set("MultiPV", "1")
        self._set("UCI_LimitStrength", "false")
        log.info("♟ engine ready: %s (%s)", self._name, self.binary)
        return True

    def close(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._send("quit")
                except Exception:  # noqa: BLE001
                    pass
            self._kill()

    # ── strength ─────────────────────────────────────────────────────
    def _apply_strength(self, elo: int) -> None:
        elo = int(elo)
        if elo >= SF_ELO_MIN:
            self._set("UCI_LimitStrength", "true")
            self._set("UCI_Elo", str(min(SF_ELO_MAX, elo)))
            self._set("Skill Level", "20")
        else:
            # Below Stockfish's Elo floor: weakest skill level, shallower play.
            skill = max(0, min(12, elo * 12 // SF_ELO_MIN))
            self._set("UCI_LimitStrength", "false")
            self._set("Skill Level", str(skill))

    def _movetime(self, elo: int, movetime_ms: int) -> int:
        if elo >= SF_ELO_MIN:
            return movetime_ms
        # weak levels think briefly — a 600 doesn't burn 1.5 s per move
        return max(120, int(movetime_ms * max(0.1, elo / SF_ELO_MIN)))

    # ── analysis ─────────────────────────────────────────────────────
    def analyse(
        self,
        board: chess.Board,
        elo: int = 3000,
        movetime_ms: int = DEFAULT_MOVETIME_MS,
        multipv: int = 3,
    ) -> Optional[Dict[str, Any]]:
        """Best move + top lines for `board` at roughly `elo` strength."""
        if board.is_game_over():
            return None
        elo = max(100, min(SF_ELO_MAX, int(elo or 3000)))
        movetime = self._movetime(elo, int(movetime_ms))
        key = (board.fen(), elo, movetime, multipv)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                return cached
            if not self._start():
                return None
            result = self._go(board, elo, movetime, multipv)
            if result is not None:
                self._cache[key] = result
                if len(self._cache) > 8:  # small LRU: a move analyses 2 positions
                    self._cache.pop(next(iter(self._cache)))
            return result

    def _go(
        self, board: chess.Board, elo: int, movetime: int, multipv: int
    ) -> Optional[Dict[str, Any]]:
        assert self._proc is not None and self._proc.stdout is not None
        self._apply_strength(elo)
        self._set("MultiPV", str(min(5, max(1, multipv))))
        self._send(f"position fen {board.fen()}")
        self._send(f"go movetime {movetime}")

        # A dead/hung engine must never freeze a Discord message.
        watchdog = threading.Timer(movetime / 1000.0 + 8.0, self._kill)
        watchdog.daemon = True
        watchdog.start()

        started = time.monotonic()
        # Stockfish emits one info block per depth; keep them apart so the
        # final ranking is never a mix of scores from different depths.
        by_depth: Dict[int, Dict[int, Dict[str, Any]]] = {}
        best_uci = ""
        try:
            for raw in self._proc.stdout:
                line = raw.strip()
                if line.startswith("info"):
                    parsed = _parse_info(line)
                    if parsed:
                        depth_key = parsed["depth"] or 0
                        by_depth.setdefault(depth_key, {})[parsed["multipv"]] = parsed
                elif line.startswith("bestmove"):
                    parts = line.split()
                    best_uci = parts[1] if len(parts) > 1 else ""
                    break
        finally:
            watchdog.cancel()
        if self._proc is None or self._proc.poll() is not None:
            return None

        elapsed = int((time.monotonic() - started) * 1000)
        white_point_of_view = 1 if board.turn == chess.WHITE else -1

        # Use one complete iteration only — scores from different depths are
        # not comparable. Preference: the deepest block that has all lines.
        picked: Dict[int, Dict[str, Any]] = {}
        if by_depth:
            wanted = max(1, multipv)
            complete = [d for d, block in by_depth.items() if len(block) >= wanted]
            depth_key = max(complete) if complete else max(
                by_depth, key=lambda d: (len(by_depth[d]), d)
            )
            picked = by_depth[depth_key]

        ranked: List[Dict[str, Any]] = []
        for index in sorted(picked)[: max(1, multipv)]:
            entry = picked[index]
            score = entry.get("score_cp")
            mate = entry.get("mate")
            pv_san = _san_pv(board, entry.get("pv_uci") or [])
            ranked.append(
                {
                    "index": index,
                    "depth": entry.get("depth") or 0,
                    "san": pv_san[0] if pv_san else "",
                    "uci": (entry.get("pv_uci") or [""])[0],
                    "pv": pv_san,
                    "score_cp": None if score is None else score * white_point_of_view,
                    "mate": None if mate is None else mate * white_point_of_view,
                }
            )

        best_san = ""
        best_uci_move = chess.Move.from_uci(best_uci) if best_uci else None
        if best_uci_move is not None and best_uci_move in board.legal_moves:
            best_san = board.san(best_uci_move)

        # Sort the block by score; the engine's own `bestmove` is still the move
        # that gets played (with UCI_LimitStrength it can deliberately differ).
        ranked.sort(
            key=lambda entry: -(
                entry.get("score_cp") if entry.get("score_cp") is not None else -9999
            )
        )
        seen = set()
        unique: List[Dict[str, Any]] = []
        for entry in ranked:
            if entry.get("san") and entry["san"] not in seen:
                seen.add(entry["san"])
                unique.append(entry)
        ranked = unique

        if not best_san:
            # No info line survived (or the engine was cut short): still have a move.
            if best_uci_move is None or best_uci_move not in board.legal_moves:
                return None
        best_line = ranked[0] if ranked else {}
        if best_san and best_line.get("san") != best_san:
            # MultiPV ordering can disagree with bestmove after a late re-search.
            for entry in ranked:
                if entry.get("san") == best_san:
                    best_line = entry
                    break
            else:
                best_line = {
                    "san": best_san,
                    "pv": [best_san] + (best_line.get("pv") or [])[1:],
                    "score_cp": best_line.get("score_cp"),
                    "mate": best_line.get("mate"),
                    "depth": best_line.get("depth", 0),
                }
        return {
            "best_uci": best_uci,
            "best_san": best_san,
            "score_cp": best_line.get("score_cp"),
            "mate": best_line.get("mate"),
            "depth": best_line.get("depth", 0),
            "lines": ranked,
            "elo": elo,
            "movetime_ms": movetime,
            "wall_ms": elapsed,
            "engine": self._name,
        }


_SHARED: Optional[Engine] = None
_SHARED_LOCK = threading.Lock()


def engine() -> Engine:
    global _SHARED
    with _SHARED_LOCK:
        if _SHARED is None:
            _SHARED = Engine()
        return _SHARED


def analyse(
    board: chess.Board,
    elo: int = 3000,
    movetime_ms: int = DEFAULT_MOVETIME_MS,
    multipv: int = 3,
) -> Optional[Dict[str, Any]]:
    """Analyse with the shared engine; None when Stockfish is unavailable."""
    if not available():
        return None
    try:
        return engine().analyse(board, elo=elo, movetime_ms=movetime_ms, multipv=multipv)
    except Exception as exc:  # noqa: BLE001 - never take the bot down over chess
        log.warning("stockfish analysis failed: %s", exc)
        return None
