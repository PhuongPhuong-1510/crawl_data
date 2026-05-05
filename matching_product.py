import os

# Tự động lấy thư mục hiện tại của file code
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Tự động tạo đường dẫn đến folder models trong dự án
MODELS_DIR = os.path.join(BASE_DIR, "models")

# Ép lưu Model AI vào folder này
os.environ['HF_HOME'] = MODELS_DIR
os.environ['SENTENCE_TRANSFORMERS_HOME'] = MODELS_DIR
os.environ['HF_HUB_DISABLE_SYMLINKS_WARNING'] = '1' # Tránh lỗi phân mảnh ổ cứng trên Windows
import json
import re
import unicodedata
import time
import numpy as np

# ─── CONFIG ────────────────────────────────────────────────────

MODEL_NAME    = "BAAI/bge-m3"          # best multilingual embedding model
CACHE_EMB     = "embeddings_cache.npy"
CACHE_META    = "embeddings_meta.json"
OUTPUT_FILE   = "pricehawk_v4.json"

CFG = {
    # Ngưỡng cosine similarity:
    # >= CONFIRM  → cùng sản phẩm
    # <  CONFIRM  → khác sản phẩm
    # Calibration dựa trên BGE-M3:
    #   Cùng SP khác tên:   0.82 – 0.96
    #   Khác loại cùng brand: 0.65 – 0.80
    "COSINE_CONFIRM": 0.82,

    # Hard filter
    "MAX_PRICE_RATIO": 3.5,

    # Regex
    "VOL_RE":   re.compile(r'(\d+(?:\.\d+)?)\s*(ml|gr?|oz|l(?!b))\b', re.I),
    "COUNT_RE": re.compile(r'(\d+)\s*(tờ|miếng|viên|cái|gói|hộp|tuýp|chai)\b', re.I),
    "COMBO_RE": re.compile(r'\b(combo|bộ đôi|bộ 2|set \d|pack \d|\dx\d)\b', re.I),
    "HSD_RE":   re.compile(r'\[hsd|hsd\s+\d', re.I),
    "ARTIFACT": re.compile(r'node\s+crawl_\w+\.js', re.I),
}

SOURCE_FILES = {
    "cocolux":  {"file": "cocolux_full_data.json",  "label": "Cocolux",  "fmt": "brand_dict"},
    "guardian": {"file": "guardian_full_data.json", "label": "Guardian", "fmt": "brand_array"},
    "hasaki":   {"file": "hasaki_full_data.json",   "label": "Hasaki",   "fmt": "brand_dict"},
    "tiki":     {"file": "tiki_full_data.json",      "label": "Tiki",    "fmt": "brand_array"},
    "watsons":  {"file": "watsons_full_data.json",  "label": "Watsons",  "fmt": "brand_dict"},
}

# Thứ tự ưu tiên chọn tên đại diện
PRIORITY = ["tiki", "guardian", "hasaki", "cocolux", "watsons"]

# ─── TEXT UTILS ────────────────────────────────────────────────

def slug_brand(b: str) -> str:
    """Chuẩn hóa brand để so sánh: 'La Roche-Posay' == 'la-roche-posay' == 'larocheposay'"""
    s = unicodedata.normalize("NFD", (b or "").lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]", "", s)

def extract_vol(name: str) -> str | None:
    m = CFG["VOL_RE"].search(name or "")
    if not m:
        return None
    unit = m.group(2).lower().replace("gr", "g")
    return f"{float(m.group(1))}{unit}"

def extract_count(name: str) -> str | None:
    m = CFG["COUNT_RE"].search(name or "")
    return f"{m.group(1)}{m.group(2).lower()}" if m else None

def product_type(name: str) -> str:
    l = (name or "").lower()
    if CFG["COMBO_RE"].search(l): return "combo"
    if CFG["HSD_RE"].search(l):   return "hsd"
    return "normal"

def embed_name(name: str, brand: str) -> str:
    """
    Tạo chuỗi đầu vào cho embedding.
    Giữ nguyên ngôn ngữ gốc (tiếng Việt / Anh / Nhật) để BGE-M3
    hiểu đúng ngữ nghĩa — không bỏ dấu, không lowercase.
    Chỉ làm sạch artifacts và brand prefix lặp.
    """
    s = CFG["ARTIFACT"].sub("", name or "")
    # Xóa brand prefix lặp ở đầu (Watsons habit: "ACNES Kem Chấm Mụn Acnes...")
    if brand:
        s = re.sub(r"^\s*" + re.escape(brand) + r"\s+", "", s, flags=re.I)
    return s.strip()

# ─── LOAD DATA ─────────────────────────────────────────────────

def load_pool():
    pool = []
    for src_key, meta in SOURCE_FILES.items():
        fpath = meta["file"]
        if not os.path.exists(fpath):
            print(f"⚠️  Không tìm thấy: {fpath}")
            continue

        data = json.load(open(fpath, encoding="utf-8"))
        entries = []

        if meta["fmt"] == "brand_dict":
            for bn, bd in data.get("brands", {}).items():
                for p in bd.get("products", []):
                    entries.append((p, bn.replace("-", " ")))
        else:
            for be in data:
                bn = be.get("brand", "").replace("-", " ")
                for p in be.get("items", []):
                    entries.append((p, bn))

        for p, brand in entries:
            name = p.get("name") or ""
            pool.append({
                "original_name": name,
                "embed_text":    embed_name(name, brand),
                "brand":         brand,
                "brand_slug":    slug_brand(brand),
                "price":         p.get("price"),
                "vol":           extract_vol(name),
                "count":         extract_count(name),
                "type":          product_type(name),
                "barcode":       p.get("sku") or p.get("product_code"),
                "url":           p.get("url") or "",
                "source":        src_key,
                "label":         meta["label"],
            })

        print(f"  ✅ {meta['label']:10s}: {len(entries):4d} sản phẩm")

    return pool

# ─── EMBEDDING ─────────────────────────────────────────────────

def compute_or_load_embeddings(pool, model):
    texts     = [p["embed_text"] for p in pool]
    cache_key = str(len(texts)) + "|" + "|".join(t[:30] for t in texts[:5])

    # Load cache nếu khớp
    if os.path.exists(CACHE_EMB) and os.path.exists(CACHE_META):
        meta = json.load(open(CACHE_META))
        if meta.get("key") == cache_key and meta.get("model") == MODEL_NAME:
            print(f"  💾 Dùng embedding cache ({CACHE_EMB})")
            return np.load(CACHE_EMB)

    print(f"  🔄 Tính embeddings cho {len(texts)} sản phẩm (lần đầu ~20–60s)…")
    t0   = time.time()
    embs = model.encode(
        texts,
        normalize_embeddings=True,   # chuẩn hóa để dùng dot product = cosine
        batch_size=64,
        show_progress_bar=True,
    )
    print(f"  ⏱  Xong trong {time.time()-t0:.1f}s")

    np.save(CACHE_EMB, embs)
    json.dump({"key": cache_key, "model": MODEL_NAME, "n": len(texts)},
              open(CACHE_META, "w"))
    print(f"  💾 Đã lưu cache → {CACHE_EMB}")
    return embs

# ─── HARD FILTER ───────────────────────────────────────────────

def hard_filter(a, b) -> bool:
    """Loại nhanh những cặp chắc chắn sai — không cần embedding"""
    if a["brand_slug"] != b["brand_slug"]:               return False
    if a["source"]     == b["source"]:                   return False
    if a["type"]       != b["type"]:                     return False
    if a["vol"]  and b["vol"]   and a["vol"]   != b["vol"]:   return False
    if a["count"] and b["count"] and a["count"] != b["count"]: return False
    if a["price"] and b["price"]:
        lo, hi = min(a["price"], b["price"]), max(a["price"], b["price"])
        if hi / lo > CFG["MAX_PRICE_RATIO"]:             return False
    return True

# ─── UNION FIND ────────────────────────────────────────────────

class UnionFind:
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, x):
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, x, y):
        px, py = self.find(x), self.find(y)
        if px != py:
            self.p[py] = px

# ─── MAIN ──────────────────────────────────────────────────────

def main():
    print("🦅 PriceHawk v4 — BGE-M3 Semantic Matching")
    print("=" * 55)

    # 1. Load
    print("\n📦 Loading products…")
    pool = load_pool()
    print(f"   Total: {len(pool)} sản phẩm\n")

    # 2. Load model
    print(f"🤖 Loading model: {MODEL_NAME}")
    print("   (Lần đầu tải ~1.2GB, lần sau dùng cache local)\n")
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL_NAME)

    # 3. Compute embeddings
    print("⚡ Computing embeddings…")
    embs = compute_or_load_embeddings(pool, model)
    print()

    # 4. Group by brand
    brand_groups: dict[str, list[int]] = {}
    for i, p in enumerate(pool):
        brand_groups.setdefault(p["brand_slug"], []).append(i)

    # 5. Match
    print("🔗 Matching…")
    uf            = UnionFind(len(pool))
    total_checked = 0
    confirmed     = 0

    for indices in brand_groups.values():
        n = len(indices)
        if n < 2:
            continue

        # Lấy embedding của nhóm này
        group_embs = embs[indices]  # shape (n, dim)

        # Cosine similarity matrix (dot product vì đã normalize)
        sim_matrix = group_embs @ group_embs.T  # (n, n)

        for ii in range(n):
            i = indices[ii]
            for jj in range(ii + 1, n):
                j = indices[jj]

                if not hard_filter(pool[i], pool[j]):
                    continue

                total_checked += 1

                # Barcode exact match → force merge
                if (pool[i]["barcode"] and pool[j]["barcode"]
                        and pool[i]["barcode"] == pool[j]["barcode"]):
                    uf.union(i, j)
                    confirmed += 1
                    continue

                score = float(sim_matrix[ii, jj])
                if score >= CFG["COSINE_CONFIRM"]:
                    uf.union(i, j)
                    confirmed += 1

    print(f"   Checked:   {total_checked:,} cặp (sau hard filter)")
    print(f"   Confirmed: {confirmed:,} cặp match\n")

    # 6. Build clusters
    cluster_map: dict[int, list[int]] = {}
    for i in range(len(pool)):
        root = uf.find(i)
        cluster_map.setdefault(root, []).append(i)

    # 7. Post-process: dedup same source, pick best representative
    masters = []
    for indices in cluster_map.values():
        by_source: dict[str, list[int]] = {}
        for idx in indices:
            by_source.setdefault(pool[idx]["source"], []).append(idx)

        kept = []
        for src, idx_list in by_source.items():
            if len(idx_list) == 1:
                kept.append(idx_list[0])
            else:
                # Giữ giá thấp nhất từ mỗi nguồn
                idx_list.sort(key=lambda x: pool[x]["price"] or 999_999)
                kept.append(idx_list[0])

        listings = sorted(kept, key=lambda x: PRIORITY.index(pool[x]["source"])
                          if pool[x]["source"] in PRIORITY else 99)
        rep = pool[listings[0]]

        masters.append({
            "master_product_suggestion": {
                "name":         rep["original_name"],
                "brand_name":   rep["brand"],
                "volume":       rep["vol"],
                "count_unit":   rep["count"],
                "product_type": rep["type"],
            },
            "match_count": len(listings),
            "platforms":   [pool[i]["label"] for i in listings],
            "listings": [
                {
                    "platform_name": pool[i]["label"],
                    "price":         pool[i]["price"],
                    "url":           pool[i]["url"],
                    "product_name":  pool[i]["original_name"],
                }
                for i in listings
            ],
        })

    # Sắp theo số nguồn (nhiều nhất lên đầu)
    masters.sort(key=lambda m: m["match_count"], reverse=True)

    multi  = [m for m in masters if m["match_count"] > 1]
    single = [m for m in masters if m["match_count"] == 1]

    # 8. Write output
    output = {
        "generated_at":     __import__("datetime").datetime.now().isoformat(),
        "algorithm":        f"bge-m3-cosine-{CFG['COSINE_CONFIRM']}",
        "model":            MODEL_NAME,
        "stats": {
            "total_pool":        len(pool),
            "pairs_checked":     total_checked,
            "pairs_confirmed":   confirmed,
            "matched_products":  len(multi),
            "unmatched_products": len(single),
            "total_clusters":    len(masters),
        },
        "products": masters,
    }

    json.dump(output, open(OUTPUT_FILE, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)

    print("=" * 55)
    print(f"📊 Kết quả:")
    print(f"   Matched (2+ nguồn):  {len(multi)}")
    print(f"   Unmatched (1 nguồn): {len(single)}")
    print(f"   Tổng clusters:       {len(masters)}")
    print(f"💾 Output:  {OUTPUT_FILE}")
    print(f"💾 Cache:   {CACHE_EMB} (rerun sẽ không tính lại embedding)")
    print("✅ Done.")


# ─── THRESHOLD CALIBRATION TOOL ────────────────────────────────
# Chạy: python matching_product_v4.py --calibrate
# để xem phân phối score và chọn ngưỡng phù hợp

def calibrate():
    """
    In ra score của các cặp sản phẩm đã biết đúng/sai
    để kiểm tra ngưỡng COSINE_CONFIRM trước khi chạy full
    """
    print("🔧 Calibration mode")
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL_NAME)

    known_pairs = [
        # (name_a, name_b, is_same, note)
        ("Serum Acnes B5 Tăng Cường Dưỡng Ẩm 25ml",
         "DUNG DỊCH DƯỠNG ẨM ACNES LAB B5 RECOVER 25ML",
         True, "Acnes B5 - tên rất khác"),

        ("Kem Giảm Mụn Acnes Chuyên Sâu 10g",
         "Kem Dưỡng Giảm Mụn Chuyên Sâu Acnes Blemish Clear Cream 10g",
         True, "Acnes Blemish Clear Cream 10g"),

        ("Gel Rửa Mặt Acnes Giúp Kiểm Soát Nhờn 100g",
         "ACNES Kem Rửa Mặt Acnes Kiểm Soát Chất Nhờn 100g",
         True, "Acnes cleanser 100g"),

        ("Miếng Dán Mụn Acnes Giúp Giảm Mụn Sưng Viêm 48 Miếng",
         "ACNES Miếng Dán Mụn Acnes 3 Tác Động Clear Patch 48 Miếng",
         True, "Clear Patch 48 miếng"),

        # FALSE
        ("Tinh Chất La Roche-Posay Retinol B3 Serum 30ml",
         "Serum La Roche-Posay Mela B3 Làm Sáng Da 30ml",
         False, "Retinol B3 ≠ Mela B3"),

        ("Gel Rửa Mặt La Roche-Posay Effaclar 400ml",
         "Nước Tẩy Trang La Roche-Posay Micellar Water 400ml",
         False, "Gel ≠ Micellar"),

        ("Sữa Chống Nắng Skin Aqua Tone Up Lavender Tím 50g",
         "Kem Chống Nắng Skin Aqua Tone Up UV Essence Latte Beige 50g",
         False, "Lavender ≠ Latte Beige"),

        ("Lăn Ngăn Mùi Nivea Fresh Energy 40ml",
         "Lăn Ngăn Mùi Nivea Men Deep Black Charcoal 50ml",
         False, "Women ≠ Men"),

        ("Sữa Dưỡng Thể Nivea SPF30 350ml",
         "Sữa Dưỡng Thể Nivea SPF30 550ml",
         False, "350ml ≠ 550ml (hard filter)"),

        ("Hada Labo Perfect White Cleanser",
         "Hada Labo Perfect White Cream",
         False, "Cleanser ≠ Cream cùng dòng"),
    ]

    texts = []
    for a, b, _, _ in known_pairs:
        texts.extend([a, b])
    embs = model.encode(texts, normalize_embeddings=True)

    print(f"\n{'Result':6} {'Score':7} {'Note'}")
    print("-" * 60)
    tp = tn = fp = fn = 0
    threshold = CFG["COSINE_CONFIRM"]
    for i, (a, b, expected, note) in enumerate(known_pairs):
        score  = float(np.dot(embs[2*i], embs[2*i+1]))
        pred   = score >= threshold
        ok     = pred == expected
        if expected and pred:     tp += 1
        elif not expected and not pred: tn += 1
        elif pred and not expected:     fp += 1
        else:                           fn += 1
        icon = "✅" if ok else "❌"
        tag  = "SAME" if expected else "DIFF"
        print(f"{icon} [{tag}] {score:.4f}  {note}")

    print(f"\nThreshold={threshold}: TP={tp} TN={tn} FP={fp} FN={fn}")
    prec = tp / (tp+fp) if (tp+fp) else 0
    rec  = tp / (tp+fn) if (tp+fn) else 0
    f1   = 2*prec*rec / (prec+rec) if (prec+rec) else 0
    print(f"Precision={prec:.2f}  Recall={rec:.2f}  F1={f1:.2f}")


if __name__ == "__main__":
    import sys
    if "--calibrate" in sys.argv:
        calibrate()
    else:
        main()