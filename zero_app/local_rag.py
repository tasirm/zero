"""Zero-dependency offline Desktop RAG knowledge base backed by SQLite FTS5.

Inspired by rag_voice_ai_agent's retrieval tool + chunk citations — without requiring
MongoDB Atlas or an external vector DB. Supports indexing notes, Markdown, text, code,
and PDFs (if pypdf is installed) and returns ranked chunks with source citations.
"""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .config import CONFIG_DIR

DEFAULT_RAG_DB = CONFIG_DIR / "knowledge.db"
_CHUNK_CHARS = 700
_CHUNK_OVERLAP = 120


def _chunk_text(text: str, size: int = _CHUNK_CHARS, overlap: int = _CHUNK_OVERLAP) -> list[str]:
    clean = re.sub(r"\r\n?", "\n", (text or "")).strip()
    if not clean:
        return []
    if len(clean) <= size:
        return [clean]
    chunks: list[str] = []
    start = 0
    step = max(120, size - overlap)
    while start < len(clean):
        part = clean[start: start + size].strip()
        if part:
            chunks.append(part)
        if start + size >= len(clean):
            break
        start += step
    return chunks


def _extract_file_text(path: Path) -> str:
    suf = path.suffix.lower()
    if suf == ".pdf":
        try:
            from pypdf import PdfReader  # type: ignore

            reader = PdfReader(str(path))
            return "\n".join((p.extract_text() or "") for p in reader.pages[:80])
        except Exception:
            return ""
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""


class LocalRAGStore:
    """Offline SQLite FTS5 retrieval store with chunk metadata & citation scores."""

    def __init__(self, db_path: Path = DEFAULT_RAG_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self):
        con = sqlite3.connect(str(self.db_path))
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def _init_db(self) -> None:
        with self._connect() as con:
            con.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
                    source,
                    chunk_index UNINDEXED,
                    content,
                    updated_ts UNINDEXED
                )
                """
            )
            con.commit()

    def index_text(self, source: str, text: str) -> int:
        parts = _chunk_text(text)
        now = time.time()
        with self._connect() as con:
            con.execute("DELETE FROM chunks WHERE source = ?", (source,))
            con.executemany(
                "INSERT INTO chunks (source, chunk_index, content, updated_ts) VALUES (?, ?, ?, ?)",
                [(source, i, part, now) for i, part in enumerate(parts)],
            )
            con.commit()
        return len(parts)

    def index_folder(
        self,
        folder: Path,
        extensions: tuple[str, ...] = (".txt", ".md", ".pdf", ".json", ".csv"),
        max_files: int = 120,
    ) -> tuple[int, int]:
        """Index supported files in folder. Returns (files_indexed, chunks_indexed)."""
        root = Path(folder)
        if not root.exists() or not root.is_dir():
            return 0, 0
        files_done = 0
        chunks_done = 0
        for p in root.rglob("*"):
            if files_done >= max_files:
                break
            if not p.is_file() or p.suffix.lower() not in extensions:
                continue
            if p.stat().st_size > 2 * 1024 * 1024:
                continue
            txt = _extract_file_text(p)
            if txt.strip():
                chunks_done += self.index_text(str(p), txt)
                files_done += 1
        return files_done, chunks_done

    def search(self, query: str, k: int = 4) -> list[dict[str, Any]]:
        """Return top-k matching chunks ranked by BM25 with source citations."""
        tokens = [t for t in re.findall(r"[A-Za-z0-9\u0900-\u097f]{2,}", query or "")][:8]
        if not tokens:
            return []
        fts_query = " OR ".join(f'"{t}"' for t in tokens)
        with self._connect() as con:
            try:
                rows = con.execute(
                    """
                    SELECT source, chunk_index, content, bm25(chunks) AS score
                    FROM chunks
                    WHERE chunks MATCH ?
                    ORDER BY score
                    LIMIT ?
                    """,
                    (fts_query, max(1, int(k))),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
        return [
            {
                "chunk_id": f"{Path(r[0]).name}#{r[1]}",
                "source": str(r[0]),
                "chunk_index": int(r[1]),
                "text": str(r[2]),
                "score": round(float(-r[3]), 3),
            }
            for r in rows
        ]

    def stats(self) -> dict[str, int]:
        with self._connect() as con:
            row = con.execute("SELECT COUNT(*), COUNT(DISTINCT source) FROM chunks").fetchone()
        return {"chunks": int(row[0] or 0), "sources": int(row[1] or 0)}
