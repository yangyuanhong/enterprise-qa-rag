"""检查当前部署配置使用的 Ollama 模型。"""

import argparse
import json
import sys
from time import perf_counter
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config


def ollama_request(endpoint: str, payload: dict, timeout: float) -> dict:
    request = Request(
        Config.OLLAMA_BASE_URL.rstrip("/") + endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="实际运行文本生成和向量化")
    args = parser.parse_args()
    models = [
        ("问答", Config.LLM_MODEL, {"completion", "tools"}),
        ("向量化", Config.EMBEDDING_MODEL, {"embedding"}),
    ]
    if Config.QUERY_REWRITE_ENABLED:
        models.append(("追问改写", Config.QUERY_REWRITE_MODEL or Config.LLM_MODEL, {"completion"}))
    if Config.VISION_MODEL:
        models.append(("图片理解", Config.VISION_MODEL, {"vision", "completion"}))

    failed = False
    for role, model, required in models:
        try:
            capabilities = ollama_request("/api/show", {"model": model}, 10).get("capabilities")
        except HTTPError as error:
            reason = "模型未安装，请在 Ollama 服务所在机器下载或注册" if error.code == 404 else f"HTTP {error.code}"
        except (URLError, TimeoutError, ValueError):
            reason = "无法读取 Ollama 模型信息，请检查服务地址和运行状态"
        else:
            if capabilities is None:
                print(f"[提示] {role} {model} 已安装，Ollama 未报告能力列表")
                continue
            missing = required.difference(capabilities)
            if not missing:
                print(f"[通过] {role} {model}")
                continue
            reason = f"缺少能力 {', '.join(sorted(missing))}"
        print(f"[失败] {role} {model or '（空）'}：{reason}")
        failed = True

    if args.smoke and not failed:
        text_models = dict.fromkeys(
            model for _, model, required in models if "completion" in required and "vision" not in required
        )
        probes = [
            (model, "/api/generate", {"prompt": "你好", "stream": False, "options": {"num_predict": 16}})
            for model in text_models
        ]
        probes.append((Config.EMBEDDING_MODEL, "/api/embed", {"input": "知识库安装检查"}))
        for model, endpoint, payload in probes:
            start = perf_counter()
            try:
                result = ollama_request(endpoint, {"model": model, **payload}, 180)
                valid = result.get("done") if endpoint == "/api/generate" else result.get("embeddings")
                if not valid:
                    raise ValueError("Ollama 返回不完整")
            except (URLError, TimeoutError, ValueError) as error:
                print(f"[失败] 实跑 {model} {endpoint}：{error}")
                failed = True
            else:
                print(f"[通过] 实跑 {model} {endpoint}，耗时 {perf_counter() - start:.1f} 秒")

    print(f"[配置] 本地重排模型 {Config.RERANK_MODEL or '（关闭）'}")
    if Config.RERANK_MODEL and Config.RERANK_LOCAL_ONLY:
        from langchain_core.documents import Document
        from services.rerank_service import RerankService

        try:
            RerankService.rerank("安装检查", [Document(page_content="本地重排模型检查")])
        except Exception as error:
            print(f"[失败] 本地重排模型无法运行（{type(error).__name__}），请检查缓存或关闭重排")
            failed = True
        else:
            print("[通过] 本地重排模型实跑")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
