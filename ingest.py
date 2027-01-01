"""Build the search index from your PDFs.

    python ingest.py                       # index everything in data/pdfs/
    python ingest.py --search "fever with joint pain"
    python ingest.py --search "paracetamol" --collection medicines
"""
import argparse

import config
from knowledge_base import KnowledgeBase


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf-dir", default=str(config.PDF_DIR))
    ap.add_argument("--search", help="test a query against an existing index")
    ap.add_argument("--collection", default=None)
    ap.add_argument("-k", type=int, default=5)
    args = ap.parse_args()

    kb = KnowledgeBase()
    if args.search:
        if not kb.load():
            raise SystemExit("No index found. Run `python ingest.py` first.")
        for r in kb.search(args.search, k=args.k, collection=args.collection):
            print(f"\n[{r['score']}] {r['collection']} | {r['source']} p.{r['page']}\n{r['text'][:400]}...")
        return

    print(f"Indexing PDFs in {args.pdf_dir} ...")
    report = kb.build(args.pdf_dir)
    for r in report:
        if "error" in r:
            print(f"  ✗ {r['file']}: {r['error']}")
            continue
        warn = f"  ⚠ {r['pages_without_text']} pages had no text (scanned? needs OCR)" if r["pages_without_text"] else ""
        print(f"  ✓ [{r['collection']}] {r['file']}: {r['pages']} pages -> {r['chunks']} chunks{warn}")
    print(f"\nDone: {len(kb.chunks)} chunks in collections {kb.collections}. Index saved to {config.INDEX_DIR}")
    missing = {config.DISEASE_COLLECTION, config.MEDICINE_COLLECTION} - set(kb.collections)
    if missing:
        print(f"Note: no PDFs found for collection(s) {sorted(missing)} - check folder names in data/pdfs/.")


if __name__ == "__main__":
    main()
