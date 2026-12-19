"""RAG 知识库检索层：查询改写（术语映射）→ 双路召回（公共原文 + 私有阅览室）→ 带出处结果。

设计文档：docs/RAG知识库系统设计.md（§7/§8）

用法：
    python -m rag.retrieve "三类买卖点的定义是什么"
"""
import json
import threading

import chromadb

from rag import config

_INDEX_LOCK = threading.Lock()
_index_ready = False

# 术语映射：本系统口径术语 → 缠论原文术语展开（query rewrite，§8）
# 命中左侧词时，检索串追加右侧展开词，避免黑话搜不到原文
TERM_MAP = {
    "金卡": "区间套 背驰 精确定位",
    "A类": "第一类买卖点",
    "B类": "第二类买卖点",
    "C类": "第三类买卖点",
    "一类买点": "第一类买点",
    "二类买点": "第二类买点",
    "三类买点": "第三类买点",
    "三类买卖点": "第三类买卖点",
    "一买": "第一类买点",
    "二买": "第二类买点",
    "三买": "第三类买点",
    "一卖": "第一类卖点",
    "二卖": "第二类卖点",
    "三卖": "第三类卖点",
    "顺大逆小": "大级别趋势 小级别买卖点 级别",
    "成笔": "笔 分型 线段",
    "中枢震荡": "中枢 震荡 区间",
    "背驰确认": "背驰 盘整背驰 趋势背驰",
    "定位": "区间套 显微镜 精确",
    "级别漂移": "级别 递归 扩展",
}

_model = None
_corpus_by_lesson = None


def _load_model():
    global _model
    if _model is None:
        from sentence_transformers import SentenceTransformer
        _model = SentenceTransformer(config.EMBED_MODEL)
    return _model


def _load_corpus():
    global _corpus_by_lesson
    if _corpus_by_lesson is None:
        _corpus_by_lesson = {
            r["lesson"]: r
            for r in map(json.loads, config.CORPUS_JSONL.open(encoding="utf-8"))
        }
    return _corpus_by_lesson


def rewrite(query: str) -> str:
    """术语展开：命中映射词则把展开词追加到查询尾（不改写原句，只增广）。"""
    extra = [v for k, v in TERM_MAP.items() if k in query]
    return f"{query} {' '.join(extra)}".strip()


def _ensure_index():
    """索引缺失自动重建（新机器克隆后零手动步骤）：公共层缺语料先清洗，再入库；
    私有层为空也自动入库。进程内加锁防并发重建。"""
    global _index_ready
    if _index_ready:
        return
    with _INDEX_LOCK:
        if _index_ready:
            return
        from rag import ingest
        client = chromadb.PersistentClient(path=str(config.CHROMA_DIR))
        pub = client.get_or_create_collection(config.COLLECTION)
        if pub.count() == 0:
            print("[rag] 公共索引为空，自动构建（首次需下载 embedding 模型，请耐心等待）...")
            if not config.CORPUS_JSONL.exists():
                ingest.run_clean()
            ingest.run_embed()
        pri = client.get_or_create_collection(config.COLLECTION_PRIVATE)
        if pri.count() == 0:
            print("[rag] 私有阅览室为空，自动入库...")
            ingest.run_embed_private()
        _index_ready = True


def _query_collection(col, qv, n):
    if col.count() == 0:
        return {"documents": [[]], "metadatas": [[]], "distances": [[]]}
    return col.query(query_embeddings=[qv.tolist()], n_results=min(n, col.count()),
                     include=["documents", "metadatas", "distances"])


# ============ 混合检索：BM25（词法）+ 向量（语义）+ RRF 融合 ============
# 2026-12-19 新增：纯向量召回对"区间套/盘整背驰"这类口径术语偶有漏召；
# BM25 抓字面匹配，两路排名用 RRF（Reciprocal Rank Fusion）融合——只看名次、不看分数量纲。
# 注意：两路都必须【跨公共层+私有层统一排名后再融合】，否则小集合（私有层只有几条）
# 会因为层内排名天然靠前而被 RRF 放大（首版踩过：私有条占据 top3 把公共题挤掉）。
RRF_K = 60            # RRF 常数（原论文 60）
_BM25_CACHE = {}


def _tokenize(text: str) -> list[str]:
    """零依赖分词：中文按字符 bigram（含单字兜底），英文数字按词。"""
    import re as _re
    text = (text or '').lower()
    toks = []
    for m in _re.finditer(r'[a-z0-9]+|[\u4e00-\u9fff]+', text):
        t = m.group(0)
        if t[0].isascii():
            toks.append(t)
        elif len(t) == 1:
            toks.append(t)
        else:
            toks.extend(t[i:i + 2] for i in range(len(t) - 1))
    return toks


def _bm25_index(client):
    """懒构建并缓存：两层所有 chunk（title + 正文）拼成一个统一 BM25 索引。"""
    if 'all' in _BM25_CACHE:
        return _BM25_CACHE['all']
    from collections import Counter
    entries = []
    for coll_name, is_private in ((config.COLLECTION, False), (config.COLLECTION_PRIVATE, True)):
        col = client.get_or_create_collection(coll_name)
        g = col.get(include=['documents', 'metadatas'])
        for jid, doc, meta in zip(g.get('ids') or [], g.get('documents') or [],
                                   g.get('metadatas') or []):
            entries.append({'key': f'{coll_name}:{jid}', 'doc': doc or '',
                            'meta': meta or {}, 'private': is_private})
    counters, df = [], {}
    for e in entries:
        title = (e['meta'].get('title') or '') if not e['private'] else ''
        toks = _tokenize(title + ' ' + e['doc'])
        c = Counter(toks)
        counters.append(c)
        e['len'] = len(toks) or 1
        for t in c:
            df[t] = df.get(t, 0) + 1
    N = len(entries)
    idx = {'entries': entries, 'counters': counters, 'df': df, 'N': N,
           'avgdl': (sum(e['len'] for e in entries) / N) if N else 0.0}
    _BM25_CACHE['all'] = idx
    return idx


def _bm25_score(idx, q_toks, k1: float = 1.5, b: float = 0.75):
    """统一索引上打 BM25 分，返回 [(entry_index, score)] 按分数降序（仅 >0）。"""
    import math
    N, avgdl, df = idx['N'], idx['avgdl'], idx['df']
    q = list(set(q_toks))
    out = []
    for i, c in enumerate(idx['counters']):
        dl = idx['entries'][i]['len']
        s = 0.0
        for qt in q:
            f = c.get(qt, 0)
            if not f:
                continue
            d = df.get(qt, 0)
            idf = math.log(1 + (N - d + 0.5) / (d + 0.5))
            s += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / avgdl))
        if s > 0:
            out.append((i, s))
    out.sort(key=lambda x: -x[1])
    return out


def search(query: str, top_k: int = config.TOP_K) -> list[dict]:
    """双路召回：公共层（缠论原文）+ 私有层（体系疑问/周复盘/口径）。
    两路均【跨双层统一排名】：向量按余弦相似度、BM25 按词法分；
    RRF 融合（k=60）后输出。score 保留余弦相似度（评估阈值用），rrf 为融合分。

    公共层每条：{lesson, title, source, snippet, score, rrf, text(整课原文), kind='原文'}
    私有层每条：{lesson=None, title, source, snippet, score, rrf, text='', kind}
    """
    _ensure_index()
    rewritten = rewrite(query)
    model = _load_model()
    qv = model.encode([config.QUERY_PREFIX + rewritten],
                      normalize_embeddings=True)[0]
    q_toks = _tokenize(rewritten)

    client = chromadb.PersistentClient(path=str(config.CHROMA_DIR))
    corpus = _load_corpus()

    # ---------- 1) 向量路：跨两层收集 → 统一按余弦排序 ----------
    v_all = {}   # key -> dict(cos, doc, meta, private)
    for coll_name, is_private in ((config.COLLECTION, False), (config.COLLECTION_PRIVATE, True)):
        res = _query_collection(client.get_or_create_collection(coll_name), qv, top_k * 3)
        for jid, doc, meta, dist in zip(res['ids'][0], res['documents'][0],
                                        res['metadatas'][0], res['distances'][0]):
            v_all[f'{coll_name}:{jid}'] = {'cos': round(1 - dist, 4), 'doc': doc,
                                           'meta': meta, 'private': is_private}
    v_rank = sorted(v_all.keys(), key=lambda k: -v_all[k]['cos'])

    # ---------- 2) BM25 路：统一索引（词法匹配） ----------
    idx = _bm25_index(client)
    b_top = _bm25_score(idx, q_toks)[:max(top_k * 3, 8)]
    b_rank = []
    for di, _s in b_top:
        e = idx['entries'][di]
        b_rank.append(e['key'])
        if e['key'] not in v_all:
            v_all[e['key']] = {'cos': 0.0, 'doc': e['doc'], 'meta': e['meta'],
                               'private': e['private']}

    # ---------- 3) RRF 融合（只看名次） ----------
    rrf = {}
    for rank, key in enumerate(v_rank, 1):
        rrf[key] = rrf.get(key, 0.0) + 1.0 / (RRF_K + rank)
    for rank, key in enumerate(b_rank, 1):
        rrf[key] = rrf.get(key, 0.0) + 1.0 / (RRF_K + rank)
    fused = sorted(rrf.items(), key=lambda x: -x[1])

    out, seen_lessons = [], set()
    for key, rrf_s in fused:
        c = v_all[key]
        meta, doc, is_private = c['meta'], c['doc'], c['private']
        if is_private:
            out.append({
                "lesson": None, "title": meta.get("kind", "私有"),
                "source": f"{meta.get('kind', '私有')}"
                          + (f"（{meta.get('date')}）" if meta.get("date") else ""),
                "snippet": doc, "score": c['cos'], "rrf": round(rrf_s, 6),
                "text": "", "kind": meta.get("kind", "私有"),
            })
        else:
            lesson = meta["lesson"]
            if lesson in seen_lessons:
                continue
            seen_lessons.add(lesson)
            parent = corpus.get(lesson, {})
            out.append({
                "lesson": lesson, "title": meta["title"],
                "source": f"缠论第{lesson}课", "snippet": doc,
                "score": c['cos'], "rrf": round(rrf_s, 6),
                "text": parent.get("text", ""), "kind": "原文",
            })
        if len(out) >= top_k:
            break
    return out


if __name__ == "__main__":
    import sys
    q = sys.argv[1] if len(sys.argv) > 1 else "三类买卖点的定义"
    print(f"[改写后] {rewrite(q)}\n")
    for hit in search(q):
        print(f"{hit['source']} | {hit['title']} | score={hit['score']}")
        print(f"  片段: {hit['snippet'][:120]}...")
        print()
