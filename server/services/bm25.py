"""轻量 BM25 检索打分，用于中文关键词召回与向量结果做 RRF 融合。

只依赖 jieba 分词，在调用方传入的候选片段集合上计算 IDF 与词频，不访问
Chroma、Ollama 或网络。默认不启用（见 Config.CHINESE_BM25_ENABLED），启用后
由 RetrievalService 用候选片段的 BM25 分数与向量分数做 RRF 融合。
"""
from __future__ import annotations

import math
import re
from collections import Counter

# 英文专有名词/编号 token，与 RetrievalService.KEYWORD_RE 保持一致，避免循环导入。
_CODE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.+-]*[A-Za-z0-9]|\d{3,}(?:[-_.]\d+)*")

# 常见无实义中文词，检索时不作为独立查询词，减少噪声召回。
_STOPWORDS = {"的", "了", "和", "与", "是", "在", "有", "及", "或", "吗", "呢",
              "什么", "怎么", "如何", "多少", "哪个", "哪些", "哪里"}


def _is_meaningful(word: str) -> bool:
    """保留至少含一个字母/数字/汉字的 token，剔除纯标点与空白。"""
    return any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in word)


def tokenize(text: str) -> list[str]:
    """把查询/文档切分为检索 token：jieba 中文分词 + 英文编号，保持首次出现顺序。"""
    tokens: list[str] = []
    import jieba

    for word in jieba.cut(text or ""):
        word = word.strip()
        if not word or not _is_meaningful(word):
            continue
        if word in _STOPWORDS or len(word) == 1:
            continue
        tokens.append(word)
    for code in _CODE_RE.findall(text or ""):
        if code not in tokens:
            tokens.append(code)
    return tokens


class BM25:
    """标准 BM25 打分：在传入文档集合上统计 IDF，按查询词给每篇文档打分。"""

    def __init__(self, docs: list[str], k1: float = 1.5, b: float = 0.75):
        self.n = len(docs)
        self.k1 = k1
        self.b = b
        self.doc_tokens = [tokenize(doc) for doc in docs]
        self.doc_len = [len(tokens) for tokens in self.doc_tokens]
        self.avgdl = sum(self.doc_len) / self.n if self.n else 0.0

        df: Counter[str] = Counter()
        for tokens in self.doc_tokens:
            for term in set(tokens):
                df[term] += 1
        self.idf = {
            term: math.log((self.n - count + 0.5) / (count + 0.5) + 1.0)
            for term, count in df.items()
        }

    def score(self, query: str) -> list[float]:
        """给每篇文档返回与 query 的 BM25 分数（与 __init__ 传入顺序一致）。"""
        query_tokens = tokenize(query)
        scores: list[float] = []
        for tokens in self.doc_tokens:
            if not tokens:
                scores.append(0.0)
                continue
            length = len(tokens)
            term_freq = Counter(tokens)
            score = 0.0
            for term in query_tokens:
                tf = term_freq.get(term, 0)
                if tf == 0:
                    continue
                idf = self.idf.get(term, 0.0)
                denominator = tf + self.k1 * (1 - self.b + self.b * length / self.avgdl)
                score += idf * (tf * (self.k1 + 1)) / denominator
            scores.append(score)
        return scores
