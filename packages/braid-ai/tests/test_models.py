"""模型注册表、凭证分发与 Stream Facade。

覆盖以下条目：

1. 注册 / 查找 / 重复注册（同 id 替换、目录内重复 id 报错）；
2. 凭证优先级：显式参数 > 环境变量 > 配置文件；
3. 缺凭证的错误消息包含 provider 与可操作建议，且**不含密钥值**；
4. 模型能力钳制：``off`` / ``high`` 在不支持 reasoning 的模型上；
5. ``stream_simple`` 确实调用了拥有该模型的 Provider。

另外固定两条本切片新增的不变量：

- ``stream`` 的 setup 失败编码成 ``error`` 事件，``stream_simple`` 同步抛；
- 不支持图片的模型收到图片时报错，不静默丢弃。

Provider 用测试内定义的 :class:`RecordingProvider`，不碰网络；集成路径用
真实的 :class:`FauxProvider` 走一遍，确认协议适配没有签名错位。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path

import pytest

from braid_ai import (
    AssistantMessage,
    AssistantMessageEvent,
    AssistantMessageEventStream,
    ChainedAuthResolver,
    ConfigFileAuthResolver,
    DoneEvent,
    EnvAuthResolver,
    ErrorEvent,
    FauxProvider,
    ImageContent,
    Model,
    Models,
    ModelsError,
    ModelThinkingLevel,
    SimpleStreamOptions,
    StreamOptions,
    TextContent,
    TranscriptContext,
    UserMessage,
    clamp_thinking_level,
    faux_message,
    get_supported_thinking_levels,
    resolve_effort,
)

# --------------------------------------------------------------------------- 工具


def fake_model(
    provider: str = "fake",
    model_id: str = "fake-1",
    *,
    reasoning: bool = False,
    input: Sequence[str] = ("text",),
    thinking_levels: Sequence[ModelThinkingLevel] = (),
    default_effort: ModelThinkingLevel | None = None,
) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="fake",
        provider=provider,
        reasoning=reasoning,
        input=list(input),
        thinking_levels=tuple(thinking_levels),
        default_effort=default_effort,
    )


def ok_stream(model: Model, text: str = "ok") -> AssistantMessageEventStream:
    """一条已经完成的流：只有一个 ``done`` 事件。"""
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


class RecordingProvider:
    """记录每次调用的 Provider，用来断言"No 分发到错误的 provider"。"""

    def __init__(
        self,
        provider_id: str = "fake",
        *,
        models: Sequence[Model] | None = None,
        env_keys: Sequence[str] = (),
        text: str = "ok",
        fail: Exception | None = None,
    ) -> None:
        self._id = provider_id
        self._models = tuple(models) if models is not None else (fake_model(provider_id),)
        self._env_keys = tuple(env_keys)
        self._text = text
        self._fail = fail
        self.calls: list[tuple[str, Model, StreamOptions | None]] = []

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
        self.calls.append(("stream", model, options))
        if self._fail is not None:
            raise self._fail
        return ok_stream(model, self._text)

    def stream_simple(
        self,
        model: Model,
        context: TranscriptContext,
        options: SimpleStreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        self.calls.append(("stream_simple", model, options))
        return ok_stream(model, self._text)


def user_context(text: str = "hi") -> TranscriptContext:
    return TranscriptContext(messages=[UserMessage(timestamp=0, content=text)])


async def drain(stream: AssistantMessageEventStream) -> list[AssistantMessageEvent]:
    async with asyncio.timeout(5):
        return [event async for event in stream]


# ------------------------------------------------------------------------ 注册表


async def test_set_provider_registers_models_for_lookup() -> None:
    models = Models()
    provider = RecordingProvider("fake", models=[fake_model("fake", "a"), fake_model("fake", "b")])
    models.set_provider(provider)

    assert models.get_provider("fake") is provider
    assert models.get_model("fake", "b") is provider.get_models()[1]
    assert [model.id for model in models.list_models()] == ["a", "b"]


async def test_set_provider_replaces_on_same_id() -> None:
    """同 id 再注册是替换，不是报错，也不是追加。"""
    models = Models()
    models.set_provider(RecordingProvider("fake", models=[fake_model("fake", "old")]))
    replacement = RecordingProvider("fake", models=[fake_model("fake", "new")])
    models.set_provider(replacement)

    assert models.get_provider("fake") is replacement
    assert [model.id for model in models.list_models()] == ["new"]
    assert models.get_model("fake", "old") is None


async def test_set_provider_rejects_duplicate_model_ids() -> None:
    """``provider/model`` 是唯一标识，目录里出现两个同 id 必须尽早失败。"""
    models = Models()
    provider = RecordingProvider(
        "fake", models=[fake_model("fake", "dup"), fake_model("fake", "dup")]
    )

    with pytest.raises(ValueError, match="重复 id: dup"):
        models.set_provider(provider)


async def test_get_model_returns_none_for_unknown_parts() -> None:
    models = Models()
    models.set_provider(RecordingProvider("fake"))

    assert models.get_model("nope", "fake-1") is None
    assert models.get_model("fake", "nope") is None
    assert models.list_models("nope") == []


async def test_list_models_skips_a_provider_that_raises() -> None:
    """目录读取是 best-effort：一家 provider 坏了不拖垮整个列表。"""

    class BrokenProvider(RecordingProvider):
        def get_models(self) -> tuple[Model, ...]:
            raise RuntimeError("目录坏了")

    models = Models()
    models.set_provider(BrokenProvider("broken"))
    models.set_provider(RecordingProvider("fake"))

    assert [model.provider for model in models.list_models()] == ["fake"]


# -------------------------------------------------------------------------- 分发


async def test_stream_simple_dispatches_to_the_owning_provider() -> None:
    models = Models()
    alpha = RecordingProvider("alpha", models=[fake_model("alpha")], text="from-alpha")
    beta = RecordingProvider("beta", models=[fake_model("beta")], text="from-beta")
    models.set_provider(alpha)
    models.set_provider(beta)

    stream = models.stream_simple(models.get_model("beta", "fake-1"), user_context())
    await stream.result()

    assert [call[0] for call in beta.calls] == ["stream_simple"]
    assert alpha.calls == []


async def test_stream_dispatches_to_the_owning_provider_and_forwards_events() -> None:
    models = Models()
    provider = RecordingProvider("fake", text="hello")
    models.set_provider(provider)

    stream = models.stream(models.get_model("fake", "fake-1"), user_context())
    events = await drain(stream)
    message = await stream.result()

    assert [event.type for event in events] == ["done"]
    block = message.content[0]
    assert isinstance(block, TextContent)
    assert block.text == "hello"
    assert [call[0] for call in provider.calls] == ["stream"]


async def test_unknown_provider_raises_for_stream_simple() -> None:
    models = Models()

    with pytest.raises(ModelsError) as caught:
        models.stream_simple(fake_model("ghost"), user_context())

    assert caught.value.code == "provider"
    assert "Unknown provider: ghost" in str(caught.value)


async def test_unknown_provider_becomes_an_error_event_for_stream() -> None:
    """``stream`` 的 setup 失败编码进流，不向调用方抛异常。"""
    models = Models()

    stream = models.stream(fake_model("ghost"), user_context())
    events = await drain(stream)
    message = await stream.result()

    assert [event.type for event in events] == ["error"]
    assert isinstance(events[0], ErrorEvent)
    assert message.stop_reason == "error"
    assert message.error_message is not None
    assert "Unknown provider: ghost" in message.error_message


async def test_provider_failure_before_returning_a_stream_becomes_an_error_event() -> None:
    """内层 ``stream()`` 同步抛错也是 setup 失败：转成 error 事件。"""
    models = Models()
    models.set_provider(RecordingProvider("fake", fail=RuntimeError("connect refused")))

    stream = models.stream(models.get_model("fake", "fake-1"), user_context())
    events = await drain(stream)

    assert [event.type for event in events] == ["error"]
    message = await stream.result()
    assert message.error_message == "connect refused"


async def test_faux_provider_satisfies_the_provider_protocol_end_to_end() -> None:
    """真实 FauxProvider 注册进 Models 后能走完整链路（验证协议适配无签名错位）。"""
    faux = FauxProvider(chunk_size=(4, 4))
    faux.set_responses([faux_message("从注册表来的回答")])
    models = Models()
    models.set_provider(faux)

    stream = models.stream_simple(models.get_model("faux", "faux-1"), user_context())
    message = await stream.result()

    block = message.content[0]
    assert isinstance(block, TextContent)
    assert block.text == "从注册表来的回答"
    assert message.provider == "faux"


# -------------------------------------------------------------------------- 凭证


async def test_explicit_api_key_wins_over_env_and_file(config_dir: Path) -> None:
    """优先级第一级：显式参数。"""
    config = config_dir / "auth.json"
    config.write_text('{"deepseek": "file-key"}', encoding="utf-8")
    models = Models(
        auth=ChainedAuthResolver(
            [EnvAuthResolver({"DEEPSEEK_API_KEY": "env-key"}), ConfigFileAuthResolver(config)]
        )
    )
    provider = RecordingProvider("deepseek", env_keys=("DEEPSEEK_API_KEY",))
    models.set_provider(provider)

    models.stream_simple(
        models.get_model("deepseek", "fake-1"),
        user_context(),
        SimpleStreamOptions(api_key="explicit-key"),
    )

    assert provider.calls[0][2] is not None
    assert provider.calls[0][2].api_key == "explicit-key"


async def test_env_wins_over_config_file(config_dir: Path) -> None:
    """优先级第二、三级：环境变量优先于配置文件。"""
    config = config_dir / "auth.json"
    config.write_text('{"deepseek": "file-key"}', encoding="utf-8")
    models = Models(
        auth=ChainedAuthResolver(
            [EnvAuthResolver({"DEEPSEEK_API_KEY": "env-key"}), ConfigFileAuthResolver(config)]
        )
    )
    provider = RecordingProvider("deepseek", env_keys=("DEEPSEEK_API_KEY",))
    models.set_provider(provider)

    models.stream_simple(models.get_model("deepseek", "fake-1"), user_context())

    assert provider.calls[0][2] is not None
    assert provider.calls[0][2].api_key == "env-key"


async def test_config_file_is_used_when_env_is_missing(config_dir: Path) -> None:
    config = config_dir / "auth.json"
    config.write_text('{"deepseek": "file-key"}', encoding="utf-8")
    models = Models(auth=ChainedAuthResolver([EnvAuthResolver({}), ConfigFileAuthResolver(config)]))
    provider = RecordingProvider("deepseek", env_keys=("DEEPSEEK_API_KEY",))
    models.set_provider(provider)

    models.stream_simple(models.get_model("deepseek", "fake-1"), user_context())

    assert provider.calls[0][2] is not None
    assert provider.calls[0][2].api_key == "file-key"


async def test_missing_credentials_raise_an_actionable_error() -> None:
    """错误消息：说清是哪个 provider、该设哪个变量，且**不含任何密钥值**。"""
    models = Models(auth=EnvAuthResolver({"DEEPSEEK_API_KEY": "sk-should-never-leak"}))
    models.set_provider(RecordingProvider("deepseek", env_keys=("DEEPSEEK_API_KEY",)))
    # 传入的 env 里没有 key：用另一个 provider 演示缺凭证
    models.set_provider(
        RecordingProvider("qwen", env_keys=("QWEN_API_KEY",), models=[fake_model("qwen")])
    )

    with pytest.raises(ModelsError) as caught:
        models.stream_simple(models.get_model("qwen", "fake-1"), user_context())

    message = str(caught.value)
    assert caught.value.code == "auth"
    assert "qwen" in message
    assert "QWEN_API_KEY" in message
    assert "StreamOptions(api_key=...)" in message
    assert "sk-should-never-leak" not in message


async def test_missing_credentials_become_an_error_event_for_stream() -> None:
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(RecordingProvider("qwen", env_keys=("QWEN_API_KEY",)))

    stream = models.stream(models.get_model("qwen", "fake-1"), user_context())
    events = await drain(stream)
    message = await stream.result()

    assert [event.type for event in events] == ["error"]
    assert message.stop_reason == "error"
    assert message.error_message is not None
    assert "Provider is not configured: qwen" in message.error_message


async def test_stream_passes_resolved_credentials_when_caller_gives_no_options() -> None:
    """不传 options 也要把环境里解析出的 Key 送到 Provider（否则"用环境变量"半条路是断的）。"""
    models = Models(auth=EnvAuthResolver({"FAKE_KEY": "env-key"}))
    provider = RecordingProvider("fake", env_keys=("FAKE_KEY",))
    models.set_provider(provider)

    stream = models.stream(models.get_model("fake", "fake-1"), user_context())
    await drain(stream)

    options = provider.calls[0][2]
    assert options is not None
    assert options.api_key == "env-key"


async def test_keyless_provider_needs_no_credentials() -> None:
    """``env_keys`` 为空 = 声明自己免凭证（faux、本地服务），解析不到 Key 不算错误。"""
    models = Models(auth=EnvAuthResolver({}))
    provider = RecordingProvider("local", env_keys=())
    models.set_provider(provider)

    models.stream_simple(models.get_model("local", "fake-1"), user_context())

    assert provider.calls[0][2] is not None
    assert provider.calls[0][2].api_key is None


async def test_stream_simple_does_not_mutate_caller_options() -> None:
    """解析结果写进副本；调用方复用同一个 options 时凭证来源可解释（重试依赖）。"""
    models = Models(auth=EnvAuthResolver({"FAKE_KEY": "env-key"}))
    models.set_provider(RecordingProvider("fake", env_keys=("FAKE_KEY",)))
    options = SimpleStreamOptions(reasoning="high")

    models.stream_simple(models.get_model("fake", "fake-1"), user_context(), options)

    assert options.api_key is None
    assert options.reasoning == "high"


# ------------------------------------------------------------------ 能力与钳制


async def test_supported_levels_follow_the_reasoning_flag() -> None:
    assert get_supported_thinking_levels(fake_model(reasoning=False)) == ["off"]
    assert get_supported_thinking_levels(fake_model(reasoning=True)) == [
        "off",
        "minimal",
        "low",
        "medium",
        "high",
    ]


async def test_declared_thinking_levels_win_over_the_default_table() -> None:
    """目录声明了档位，就只认那几档：DeepSeek 现在只有 low/high/max。"""
    model = Model(
        id="declared",
        name="Declared",
        api="faux",
        provider="fake",
        reasoning=True,
        thinking_levels=("off", "low", "high", "max"),
        context_window=1000,
        max_tokens=100,
    )

    assert get_supported_thinking_levels(model) == ["off", "low", "high", "max"]
    # 不在声明里的档位向上找最近的一档，找不到再向下。
    assert clamp_thinking_level(model, "minimal") == "low"
    assert clamp_thinking_level(model, "medium") == "high"
    assert clamp_thinking_level(model, "xhigh") == "max"
    assert clamp_thinking_level(model, "max") == "max"


def test_resolve_effort_auto_uses_the_model_default() -> None:
    """``auto`` 跟随模型自己声明的默认档位。"""
    model = fake_model(reasoning=True, default_effort="high")

    assert resolve_effort(model, "auto") == "high"


def test_resolve_effort_auto_clamps_the_model_default() -> None:
    """模型默认值也必须落在它声明的档位里。"""
    model = fake_model(
        reasoning=True,
        thinking_levels=("off", "low", "high"),
        default_effort="max",
    )

    assert resolve_effort(model, "auto") == "high"


def test_resolve_effort_auto_without_a_default_keeps_the_baseline() -> None:
    """没有模型默认值时，``auto`` 保持启动时的档位。"""
    model = fake_model(reasoning=True)

    assert resolve_effort(model, "auto", baseline="medium") == "medium"


def test_resolve_effort_auto_on_a_non_reasoning_model_is_off() -> None:
    """不思考的模型不接受任何档位。"""
    model = fake_model(reasoning=False)

    assert resolve_effort(model, "auto", baseline="high") == "off"


def test_resolve_effort_specific_level_is_clamped() -> None:
    model = fake_model(reasoning=True, thinking_levels=("off", "low", "high"))

    assert resolve_effort(model, "max") == "high"


@pytest.mark.parametrize(
    ("reasoning", "requested", "expected"),
    [
        # 不支持 reasoning：任何档位都钳到唯一支持档位 off
        (False, "off", "off"),
        (False, "high", "off"),
        (False, "minimal", "off"),
        # 支持 reasoning：基础五档原样保留
        (True, "off", "off"),
        (True, "high", "high"),
        (True, "medium", "medium"),
        # xhigh/max 需要目录显式声明（Python 侧未建模）→ 向下退到 high
        (True, "xhigh", "high"),
        (True, "max", "high"),
    ],
)
async def test_clamp_thinking_level(
    reasoning: bool, requested: ModelThinkingLevel, expected: ModelThinkingLevel
) -> None:
    model = fake_model(reasoning=reasoning)

    assert clamp_thinking_level(model, requested) == expected


async def test_stream_simple_forwards_the_clamped_level() -> None:
    """契约"钳制到最近的支持级别"的可观察形态：Provider 收到的就是钳制后的值。"""
    models = Models()
    provider = RecordingProvider("fake", models=[fake_model("fake", reasoning=False)])
    models.set_provider(provider)

    models.stream_simple(
        models.get_model("fake", "fake-1"),
        user_context(),
        SimpleStreamOptions(reasoning="high"),
    )

    options = provider.calls[0][2]
    assert isinstance(options, SimpleStreamOptions)
    assert options.reasoning == "off"


async def test_stream_simple_keeps_a_supported_level() -> None:
    models = Models()
    provider = RecordingProvider("fake", models=[fake_model("fake", reasoning=True)])
    models.set_provider(provider)

    models.stream_simple(
        models.get_model("fake", "fake-1"),
        user_context(),
        SimpleStreamOptions(reasoning="high"),
    )

    options = provider.calls[0][2]
    assert isinstance(options, SimpleStreamOptions)
    assert options.reasoning == "high"


async def test_stream_translates_reasoning_for_simple_options() -> None:
    """``stream`` 也认 ``SimpleStreamOptions``：思考级别不能因为换了入口就被丢掉。

    Agent Loop 走的就是 ``stream``（它必须拿到一条永不抛异常的流），如果这里不翻译，
    ``set_thinking_level`` 写进会话的档位对真实请求毫无影响。
    """
    models = Models()
    provider = RecordingProvider("fake", models=[fake_model("fake", reasoning=True)])
    models.set_provider(provider)

    stream = models.stream(
        models.get_model("fake", "fake-1"),
        user_context(),
        SimpleStreamOptions(reasoning="high"),
    )
    await drain(stream)

    options = provider.calls[0][2]
    assert isinstance(options, SimpleStreamOptions)
    assert options.reasoning == "high"
    assert options.reasoning_effort == "high"


async def test_stream_drops_reasoning_effort_for_models_without_it() -> None:
    models = Models()
    provider = RecordingProvider("fake", models=[fake_model("fake", reasoning=False)])
    models.set_provider(provider)

    stream = models.stream(
        models.get_model("fake", "fake-1"),
        user_context(),
        SimpleStreamOptions(reasoning="high"),
    )
    await drain(stream)

    options = provider.calls[0][2]
    assert isinstance(options, SimpleStreamOptions)
    assert options.reasoning == "off"
    assert options.reasoning_effort is None


# ---------------------------------------------------------------------- 图片输入


def image_context() -> TranscriptContext:
    return TranscriptContext(
        messages=[
            UserMessage(
                timestamp=0,
                content=[ImageContent(data="aGk=", mime_type="image/png")],
            )
        ]
    )


async def test_image_input_is_rejected_by_text_only_models() -> None:
    models = Models()
    models.set_provider(RecordingProvider("fake", models=[fake_model("fake", input=["text"])]))

    with pytest.raises(ModelsError) as caught:
        models.stream_simple(models.get_model("fake", "fake-1"), image_context())

    assert caught.value.code == "provider"
    assert "does not accept image input" in str(caught.value)


async def test_image_input_becomes_an_error_event_for_stream() -> None:
    models = Models()
    models.set_provider(RecordingProvider("fake", models=[fake_model("fake", input=["text"])]))

    stream = models.stream(models.get_model("fake", "fake-1"), image_context())
    events = await drain(stream)

    assert [event.type for event in events] == ["error"]
    message = await stream.result()
    assert message.error_message is not None
    assert "does not accept image input" in message.error_message


async def test_image_input_is_allowed_for_vision_models() -> None:
    models = Models()
    provider = RecordingProvider(
        "fake", models=[fake_model("fake", input=["text", "image"])], text="看到了"
    )
    models.set_provider(provider)

    stream = models.stream_simple(models.get_model("fake", "fake-1"), image_context())
    message = await stream.result()

    block = message.content[0]
    assert isinstance(block, TextContent)
    assert block.text == "看到了"
