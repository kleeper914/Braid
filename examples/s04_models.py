"""S04 离线演示：模型注册表、凭证解析链与 Stream Facade。

    uv run python examples/s04_models.py

不联网、不需要 API Key：传输用 Faux Provider（脚本化模型），凭证用注入的
假环境与临时配置文件。演示的都是生产代码路径——``Models`` 的注册、查找、
凭证优先级、能力校验、思考级别钳制、两种流入口的错误纪律。

演示六件事：

1. **注册与替换**：``set_provider`` 幂等，同 id 再注册 = 替换；模型按
   ``provider/model`` 查找；
2. **凭证优先级**：显式参数 > 环境变量 > 配置文件。同一个 provider 换三种
   配置，看 ``Models`` 最终把哪个 Key 交给它；
3. **缺凭证的错误**：消息里说清 provider、该设哪个环境变量，且不含任何密钥值；
4. **能力钳制**：不支持 reasoning 的模型收到 ``high``，实际生效的是 ``off``；
5. **能力校验**：不支持图片的模型收到图片 → 错误，而不是静默丢弃；
6. **两种流入口**：``stream`` 把 setup 失败编码成 ``error`` 事件；``stream_simple``
   在返回流之前同步抛 ``ModelsError``。

第 2、3 步用了一个不联网的"记录型" Provider：它把收到的选项原样打印出来，
这样"凭证到底解析出了什么"是可见的，而不是只能靠读代码相信。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import Sequence
from pathlib import Path

from pi_ai import (
    AssistantMessage,
    AssistantMessageEventStream,
    ChainedAuthResolver,
    ConfigFileAuthResolver,
    DoneEvent,
    EnvAuthResolver,
    ErrorEvent,
    FauxProvider,
    ImageContent,
    Model,
    ModelCost,
    Models,
    ModelsError,
    SimpleStreamOptions,
    StreamOptions,
    TextContent,
    TranscriptContext,
    UserMessage,
    clamp_thinking_level,
    faux_message,
    get_supported_thinking_levels,
)

# --------------------------------------------------------------------- 演示道具

#: 手写的 deepseek 目录（真实目录由上游脚本生成，这里只需要几条代表性条目）。
#: 参数含义见 ``pi_ai.types.Model``；reasoning=True 的那条用来演示钳制。
DEEPSEEK_MODELS: tuple[Model, ...] = (
    Model(
        id="deepseek-chat",
        name="DeepSeek Chat",
        api="openai-completions",
        provider="deepseek",
        base_url="https://api.deepseek.com",
        reasoning=False,
        input=["text"],
        cost=ModelCost(input=0.27, output=1.1),
        context_window=64000,
        max_tokens=8192,
    ),
    Model(
        id="deepseek-reasoner",
        name="DeepSeek Reasoner",
        api="openai-completions",
        provider="deepseek",
        base_url="https://api.deepseek.com",
        reasoning=True,
        input=["text"],
        cost=ModelCost(input=0.55, output=2.19),
        context_window=64000,
        max_tokens=8192,
    ),
)


class RecordingProvider:
    """把收到的请求原样记下来的 Provider：让"分发结果"可见。

    真实 Provider 会把选项翻译成 HTTP 请求；这里只保留**选项**，因为本示例
    关心的是 ``Models`` 在分发前做了什么（凭证、钳制），不是传输本身。
    """

    def __init__(self, provider_id: str, models: Sequence[Model], env_keys: Sequence[str]) -> None:
        self._id = provider_id
        self._models = tuple(models)
        self._env_keys = tuple(env_keys)
        self.received: list[StreamOptions | None] = []

    @property
    def id(self) -> str:
        return self._id

    @property
    def env_keys(self) -> tuple[str, ...]:
        return self._env_keys

    def get_models(self) -> tuple[Model, ...]:
        return self._models

    def stream(
        self,
        model: Model,
        context: TranscriptContext,
        options: StreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        self.received.append(options)
        return _done_stream(model, "（记录型 Provider：不发请求）")

    def stream_simple(
        self,
        model: Model,
        context: TranscriptContext,
        options: SimpleStreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        self.received.append(options)
        return _done_stream(model, "（记录型 Provider：不发请求）")


def _done_stream(model: Model, text: str) -> AssistantMessageEventStream:
    stream = AssistantMessageEventStream()
    message = AssistantMessage(
        timestamp=0,
        content=[TextContent(text=text)],
        api=model.api,
        provider=model.provider,
        model=model.id,
        stop_reason="stop",
    )
    stream.push(DoneEvent(reason="stop", message=message))
    stream.end(message)
    return stream


def user_context(text: str) -> TranscriptContext:
    return TranscriptContext(messages=[UserMessage(timestamp=0, content=text)])


def section(title: str) -> None:
    print(f"\n{'=' * 66}\n{title}\n{'=' * 66}")


# ------------------------------------------------------------------------ 步骤


def demo_registry() -> None:
    section("1. 注册与替换：provider/model 是模型的唯一标识")
    models = Models(auth=EnvAuthResolver({}))
    deepseek = RecordingProvider("deepseek", DEEPSEEK_MODELS, ("DEEPSEEK_API_KEY",))
    models.set_provider(deepseek)
    print("注册后目录:", [f"{m.provider}/{m.id}" for m in models.list_models()])

    # 同 id 再注册 = 替换：新目录生效，旧模型查不到
    smaller = RecordingProvider("deepseek", DEEPSEEK_MODELS[1:], ("DEEPSEEK_API_KEY",))
    models.set_provider(smaller)
    print("替换后目录:", [f"{m.provider}/{m.id}" for m in models.list_models()])
    print("查 deepseek-chat:", models.get_model("deepseek", "deepseek-chat"))
    print("查 deepseek-reasoner:", models.get_model("deepseek", "deepseek-reasoner") is not None)


def demo_credentials(tmp_path: Path) -> None:
    section("2. 凭证优先级：显式参数 > 环境变量 > 配置文件")
    config = tmp_path / "auth.json"
    config.write_text(json.dumps({"deepseek": "key-from-file"}), encoding="utf-8")

    models = Models(
        auth=ChainedAuthResolver(
            [EnvAuthResolver({"DEEPSEEK_API_KEY": "key-from-env"}), ConfigFileAuthResolver(config)]
        )
    )
    provider = RecordingProvider("deepseek", DEEPSEEK_MODELS, ("DEEPSEEK_API_KEY",))
    models.set_provider(provider)
    model = models.get_model("deepseek", "deepseek-chat")
    assert model is not None

    models.stream_simple(model, user_context("你好"), SimpleStreamOptions(api_key="key-explicit"))
    models.stream_simple(model, user_context("你好"))
    # 把环境变量里的 Key 去掉（换成空值），回落配置文件
    models_without_env = Models(
        auth=ChainedAuthResolver(
            [EnvAuthResolver({"DEEPSEEK_API_KEY": ""}), ConfigFileAuthResolver(config)]
        )
    )
    models_without_env.set_provider(provider)
    models_without_env.stream_simple(model, user_context("你好"))

    for label, options in zip(["显式参数", "环境变量", "配置文件"], provider.received, strict=True):
        print(f"{label:6s} → Provider 收到的 api_key = {options.api_key if options else None}")


def demo_missing_credentials() -> None:
    section("3. 缺凭证：错误信息可行动，且不含任何密钥值")
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(
        RecordingProvider("deepseek", DEEPSEEK_MODELS, ("DEEPSEEK_API_KEY", "DEEPSEEK_ALT_KEY"))
    )
    model = models.get_model("deepseek", "deepseek-chat")
    assert model is not None

    try:
        models.stream_simple(model, user_context("你好"))
    except ModelsError as error:
        print(f"code = {error.code}")
        print(f"message = {error}")


def demo_clamping() -> None:
    section("4. 思考级别钳制：不支持 reasoning 的模型上 high → off")
    chat = DEEPSEEK_MODELS[0]  # reasoning=False
    reasoner = DEEPSEEK_MODELS[1]  # reasoning=True
    for model in (chat, reasoner):
        supported = get_supported_thinking_levels(model)
        print(f"{model.id}: 支持 {supported}")
        for requested in ("off", "high", "xhigh"):
            print(f"  请求 {requested:6s} → 实际 {clamp_thinking_level(model, requested)}")


def demo_image_check() -> None:
    section("5. 能力校验：不支持图片的模型收到图片 → 报错，不静默丢弃")
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(RecordingProvider("deepseek", DEEPSEEK_MODELS, ("DEEPSEEK_API_KEY",)))
    model = models.get_model("deepseek", "deepseek-chat")
    assert model is not None
    context = TranscriptContext(
        messages=[
            UserMessage(
                timestamp=0,
                content=[
                    TextContent(text="这张图里是什么？"),
                    ImageContent(data="aGVsbG8=", mime_type="image/png"),
                ],
            )
        ]
    )
    try:
        models.stream_simple(model, context)
    except ModelsError as error:
        print(f"code = {error.code}")
        print(f"message = {error}")


async def demo_streams() -> None:
    section("6. 两种流入口：stream 编码进流，stream_simple 同步抛")

    # 6a. stream：setup 失败（缺凭证）变成一条 error 事件，调用方拿到的是合法流
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(RecordingProvider("deepseek", DEEPSEEK_MODELS, ("DEEPSEEK_API_KEY",)))
    model = models.get_model("deepseek", "deepseek-chat")
    assert model is not None
    stream = models.stream(model, user_context("你好"))
    async with asyncio.timeout(5):
        events = [event async for event in stream]
    message = await stream.result()
    kinds = [event.type for event in events]
    print(f"stream() 事件: {kinds}")
    print(f"stream() 最终消息: stop_reason={message.stop_reason} error={message.error_message}")
    assert isinstance(events[0], ErrorEvent)

    # 6b. stream_simple：同样的配置错误在返回流之前就抛出来
    try:
        models.stream_simple(model, user_context("你好"))
    except ModelsError as error:
        print(f"stream_simple() 同步抛出: code={error.code}")

    # 6c. 正常路径：Faux Provider 是 keyless 的，注册后直接出文本
    faux = FauxProvider(chunk_size=(4, 4))
    faux.set_responses([faux_message("从注册表里找到我，然后我回答了这句话。")])
    live = Models(auth=EnvAuthResolver({}))
    live.set_provider(faux)
    faux_model = live.get_model("faux", "faux-1")
    assert faux_model is not None
    live_stream = live.stream_simple(
        faux_model, user_context("讲一句话"), SimpleStreamOptions(reasoning="high")
    )
    async with asyncio.timeout(5):
        deltas = [event.delta async for event in live_stream if event.type == "text_delta"]
    answer = await live_stream.result()
    block = answer.content[0]
    assert isinstance(block, TextContent)
    print(f"faux 分块: {len(deltas)} 段，拼回 -> {block.text}")


async def main() -> None:
    demo_registry()
    with tempfile.TemporaryDirectory() as tmp:
        demo_credentials(Path(tmp))
    demo_missing_credentials()
    demo_clamping()
    demo_image_check()
    await demo_streams()
    print("\n完成：以上全部离线运行，没有发出任何网络请求。")


if __name__ == "__main__":
    asyncio.run(main())
