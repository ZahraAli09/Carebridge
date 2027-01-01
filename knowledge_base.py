"""PDF knowledge base: extraction -> chunking -> embeddings -> hybrid (semantic + keyword) search.

Each sub-folder of data/pdfs/ becomes a "collection", e.g.
    data/pdfs/icmr/*.pdf       -> collection "icmr"      (disease guidelines)
    data/pdfs/medicines/*.pdf  -> collection "medicines" (drug names / formulary)
"""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

import numpy as np
from pypdf import PdfReader

import config

WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9\-]{2,}")
STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "have", "has", "are", "was", "not", "but",
    "patient", "days", "since", "also", "any", "pain", "years", "year", "old", "male", "female",
    "medicine", "drug", "treatment", "none",
}


def clean_text(t: str) -> str:
    t = unicodedata.normalize("NFKC", t)    # "ﬁ" -> "fi", full-width chars -> normal
    t = t.replace("\x00", " ")
    t = re.sub(r"-\n(\w)", r"\1", t)        # join hyphenated line breaks
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{2,}", "\n", t)
    return t.strip()


def chunk_text(text: str, size: int = config.CHUNK_WORDS, overlap: int = config.CHUNK_OVERLAP) -> list[str]:
    words = text.split()
    if not words:
        return []
    step = max(1, size - overlap)
    chunks = []
    for i in range(0, len(words), step):
        chunks.append(" ".join(words[i:i + size]))
        if i + size >= len(words):
            break
    return chunks


class IngestError(RuntimeError):
    """Raised when nothing could be indexed; carries the per-file report so the user sees why."""
    def __init__(self, message: str, report: list[dict]):
        super().__init__(message)
        self.report = report


class KnowledgeBase:
    def __init__(self, index_dir: Path = config.INDEX_DIR, model_name: str = config.EMBED_MODEL):
        self.index_dir = Path(index_dir)
        self.model_name = model_name
        self.chunks: list[dict] = []
        self.embeddings: np.ndarray | None = None
        self._model = None

    # ---------- embeddings ----------
    # fastembed (default) runs the same model through ONNX Runtime: no PyTorch, far less memory,
    # so it fits small free servers. sentence-transformers is used only if fastembed isn't installed.
    @property
    def model(self):
        if self._model is None:
            backend = config.EMBED_BACKEND
            if backend == "fastembed":
                try:
                    from fastembed import TextEmbedding
                    self._model = ("fastembed", TextEmbedding(model_name=self.model_name))
                except ImportError:
                    print("[kb] fastembed not installed; falling back to sentence-transformers")
                    backend = "sentence-transformers"
            if backend == "sentence-transformers":
                from sentence_transformers import SentenceTransformer
                self._model = ("sentence-transformers", SentenceTransformer(self.model_name))
        return self._model

    def embed(self, texts: list[str]) -> np.ndarray:
        kind, m = self.model
        if kind == "fastembed":
            vecs = np.asarray(list(m.embed(texts, batch_size=32)), dtype=np.float32)
        else:
            vecs = np.asarray(m.encode(texts, batch_size=32, show_progress_bar=len(texts) > 64), dtype=np.float32)
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        return vecs / np.maximum(norms, 1e-9)      # unit length, so dot product = cosine similarity

    # ---------- build / load ----------
    def build(self, pdf_dir: Path = config.PDF_DIR) -> list[dict]:
        pdf_dir = Path(pdf_dir)
        if not pdf_dir.exists():
            raise IngestError(f"Folder not found: {pdf_dir}", [])
        pdfs = sorted(p for p in pdf_dir.rglob("*") if p.suffix.lower() == ".pdf")
        if not pdfs:
            raise IngestError(
                f"No PDF files found in {pdf_dir}.\n"
                f"Put them in {pdf_dir / config.DISEASE_COLLECTION} and {pdf_dir / config.MEDICINE_COLLECTION}, "
                "then run `python ingest.py` again.", [])
        chunks, report = [], []
        for pdf in pdfs:
            rel = pdf.relative_to(pdf_dir)
            collection = rel.parts[0] if len(rel.parts) > 1 else "general"
            try:
                reader = PdfReader(str(pdf))
            except Exception as e:
                report.append({"file": str(rel), "error": str(e)})
                continue
            n_chunks, empty = 0, 0
            for pno, page in enumerate(reader.pages, start=1):
                try:
                    text = clean_text(page.extract_text() or "")
                except Exception:
                    text = ""
                if len(text) < 30:
                    empty += 1
                    continue
                for piece in chunk_text(text):
                    chunks.append({"id": len(chunks), "collection": collection, "source": pdf.name,
                                   "page": pno, "text": piece})
                    n_chunks += 1
            report.append({"file": str(rel), "collection": collection, "pages": len(reader.pages),
                           "chunks": n_chunks, "pages_without_text": empty})
        if not chunks:
            raise IngestError(
                f"Found {len(pdfs)} PDF(s) but could not read any text from them.\n"
                "They are probably scanned images (photos of pages) rather than text PDFs. "
                "Quick test: open one and try to select/copy a sentence - if you can't, it's scanned "
                "and needs OCR first (see README).", report)
        emb = self.embed([c["text"] for c in chunks])
        self.index_dir.mkdir(parents=True, exist_ok=True)
        np.save(self.index_dir / "embeddings.npy", emb)
        (self.index_dir / "chunks.json").write_text(json.dumps(chunks, ensure_ascii=False), encoding="utf-8")
        (self.index_dir / "meta.json").write_text(
            json.dumps({"embed_model": self.model_name, "embed_backend": config.EMBED_BACKEND, "files": report},
                       indent=2), encoding="utf-8")
        self.chunks, self.embeddings = chunks, emb
        return report

    def load(self) -> bool:
        emb_path, chunk_path = self.index_dir / "embeddings.npy", self.index_dir / "chunks.json"
        if not (emb_path.exists() and chunk_path.exists()):
            return False
        self.embeddings = np.load(emb_path)
        self.chunks = json.loads(chunk_path.read_text(encoding="utf-8"))
        meta_path = self.index_dir / "meta.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            built_with = meta.get("embed_backend", "sentence-transformers")
            if built_with != config.EMBED_BACKEND:
                print(f"[warn] index built with {built_with}, now using {config.EMBED_BACKEND}. "
                      "Re-run `python ingest.py` for the best search results.")
            if meta.get("embed_model") != self.model_name:
                print(f"[warn] index built with {meta.get('embed_model')}, now using {self.model_name}. "
                      "Re-run `python ingest.py`.")
        return True

    def warm_up(self) -> None:
        """Load the embedding model now, so the first patient doesn't wait for it."""
        if self.ready:
            self.embed(["warm up"])

    @property
    def ready(self) -> bool:
        return self.embeddings is not None and len(self.chunks) > 0

    @property
    def collections(self) -> list[str]:
        return sorted({c["collection"] for c in self.chunks})

    # ---------- search ----------
    def search(self, query: str, k: int = 6, collection: str | None = None, min_score: float = 0.15,
               qvec: np.ndarray | None = None) -> list[dict]:
        """Semantic search with a small keyword-overlap boost (helps exact drug/disease names)."""
        if not self.ready or not query.strip():
            return []
        idxs = np.arange(len(self.chunks))
        if collection:
            idxs = np.array([i for i, c in enumerate(self.chunks) if c["collection"] == collection], dtype=int)
            if idxs.size == 0:
                return []
        q = qvec if qvec is not None else self.embed([query])[0]
        sims = self.embeddings[idxs] @ q
        top = idxs[np.argsort(-sims)[: max(k * 8, 40)]]
        terms = {w.lower() for w in WORD_RE.findall(query)} - STOPWORDS
        results, seen = [], set()
        for i in top:
            c = self.chunks[int(i)]
            score = float(self.embeddings[int(i)] @ q)
            if terms:
                low = c["text"].lower()
                score += 0.15 * sum(t in low for t in terms) / len(terms)
            sig = re.sub(r"\W+", "", c["text"].lower())[:300]   # same passage in two PDFs -> keep one
            if score >= min_score and sig not in seen:
                seen.add(sig)
                results.append({**c, "score": round(score, 3)})
        results.sort(key=lambda r: -r["score"])
        return results[:k]

    def exact_lookup(self, term: str, collection: str | None = None, max_hits: int = 2) -> list[dict]:
        """Whole-word, case-insensitive lookup - used to verify a medicine exists in your medicines PDFs."""
        term = term.strip()
        if len(term) < 3:
            return []
        pat = re.compile(r"\b" + re.escape(term) + r"\b", re.I)
        hits = []
        for c in self.chunks:
            if collection and c["collection"] != collection:
                continue
            m = pat.search(c["text"])
            if m:
                s, e = max(0, m.start() - 200), min(len(c["text"]), m.end() + 300)
                hits.append({**c, "text": c["text"][s:e], "score": 1.0})
                if len(hits) >= max_hits:
                    break
        return hits